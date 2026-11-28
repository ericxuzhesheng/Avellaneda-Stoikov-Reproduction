"""Layer 4 (Zero-Docker Native Live Paper Runner): Real-time GLFT + Microstructure
+ Risk-Guarded Market Making directly over Binance live L2 WebSocket streams.

Eliminates the Docker Desktop / Hummingbot runtime blocker by connecting directly
to Binance's geo-unrestricted public market-data mirror (`data-api.binance.vision`
+ `data-stream.binance.vision`, or `futures` when available):
  1. Maintains a live multi-level L2 order book (1000-level REST snapshot synced
     with `@depth@100ms` incremental diffs).
  2. Runs the exact GLFT steady-state + microprice/5-level OBI/TFI + fee-aware
     min-spread floor + asymmetric cancel hysteresis quoting rule.
  3. Paper-matches passive GTX Maker quotes against real incoming `@aggTrade`
     prints using explicit order latency + resting queue-ahead depletion.
  4. Emits `glft_telemetry.jsonl` (identical schema to `glft_market_making.py`)
     and runs `reconcile_live_vs_replay.py` for 1s/5s/30s markout, exact PnL
     attribution, and replay-vs-live fill-rate reconciliation.

Usage (3-minute verification run; pass --duration 86400 for 24h unattended run):
    python track_b_hummingbot/run_live_glft_paper.py \
        --symbol ETHUSDT --duration 180 --order-qty 0.05
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import time
from collections import deque
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.glft_model import (
    compute_glft_coeffs,
    fit_arrival_intensity,
    microprice_skew_ticks,
    realized_volatility_ticks,
)
from track_a_hftbacktest.record_binance_l2 import ENDPOINTS, fetch_rest_snapshot
from track_b_hummingbot.reconcile_live_vs_replay import reconcile

RESULTS = os.path.join(ROOT, "results")


@dataclass
class RestingOrder:
    order_id: int
    side: int                # +1 = BUY, -1 = SELL
    price_tick: int
    price: float
    qty: float
    submit_ts_ns: int
    active_ts_ns: int        # earliest ns when order reaches exchange (latency)
    queue_ahead: float       # estimated resting volume ahead in L2 queue


class LiveL2Book:
    """In-memory multi-level L2 order book synced from Binance REST + `@depth@100ms`."""

    def __init__(self, tick_size: float):
        self.tick_size = float(tick_size)
        self.bids: Dict[int, float] = {}
        self.asks: Dict[int, float] = {}

    def _to_tick(self, px: float) -> int:
        return int(round(px / self.tick_size))

    def apply_snapshot(self, bids, asks) -> None:
        self.bids.clear()
        self.asks.clear()
        for p_str, q_str in bids:
            q = float(q_str)
            if q > 0.0:
                self.bids[self._to_tick(float(p_str))] = q
        for p_str, q_str in asks:
            q = float(q_str)
            if q > 0.0:
                self.asks[self._to_tick(float(p_str))] = q

    def apply_diff(self, bids, asks) -> None:
        for p_str, q_str in bids:
            t = self._to_tick(float(p_str))
            q = float(q_str)
            if q <= 0.0:
                self.bids.pop(t, None)
            else:
                self.bids[t] = q
        for p_str, q_str in asks:
            t = self._to_tick(float(p_str))
            q = float(q_str)
            if q <= 0.0:
                self.asks.pop(t, None)
            else:
                self.asks[t] = q

    def bbo(self) -> Optional[Tuple[int, float, int, float]]:
        if not self.bids or not self.asks:
            return None
        bbt = max(self.bids)
        bat = min(self.asks)
        if bat <= bbt:
            return None
        return bbt, self.bids[bbt], bat, self.asks[bat]

    def top5_imbalance(self, bbt: int, bat: int) -> float:
        bid_v = sum(self.bids.get(bbt - i, 0.0) for i in range(5))
        ask_v = sum(self.asks.get(bat + i, 0.0) for i in range(5))
        denom = bid_v + ask_v
        return (bid_v - ask_v) / denom if denom > 1e-12 else 0.0


class LiveGLFTPaperEngine:
    """Self-contained live GLFT paper-trading & conservative L2 queue matching engine."""

    def __init__(
        self,
        *,
        symbol: str,
        tick_size: float,
        order_qty: float = 0.05,
        gamma: float = 0.05,
        xi: float = 0.05,
        max_pos_lots: float = 10.0,
        refresh_s: float = 1.0,
        latency_ms: float = 100.0,
        min_order_lifetime_s: float = 2.0,
        hysteresis_ticks: int = 1,
        maker_fee_bps: float = -0.5,
        min_half_spread_ticks: float = 1.0,
        max_half_spread_ticks: float = 15.0,
        w_microprice: float = 1.0,
        w_obi: float = 0.25,
        w_tfi: float = 0.35,
        init_sigma_ticks: float = 8.0,
        init_A: float = 1.5,
        init_k_ticks: float = 0.30,
        telemetry_path: str,
    ):
        self.symbol = symbol.upper()
        self.tick_size = float(tick_size)
        self.order_qty = float(order_qty)
        self.gamma = float(gamma)
        self.xi = float(xi)
        self.max_pos_lots = float(max_pos_lots)
        self.refresh_ns = int(round(refresh_s * 1e9))
        self.latency_ns = int(round(latency_ms * 1e6))
        self.min_life_ns = int(round(min_order_lifetime_s * 1e9))
        self.hysteresis_ticks = int(hysteresis_ticks)
        self.maker_fee_rate = float(maker_fee_bps) * 1e-4
        self.min_half_spread_ticks = float(min_half_spread_ticks)
        self.max_half_spread_ticks = float(max_half_spread_ticks)
        self.w_microprice = float(w_microprice)
        self.w_obi = float(w_obi)
        self.w_tfi = float(w_tfi)

        self.book = LiveL2Book(self.tick_size)
        self.sigma_ticks = float(init_sigma_ticks)
        self.A_est = float(init_A)
        self.k_est = float(init_k_ticks)

        self.mids_1s: deque = deque(maxlen=300)
        self.depths_1s: deque = deque(maxlen=600)
        self._last_sec_ns: int = -1
        self._last_cal_ns: int = -1
        self._last_quote_ns: int = -1
        self._prev_sec_mid_tick: Optional[float] = None
        self._bucket_max_up: float = -1.0
        self._bucket_max_dn: float = -1.0
        self._ewma_buy_vol: float = 0.0
        self._ewma_sell_vol: float = 0.0

        self.bid_order: Optional[RestingOrder] = None
        self.ask_order: Optional[RestingOrder] = None
        self.next_order_id: int = 1
        self.inventory_lots: float = 0.0
        self.n_submitted: int = 0
        self.n_canceled: int = 0
        self.n_fills: int = 0

        self.telemetry_path = telemetry_path
        os.makedirs(os.path.dirname(os.path.abspath(telemetry_path)), exist_ok=True)
        self._fp = open(telemetry_path, "w", encoding="utf-8")

    def close(self) -> None:
        if self._fp and not self._fp.closed:
            self._fp.close()

    def _emit(self, payload: dict) -> None:
        self._fp.write(json.dumps(payload) + "\n")

    def on_trade(self, ts_ns: int, side: str, price: float, qty: float) -> None:
        """Process a live `@aggTrade`: update TFI/arrival depth and check passive fills."""
        bbo = self.book.bbo()
        pre_mid = 0.5 * (bbo[0] + bbo[2]) * self.tick_size if bbo else price
        tr_tick = price / self.tick_size
        ref_mid_tick = self._prev_sec_mid_tick if self._prev_sec_mid_tick is not None else (pre_mid / self.tick_size)

        if side == "buy":
            self._ewma_buy_vol = 0.90 * self._ewma_buy_vol + qty
            self._ewma_sell_vol *= 0.90
            d = tr_tick - ref_mid_tick
            if d > self._bucket_max_up:
                self._bucket_max_up = d
            # Aggressive BUY can fill our resting ASK
            if self.ask_order is not None and ts_ns >= self.ask_order.active_ts_ns:
                o = self.ask_order
                filled = False
                if price > o.price + 1e-12:
                    filled = True
                elif abs(price - o.price) <= 0.5 * self.tick_size:
                    o.queue_ahead -= qty
                    if o.queue_ahead <= 0.0:
                        filled = True
                if filled:
                    self._record_fill(o, ts_ns, pre_mid)
                    self.ask_order = None
        else:
            self._ewma_sell_vol = 0.90 * self._ewma_sell_vol + qty
            self._ewma_buy_vol *= 0.90
            d = ref_mid_tick - tr_tick
            if d > self._bucket_max_dn:
                self._bucket_max_dn = d
            # Aggressive SELL can fill our resting BID
            if self.bid_order is not None and ts_ns >= self.bid_order.active_ts_ns:
                o = self.bid_order
                filled = False
                if price < o.price - 1e-12:
                    filled = True
                elif abs(price - o.price) <= 0.5 * self.tick_size:
                    o.queue_ahead -= qty
                    if o.queue_ahead <= 0.0:
                        filled = True
                if filled:
                    self._record_fill(o, ts_ns, pre_mid)
                    self.bid_order = None

    def _record_fill(self, order: RestingOrder, ts_ns: int, pre_mid: float) -> None:
        self.inventory_lots += 1.0 if order.side == 1 else -1.0
        self.n_fills += 1
        fee = self.maker_fee_rate * order.price * order.qty
        self._emit(
            {
                "type": "fill",
                "ts_ns": ts_ns,
                "side": "BUY" if order.side == 1 else "SELL",
                "price": order.price,
                "amount": order.qty,
                "fee": fee,
                "mid_at_fill": pre_mid,
                "inv_lots": self.inventory_lots,
            }
        )

    def on_book_tick(self, now_ns: int, allow_quoting: bool = True) -> None:
        """Update 1s mid/calibration buffers and refresh passive GLFT quotes."""
        bbo = self.book.bbo()
        if bbo is None:
            return
        bbt, bbq, bat, baq = bbo
        mid_tick = 0.5 * (bbt + bat)
        mid_px = mid_tick * self.tick_size

        # 1-second mid sampling & online calibration
        if self._last_sec_ns < 0:
            self._last_sec_ns = now_ns
            self._last_cal_ns = now_ns
            self._prev_sec_mid_tick = mid_tick
            self._emit({"type": "mid", "ts_ns": now_ns, "mid": mid_px})
        elif now_ns - self._last_sec_ns >= 1_000_000_000:
            self._last_sec_ns = now_ns
            self.mids_1s.append(mid_tick)
            self._emit({"type": "mid", "ts_ns": now_ns, "mid": mid_px})
            if self._bucket_max_up > 0.0:
                self.depths_1s.append(self._bucket_max_up)
            if self._bucket_max_dn > 0.0:
                self.depths_1s.append(self._bucket_max_dn)
            self._bucket_max_up = -1.0
            self._bucket_max_dn = -1.0
            self._prev_sec_mid_tick = mid_tick

            if (now_ns - self._last_cal_ns >= 10_000_000_000) and len(self.mids_1s) >= 15:
                self._last_cal_ns = now_ns
                sig_new = float(realized_volatility_ticks(np.asarray(self.mids_1s, dtype=np.float64), 1.0))
                if math.isfinite(sig_new) and sig_new > 1e-4:
                    self.sigma_ticks = 0.5 * self.sigma_ticks + 0.5 * sig_new
                if len(self.depths_1s) >= 10:
                    A_new, k_new, _ = fit_arrival_intensity(
                        np.asarray(self.depths_1s, dtype=np.float64),
                        float(len(self.mids_1s)),
                        0.5,
                        60,
                        3.0,
                    )
                    if math.isfinite(A_new) and A_new > 1e-4 and math.isfinite(k_new) and k_new > 1e-4:
                        self.A_est = 0.5 * self.A_est + 0.5 * A_new
                        self.k_est = 0.5 * self.k_est + 0.5 * k_new

        if not allow_quoting:
            # Cooldown window at end of session to capture 30s forward markouts cleanly
            self.bid_order = None
            self.ask_order = None
            return

        if self._last_quote_ns >= 0 and (now_ns - self._last_quote_ns) < self.refresh_ns:
            return
        self._last_quote_ns = now_ns

        c1, c2 = compute_glft_coeffs(self.xi, self.gamma, 1.0, self.A_est, self.k_est)
        if not (math.isfinite(c1) and math.isfinite(c2)):
            return
        half_spread = c1 + 0.5 * c2 * self.sigma_ticks
        skew = c2 * self.sigma_ticks

        # Microstructure fair-value alpha (microprice + 5-level OBI + TFI)
        mp_skew = float(microprice_skew_ticks(float(bbt), float(bat), bbq, baq))
        obi = self.book.top5_imbalance(bbt, bat)
        tfi_denom = self._ewma_buy_vol + self._ewma_sell_vol
        tfi = (self._ewma_buy_vol - self._ewma_sell_vol) / tfi_denom if tfi_denom > 1e-12 else 0.0
        vol_scale = max(self.sigma_ticks, 1.0)
        alpha = self.w_microprice * mp_skew + vol_scale * (self.w_obi * obi + self.w_tfi * tfi)
        alpha = max(-2.0 * vol_scale, min(2.0 * vol_scale, alpha))

        fee_floor = max(0.0, self.maker_fee_rate * mid_px / self.tick_size)
        half_spread = max(half_spread, self.min_half_spread_ticks, fee_floor + 0.5)
        half_spread = min(half_spread, self.max_half_spread_ticks)

        res_tick = (mid_tick + alpha) - skew * self.inventory_lots
        desired_bid_tick = int(math.floor(res_tick - half_spread))
        desired_ask_tick = int(math.ceil(res_tick + half_spread))

        # Post-only (GTX) safety
        if desired_bid_tick >= bat:
            desired_bid_tick = bat - 1
        if desired_ask_tick <= bbt:
            desired_ask_tick = bbt + 1

        bid_ok = self.inventory_lots < self.max_pos_lots - 1e-9
        ask_ok = self.inventory_lots > -self.max_pos_lots + 1e-9

        # Asymmetric cancel hysteresis for bid
        if self.bid_order is not None:
            o = self.bid_order
            too_agg = o.price_tick > desired_bid_tick
            aged = (now_ns - o.submit_ts_ns) >= self.min_life_ns
            if (not bid_ok) or (o.price_tick >= bat) or too_agg or ((desired_bid_tick - o.price_tick) > self.hysteresis_ticks and aged):
                self.n_canceled += 1
                self.bid_order = None

        # Asymmetric cancel hysteresis for ask
        if self.ask_order is not None:
            o = self.ask_order
            too_agg = o.price_tick < desired_ask_tick
            aged = (now_ns - o.submit_ts_ns) >= self.min_life_ns
            if (not ask_ok) or (o.price_tick <= bbt) or too_agg or ((o.price_tick - desired_ask_tick) > self.hysteresis_ticks and aged):
                self.n_canceled += 1
                self.ask_order = None

        if bid_ok and self.bid_order is None:
            q_ahead = self.book.bids.get(desired_bid_tick, 0.0)
            px = round(desired_bid_tick * self.tick_size, 8)
            self.bid_order = RestingOrder(
                order_id=self.next_order_id,
                side=1,
                price_tick=desired_bid_tick,
                price=px,
                qty=self.order_qty,
                submit_ts_ns=now_ns,
                active_ts_ns=now_ns + self.latency_ns,
                queue_ahead=q_ahead,
            )
            self.next_order_id += 1
            self.n_submitted += 1
            self._emit({"type": "submit", "ts_ns": now_ns, "side": "BUY", "price": px, "amount": self.order_qty, "mid": mid_px})

        if ask_ok and self.ask_order is None:
            q_ahead = self.book.asks.get(desired_ask_tick, 0.0)
            px = round(desired_ask_tick * self.tick_size, 8)
            self.ask_order = RestingOrder(
                order_id=self.next_order_id,
                side=-1,
                price_tick=desired_ask_tick,
                price=px,
                qty=self.order_qty,
                submit_ts_ns=now_ns,
                active_ts_ns=now_ns + self.latency_ns,
                queue_ahead=q_ahead,
            )
            self.next_order_id += 1
            self.n_submitted += 1
            self._emit({"type": "submit", "ts_ns": now_ns, "side": "SELL", "price": px, "amount": self.order_qty, "mid": mid_px})


async def run_live_session(
    *,
    symbol: str,
    market: str,
    duration_s: float,
    cooldown_s: float,
    engine: LiveGLFTPaperEngine,
) -> dict:
    try:
        import websockets
    except ImportError as exc:
        raise SystemExit("Please install `websockets` (`pip install websockets`).") from exc

    url = ENDPOINTS[market]["ws"].format(sym_l=symbol.lower())
    t_start = time.monotonic()
    quote_deadline = t_start + duration_s
    end_deadline = quote_deadline + cooldown_s
    n_depth = 0
    n_trades = 0

    try:
        async with websockets.connect(url, ping_interval=20, max_size=2**23, open_timeout=20) as ws:
            snap = fetch_rest_snapshot(symbol, market=market)
            last_uid = snap["lastUpdateId"]
            engine.book.apply_snapshot(snap["bids"], snap["asks"])
            synced = False
            print(
                f"Live GLFT paper connected [{market}] {symbol.upper()} "
                f"(snapshot={len(snap['bids'])+len(snap['asks'])} levels, quote={duration_s:.0f}s + {cooldown_s:.0f}s markout tail)"
            )

            while time.monotonic() < end_deadline:
                now_mono = time.monotonic()
                rem = max(0.1, end_deadline - now_mono)
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=rem)
                except asyncio.TimeoutError:
                    break
                now_ns = time.time_ns()
                msg = json.loads(raw)
                stream = msg.get("stream", "")
                data = msg.get("data", {})

                if stream.endswith("@depth@100ms"):
                    u = int(data["u"])
                    U = int(data["U"])
                    if u < last_uid:
                        continue
                    if not synced:
                        if U <= last_uid + 1 <= u or u >= last_uid:
                            synced = True
                        else:
                            continue
                    engine.book.apply_diff(data.get("b", []), data.get("a", []))
                    n_depth += 1
                    engine.on_book_tick(now_ns, allow_quoting=(now_mono < quote_deadline))
                elif stream.endswith("@aggTrade"):
                    side = "sell" if data.get("m") else "buy"
                    engine.on_trade(now_ns, side, float(data["p"]), float(data["q"]))
                    n_trades += 1
    finally:
        engine.close()

    return {
        "market": market,
        "symbol": symbol.upper(),
        "quote_duration_s": duration_s,
        "markout_tail_s": cooldown_s,
        "n_depth_msgs": n_depth,
        "n_market_trades": n_trades,
        "n_submitted": engine.n_submitted,
        "n_canceled": engine.n_canceled,
        "n_fills": engine.n_fills,
        "final_inventory_lots": engine.inventory_lots,
        "final_sigma_ticks": engine.sigma_ticks,
        "final_A": engine.A_est,
        "final_k_ticks": engine.k_est,
    }


def main():
    ap = argparse.ArgumentParser(description="Zero-Docker live Binance L2 GLFT paper-trading runner")
    ap.add_argument("--symbol", default="ETHUSDT")
    ap.add_argument("--market", choices=list(ENDPOINTS.keys()), default="spot-vision")
    ap.add_argument("--tick-size", type=float, default=0.01)
    ap.add_argument("--order-qty", type=float, default=0.05)
    ap.add_argument("--duration", type=float, default=120.0, help="Active quoting duration in seconds")
    ap.add_argument("--cooldown", type=float, default=32.0, help="Post-quoting tail (s) to observe 30s markouts")
    ap.add_argument("--refresh-s", type=float, default=1.0)
    ap.add_argument("--latency-ms", type=float, default=100.0)
    ap.add_argument("--maker-fee-bps", type=float, default=-0.5)
    ap.add_argument("--max-half-spread-ticks", type=float, default=8.0)
    ap.add_argument("--replay-summary", default=os.path.join(RESULTS, "track_a_glft_ethusdt_l2_summary.json"))
    ap.add_argument("--telemetry-out", default=os.path.join(RESULTS, "track_b_live_glft_telemetry.jsonl"))
    ap.add_argument("--out", default=os.path.join(RESULTS, "track_b_live_glft_reconciliation.json"))
    args = ap.parse_args()

    engine = LiveGLFTPaperEngine(
        symbol=args.symbol,
        tick_size=args.tick_size,
        order_qty=args.order_qty,
        refresh_s=args.refresh_s,
        latency_ms=args.latency_ms,
        maker_fee_bps=args.maker_fee_bps,
        max_half_spread_ticks=args.max_half_spread_ticks,
        telemetry_path=args.telemetry_out,
    )
    session = asyncio.run(
        run_live_session(
            symbol=args.symbol,
            market=args.market,
            duration_s=args.duration,
            cooldown_s=args.cooldown,
            engine=engine,
        )
    )
    rec = reconcile(args.telemetry_out, args.replay_summary, "glft_micro_guarded")
    rec["session"] = session
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(rec, f, indent=2)

    a = rec["live_telemetry"]["attribution"]
    print(
        f"\nLive GLFT paper summary [{args.symbol}]: fills={session['n_fills']}  "
        f"submitted={session['n_submitted']}  canceled={session['n_canceled']}  "
        f"net_pnl={a['net_pnl']:+.4f}  spread={a['spread_capture']:+.4f}  "
        f"mo5s={a['markouts']['5s']['markout_pnl']:+.4f}  "
        f"mo30s={a['markouts']['30s']['markout_pnl']:+.4f}  fee={a['total_fee']:+.4f}  "
        f"err={a['accounting_error']:.2e}"
    )
    if rec.get("reconciliation"):
        c = rec["reconciliation"]["comparison"]
        print(
            f"Replay vs Live fill rate: bt={c['backtest_fill_rate']*100:.2f}% vs "
            f"live={c['live_fill_rate']*100:.2f}% (fills/min: {c['backtest_fills_per_min']:.2f} vs {c['live_fills_per_min']:.2f})"
        )
    print(f"Wrote {args.out}")


if __name__ == "__main__":
    main()
