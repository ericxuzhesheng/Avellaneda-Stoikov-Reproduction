"""Track A (Layers 2–3): Full-L2 GLFT Market Making, Empirical (A, k, sigma)
Calibration, Microstructure Fair-Value Alpha, Risk Guards, and Fill-Level
Markout / PnL Attribution on `hftbacktest`.

Inspired by the canonical `nkaz001/hftbacktest` GLFT + OBI/microprice tutorials:
  - Uses full multi-level L2 feeds (Tardis.dev 1st-of-month `incremental_book_L2`
    + `trades`, locally recorded Binance WS L2, or synthetic L2 for offline CI).
  - Empirically calibrates realized volatility `sigma` and arrival intensity
    `lambda(delta) = A * exp(-k * delta)` online on rolling windows (seeded from
    an initial warmup calibration).
  - Runs a 4-way ablation under identical latency, queue model, and fee model:
      1. `symmetric`          : mid-centered baseline (no inventory skew)
      2. `as_naive`           : fixed-spread + linear skew (no GLFT / alpha / guards)
      3. `glft_calibrated`    : rolling calibrated GLFT steady-state + hard cap
      4. `glft_micro_guarded` : GLFT + microprice/OBI/OFI/TFI + min-spread floor
                                + cancel-hysteresis OTR throttling
  - Runs fee-tier sensitivity (`-0.5 bp` rebate, `0 bp` VIP, `+2.0 bp` retail)
    and queue-model sensitivity (`prob_queue` vs `risk_adverse`).
  - Logs every fill inside `@njit` and computes exact PnL decomposition:
        Net PnL = Spread Capture + Markout(30s) + Residual Inventory MTM - Fees
    plus 1s / 5s / 30s markout curves and order-to-trade ratio (OTR).

Usage:
    python track_a_hftbacktest/run_glft_hft.py \
        --feed track_a_hftbacktest/ETHUSDT-tardis-2024-05-01_h0-2.npz
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from typing import Dict, Tuple

import numpy as np
from numba import njit

from hftbacktest import (
    BUY,
    BUY_EVENT,
    FILLED,
    GTX,
    LIMIT,
    SELL,
    SELL_EVENT,
    BacktestAsset,
    HashMapMarketDepthBacktest,
    Recorder,
)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.glft_model import (
    calibrate_from_events,
    fit_arrival_intensity,
    glft_quote_offsets,
    microprice_skew_ticks,
    order_flow_imbalance_step,
    realized_volatility_ticks,
)
from src.pnl_attribution import FILL_DTYPE, decompose_fills_pnl

RESULTS = os.path.join(ROOT, "results")
DEFAULT_FEED = os.path.join(HERE, "feed_synth.npz")


@njit
def _glft_market_making_loop(
    hbt,
    recorder,
    # Model mode flags
    mode: int,               # 0=symmetric, 1=as_naive, 2=glft_calibrated, 3=glft_micro_guarded
    gamma: float,
    xi: float,
    order_qty: float,
    max_pos_lots: float,
    requote_ns: int,
    # Prior / fallback calibrated parameters (in tick & second units)
    init_sigma_ticks: float,
    init_A: float,
    init_k_ticks: float,
    # Naive AS constants (only used when mode == 1)
    naive_half_spread_ticks: float,
    naive_skew_ticks: float,
    # Microstructure & guard parameters (active when mode == 3)
    w_microprice: float,
    w_obi: float,
    w_ofi: float,
    w_tfi: float,
    max_alpha_ticks: float,
    toxicity_spread_coef: float,
    min_half_spread_ticks: float,
    maker_fee_rate: float,
    requote_hysteresis_ticks: int,
    min_order_lifetime_ns: int,
    # Rolling calibration config
    cal_window_s: int,
    cal_interval_s: int,
    # Preallocated fill buffers
    fill_ts: np.ndarray,
    fill_side: np.ndarray,
    fill_px: np.ndarray,
    fill_qty: np.ndarray,
    fill_fee: np.ndarray,
    fill_mid: np.ndarray,
    fill_spread: np.ndarray,
) -> Tuple[int, int, int, float, float, float]:
    """Run GLFT / AS market-making simulation inside `hftbacktest` with exact fill logging."""
    asset_no = 0
    depth0 = hbt.depth(asset_no)
    tick_size = depth0.tick_size

    # Circular buffers for rolling 1-second calibration
    buf_cap = max(30, cal_window_s)
    mid_buf = np.full(buf_cap, np.nan, dtype=np.float64)
    depth_buf = np.full(buf_cap * 2, np.nan, dtype=np.float64)
    mid_w = 0
    mid_n = 0
    dep_w = 0
    dep_n = 0

    sigma_ticks = init_sigma_ticks if (np.isfinite(init_sigma_ticks) and init_sigma_ticks > 1e-6) else 0.5
    A_est = init_A if (np.isfinite(init_A) and init_A > 1e-6) else 1.0
    k_est = init_k_ticks if (np.isfinite(init_k_ticks) and init_k_ticks > 1e-6) else 0.5

    # Accumulators within each 1-second bucket
    sec_ns = 1_000_000_000
    last_sec_ts = -1
    last_cal_ts = -1
    prev_sec_mid = np.nan
    bucket_max_up = -1.0
    bucket_max_dn = -1.0

    # Rolling microstructure states
    prev_bbt = -1
    prev_bat = -1
    prev_bbq = 0.0
    prev_baq = 0.0
    ewma_ofi = 0.0
    ewma_ofi_var = 1.0
    ewma_buy_vol = 0.0
    ewma_sell_vol = 0.0

    # Execution & OTR counters
    next_order_id = 1
    n_fills = 0
    n_submitted = 0
    n_canceled = 0
    last_bid_submit_ts = -1_000_000_000_000
    last_ask_submit_ts = -1_000_000_000_000
    prev_mid_price = np.nan
    prev_spread_price = np.nan

    # Track running sums of calibrated parameters for diagnostics
    cal_updates = 0
    sigma_sum = 0.0
    A_sum = 0.0
    k_sum = 0.0

    while hbt.elapse(requote_ns) == 0:
        now_ns = hbt.current_timestamp
        depth = hbt.depth(asset_no)
        bbt = depth.best_bid_tick
        bat = depth.best_ask_tick
        valid_book = bbt > 0 and bat > 0 and bat > bbt and (bat - bbt) < 1_000_000

        mid_price = 0.5 * (bbt + bat) * tick_size if valid_book else np.nan
        spread_price = (bat - bbt) * tick_size if valid_book else np.nan
        # Pre-fill reference mid avoids mixing instantaneous post-fill adverse move into spread capture.
        ref_fill_mid = prev_mid_price if np.isfinite(prev_mid_price) else mid_price
        ref_fill_spread = prev_spread_price if np.isfinite(prev_spread_price) else spread_price

        # 1. Log any newly filled orders BEFORE clear_inactive_orders removes them.
        vals = hbt.orders(asset_no).values()
        while vals.has_next():
            o = vals.get()
            if o.status == FILLED:
                if n_fills < len(fill_ts):
                    epx = o.exec_price
                    eqty = o.exec_qty
                    fill_ts[n_fills] = o.exch_timestamp if o.exch_timestamp > 0 else now_ns
                    fill_side[n_fills] = 1 if o.side == BUY else -1
                    fill_px[n_fills] = epx
                    fill_qty[n_fills] = eqty
                    fill_fee[n_fills] = maker_fee_rate * epx * eqty
                    fill_mid[n_fills] = ref_fill_mid
                    fill_spread[n_fills] = ref_fill_spread
                    n_fills += 1
        hbt.clear_inactive_orders(asset_no)

        if valid_book:
            prev_mid_price = mid_price
            prev_spread_price = spread_price

        if not valid_book:
            hbt.clear_last_trades(asset_no)
            recorder.record(hbt)
            continue

        mid_tick = 0.5 * (bbt + bat)
        bbq = depth.best_bid_qty
        baq = depth.best_ask_qty

        # 2. Consume recent market trades -> TFI & arrival depth tracking
        trades = hbt.last_trades(asset_no)
        step_buy_vol = 0.0
        step_sell_vol = 0.0
        ref_mid = prev_sec_mid if np.isfinite(prev_sec_mid) else mid_tick
        for i in range(len(trades)):
            tr = trades[i]
            tr_tick = tr.px / tick_size
            ev = tr.ev
            if (ev & BUY_EVENT) == BUY_EVENT:
                step_buy_vol += tr.qty
                d = tr_tick - ref_mid
                if d > bucket_max_up:
                    bucket_max_up = d
            elif (ev & SELL_EVENT) == SELL_EVENT:
                step_sell_vol += tr.qty
                d = ref_mid - tr_tick
                if d > bucket_max_dn:
                    bucket_max_dn = d
        hbt.clear_last_trades(asset_no)

        # EWMA Trade Flow Imbalance (half-life ~2 seconds)
        tfi_decay = 0.85
        ewma_buy_vol = tfi_decay * ewma_buy_vol + step_buy_vol
        ewma_sell_vol = tfi_decay * ewma_sell_vol + step_sell_vol
        tfi_denom = ewma_buy_vol + ewma_sell_vol
        tfi = (ewma_buy_vol - ewma_sell_vol) / tfi_denom if tfi_denom > 1e-12 else 0.0

        # Level-1 OFI EWMA + z-score
        ofi_step = order_flow_imbalance_step(
            prev_bbt, prev_bbq, prev_bat, prev_baq, bbt, bbq, bat, baq
        )
        prev_bbt, prev_bbq, prev_bat, prev_baq = bbt, bbq, bat, baq
        ewma_ofi = 0.80 * ewma_ofi + 0.20 * ofi_step
        ewma_ofi_var = 0.95 * ewma_ofi_var + 0.05 * (ofi_step * ofi_step)
        ofi_std = math.sqrt(max(ewma_ofi_var, 1e-12))
        ofi_z = ewma_ofi / ofi_std
        if ofi_z > 3.0:
            ofi_z = 3.0
        elif ofi_z < -3.0:
            ofi_z = -3.0

        # 3. 1-second calibration bucket update & rolling (sigma, A, k) refresh
        if last_sec_ts < 0:
            last_sec_ts = now_ns
            last_cal_ts = now_ns
            prev_sec_mid = mid_tick
        elif now_ns - last_sec_ts >= sec_ns:
            last_sec_ts = now_ns
            mid_buf[mid_w] = mid_tick
            mid_w = (mid_w + 1) % buf_cap
            if mid_n < buf_cap:
                mid_n += 1

            if bucket_max_up > 0.0:
                depth_buf[dep_w] = bucket_max_up
                dep_w = (dep_w + 1) % (buf_cap * 2)
                if dep_n < buf_cap * 2:
                    dep_n += 1
            if bucket_max_dn > 0.0:
                depth_buf[dep_w] = bucket_max_dn
                dep_w = (dep_w + 1) % (buf_cap * 2)
                if dep_n < buf_cap * 2:
                    dep_n += 1

            bucket_max_up = -1.0
            bucket_max_dn = -1.0
            prev_sec_mid = mid_tick

            # Periodically refit sigma, A, k on chronological slice
            if (mode != 1) and (now_ns - last_cal_ts >= cal_interval_s * sec_ns) and (mid_n >= 20):
                last_cal_ts = now_ns
                # Reconstruct ordered mid series from circular buffer
                ordered_mids = np.empty(mid_n, dtype=np.float64)
                start_m = (mid_w - mid_n) % buf_cap
                for j in range(mid_n):
                    ordered_mids[j] = mid_buf[(start_m + j) % buf_cap]
                sig_new = realized_volatility_ticks(ordered_mids, 1.0)
                if np.isfinite(sig_new) and sig_new > 1e-4:
                    sigma_ticks = 0.5 * sigma_ticks + 0.5 * sig_new

                if dep_n >= 10:
                    dep_slice = depth_buf[:dep_n]
                    A_new, k_new, _ = fit_arrival_intensity(
                        dep_slice, float(mid_n), 0.5, 60, 3.0
                    )
                    if np.isfinite(A_new) and A_new > 1e-4 and np.isfinite(k_new) and k_new > 1e-4:
                        A_est = 0.5 * A_est + 0.5 * A_new
                        k_est = 0.5 * k_est + 0.5 * k_new

                cal_updates += 1
                sigma_sum += sigma_ticks
                A_sum += A_est
                k_sum += k_est

        # 4. Compute quoting parameters (half_spread_ticks, skew_ticks, fair_tick)
        pos_lots = hbt.position(asset_no) / order_qty

        if mode == 1:
            # Naive fixed-parameter AS baseline (mirrors legacy run_hft.py)
            half_spread_ticks = naive_half_spread_ticks
            skew_ticks = naive_skew_ticks
            fair_tick = mid_tick
        else:
            hs_glft, sk_glft = glft_quote_offsets(sigma_ticks, A_est, k_est, gamma, xi, 1.0)
            if not np.isfinite(hs_glft) or hs_glft <= 0.0:
                hs_glft = naive_half_spread_ticks
            if not np.isfinite(sk_glft) or sk_glft < 0.0:
                sk_glft = naive_skew_ticks
            half_spread_ticks = hs_glft
            skew_ticks = 0.0 if mode == 0 else sk_glft
            fair_tick = mid_tick

        if mode == 3:
            # Layer 3a: Volatility-scaled microstructure fair-price alpha
            # (microprice + 5-level OBI + OFI + TFI, dimensionally invariant in sigma_ticks)
            mp_skew = microprice_skew_ticks(float(bbt), float(bat), bbq, baq)
            bid_vol_5 = 0.0
            ask_vol_5 = 0.0
            for lvl in range(5):
                bid_vol_5 += depth.bid_qty_at_tick(bbt - lvl)
                ask_vol_5 += depth.ask_qty_at_tick(bat + lvl)
            obi_denom = bid_vol_5 + ask_vol_5
            obi = (bid_vol_5 - ask_vol_5) / obi_denom if obi_denom > 1e-12 else 0.0

            vol_scale = max(sigma_ticks, 1.0)
            alpha_ticks = (
                w_microprice * mp_skew
                + vol_scale * (w_obi * obi + w_ofi * ofi_z + w_tfi * tfi)
            )
            alpha_cap = max_alpha_ticks * vol_scale
            if alpha_ticks > alpha_cap:
                alpha_ticks = alpha_cap
            elif alpha_ticks < -alpha_cap:
                alpha_ticks = -alpha_cap

            fair_tick = mid_tick + alpha_ticks
            # Adverse-selection toxicity spread widening (scaled by volatility)
            half_spread_ticks += toxicity_spread_coef * vol_scale * abs(tfi)

            # Layer 3b: Minimum profitable spread floor (fee-aware)
            fee_floor_ticks = max(0.0, maker_fee_rate * mid_price / tick_size)
            floor_ticks = max(min_half_spread_ticks, fee_floor_ticks + 0.5)
            if half_spread_ticks < floor_ticks:
                half_spread_ticks = floor_ticks

        # Clamp extreme spread to stay within active book region
        if half_spread_ticks > 200.0:
            half_spread_ticks = 200.0

        reservation_tick = fair_tick - skew_ticks * pos_lots

        desired_bid_tick = int(math.floor(reservation_tick - half_spread_ticks))
        desired_ask_tick = int(math.ceil(reservation_tick + half_spread_ticks))

        # Post-only (GTX) safety: never cross the opposite touch
        if desired_bid_tick >= bat:
            desired_bid_tick = bat - 1
        if desired_ask_tick <= bbt:
            desired_ask_tick = bbt + 1

        # Hard inventory cap (stop adding to the saturated side)
        bid_ok = pos_lots < max_pos_lots - 1e-9
        ask_ok = pos_lots > -max_pos_lots + 1e-9

        # Layer 3c: Asymmetric cancel hysteresis / OTR throttling
        # Pull back IMMEDIATELY when resting quote becomes more aggressive than target
        # (protects against adverse selection); only throttle passive quote improvements.
        hyst = requote_hysteresis_ticks if mode == 3 else 0
        min_life = min_order_lifetime_ns if mode == 3 else 0

        bid_exists = False
        ask_exists = False
        vals2 = hbt.orders(asset_no).values()
        while vals2.has_next():
            o = vals2.get()
            if o.side == BUY:
                if not bid_ok:
                    if o.cancellable:
                        hbt.cancel(asset_no, o.order_id, False)
                        n_canceled += 1
                else:
                    too_aggressive = o.price_tick > desired_bid_tick
                    diff = desired_bid_tick - o.price_tick
                    aged = (now_ns - last_bid_submit_ts) >= min_life
                    must_cancel = (o.price_tick >= bat) or too_aggressive or (diff > hyst and aged)
                    if must_cancel:
                        if o.cancellable:
                            hbt.cancel(asset_no, o.order_id, False)
                            n_canceled += 1
                    else:
                        bid_exists = True
            else:
                if not ask_ok:
                    if o.cancellable:
                        hbt.cancel(asset_no, o.order_id, False)
                        n_canceled += 1
                else:
                    too_aggressive = o.price_tick < desired_ask_tick
                    diff = o.price_tick - desired_ask_tick
                    aged = (now_ns - last_ask_submit_ts) >= min_life
                    must_cancel = (o.price_tick <= bbt) or too_aggressive or (diff > hyst and aged)
                    if must_cancel:
                        if o.cancellable:
                            hbt.cancel(asset_no, o.order_id, False)
                            n_canceled += 1
                    else:
                        ask_exists = True

        if bid_ok and not bid_exists:
            hbt.submit_buy_order(
                asset_no,
                next_order_id,
                desired_bid_tick * tick_size,
                order_qty,
                GTX,
                LIMIT,
                False,
            )
            next_order_id += 1
            n_submitted += 1
            last_bid_submit_ts = now_ns

        if ask_ok and not ask_exists:
            hbt.submit_sell_order(
                asset_no,
                next_order_id,
                desired_ask_tick * tick_size,
                order_qty,
                GTX,
                LIMIT,
                False,
            )
            next_order_id += 1
            n_submitted += 1
            last_ask_submit_ts = now_ns

        recorder.record(hbt)

    avg_sigma = (sigma_sum / cal_updates) if cal_updates > 0 else sigma_ticks
    avg_A = (A_sum / cal_updates) if cal_updates > 0 else A_est
    avg_k = (k_sum / cal_updates) if cal_updates > 0 else k_est
    return n_fills, n_submitted, n_canceled, avg_sigma, avg_A, avg_k


def build_asset(
    events: np.ndarray,
    tick_size: float,
    lot_size: float,
    maker_fee: float,
    taker_fee: float,
    latency_ms: float,
    queue_model: str,
) -> BacktestAsset:
    """Configure an `hftbacktest` asset with explicit latency, queue model, and fee model."""
    lat_ns = int(round(latency_ms * 1e6))
    asset = (
        BacktestAsset()
        .data([events])
        .linear_asset(1.0)
        .constant_order_latency(lat_ns, lat_ns)
        .no_partial_fill_exchange()
        .trading_value_fee_model(maker_fee, taker_fee)
        .tick_size(tick_size)
        .lot_size(lot_size)
        .last_trades_capacity(10_000)
    )
    if queue_model == "prob_queue":
        # Recommended L2 probabilistic queue model in nkaz001/hftbacktest
        asset = asset.power_prob_queue_model(3.0)
    elif queue_model == "risk_adverse":
        asset = asset.risk_adverse_queue_model()
    elif queue_model == "log_prob":
        asset = asset.log_prob_queue_model2()
    else:
        raise ValueError(f"Unknown queue_model: {queue_model}")
    return asset


def run_glft_variant(
    events: np.ndarray,
    tick_size: float,
    lot_size: float,
    mode: int,
    variant_name: str,
    init_sigma_ticks: float,
    init_A: float,
    init_k_ticks: float,
    *,
    gamma: float = 0.05,
    xi: float = 0.05,
    order_qty: float = 1.0,
    max_pos_lots: float = 20.0,
    requote_ms: float = 100.0,
    maker_fee: float = -0.00005,
    taker_fee: float = 0.0005,
    latency_ms: float = 10.0,
    queue_model: str = "prob_queue",
    naive_half_spread_ticks: float = 3.0,
    naive_skew_ticks: float = 0.5,
    w_microprice: float = 1.0,
    w_obi: float = 0.25,
    w_ofi: float = 0.15,
    w_tfi: float = 0.45,
    max_alpha_ticks: float = 2.0,
    toxicity_spread_coef: float = 0.35,
    min_half_spread_ticks: float = 1.0,
    requote_hysteresis_ticks: int = 2,
    min_order_lifetime_ms: float = 400.0,
    cal_window_s: int = 300,
    cal_interval_s: int = 10,
) -> Dict[str, object]:
    """Run one variant and return summary metrics, PnL attribution, and series."""
    span_ns = int(events["local_ts"][-1] - events["local_ts"][0]) if len(events) > 1 else 0
    requote_ns = int(round(requote_ms * 1e6))
    est_steps = max(10_000, int(span_ns // max(requote_ns, 1)) + 5_000)

    asset = build_asset(
        events, tick_size, lot_size, maker_fee, taker_fee, latency_ms, queue_model
    )
    hbt = HashMapMarketDepthBacktest([asset])
    recorder = Recorder(1, est_steps)

    max_fills = 200_000
    fill_ts = np.empty(max_fills, dtype=np.int64)
    fill_side = np.empty(max_fills, dtype=np.int8)
    fill_px = np.empty(max_fills, dtype=np.float64)
    fill_qty = np.empty(max_fills, dtype=np.float64)
    fill_fee = np.empty(max_fills, dtype=np.float64)
    fill_mid = np.empty(max_fills, dtype=np.float64)
    fill_spread = np.empty(max_fills, dtype=np.float64)

    n_fills, n_submitted, n_canceled, avg_sigma, avg_A, avg_k = _glft_market_making_loop(
        hbt,
        recorder.recorder,
        mode,
        gamma,
        xi,
        order_qty,
        max_pos_lots,
        requote_ns,
        init_sigma_ticks,
        init_A,
        init_k_ticks,
        naive_half_spread_ticks,
        naive_skew_ticks,
        w_microprice,
        w_obi,
        w_ofi,
        w_tfi,
        max_alpha_ticks,
        toxicity_spread_coef,
        min_half_spread_ticks,
        maker_fee,
        requote_hysteresis_ticks,
        int(round(min_order_lifetime_ms * 1e6)),
        cal_window_s,
        cal_interval_s,
        fill_ts,
        fill_side,
        fill_px,
        fill_qty,
        fill_fee,
        fill_mid,
        fill_spread,
    )
    hbt.close()

    rec = recorder.get(0)
    valid = (rec["timestamp"] > 0) & np.isfinite(rec["price"]) & (rec["price"] > 0)
    rec = rec[valid]

    ts = rec["timestamp"]
    mid = rec["price"]
    pos_lots = rec["position"] / order_qty
    equity = rec["balance"] + rec["position"] * rec["price"] - rec["fee"]

    fills = np.zeros(n_fills, dtype=FILL_DTYPE)
    if n_fills > 0:
        fills["ts_ns"] = fill_ts[:n_fills]
        fills["side"] = fill_side[:n_fills]
        fills["exec_price"] = fill_px[:n_fills]
        fills["exec_qty"] = fill_qty[:n_fills]
        fills["fee"] = fill_fee[:n_fills]
        fills["mid_at_fill"] = fill_mid[:n_fills]
        fills["spread_at_fill"] = fill_spread[:n_fills]

    terminal_mid = float(mid[-1]) if len(mid) else 0.0
    attribution = decompose_fills_pnl(
        fills, ts, mid, horizons_s=(1.0, 5.0, 30.0), terminal_mid=terminal_mid
    )

    final_pnl = float(equity[-1]) if len(equity) else 0.0
    max_dd = float(np.min(equity - np.maximum.accumulate(equity))) if len(equity) else 0.0
    otr = float(n_submitted / n_fills) if n_fills > 0 else float("nan")
    cancel_ratio = float(n_canceled / n_submitted) if n_submitted > 0 else 0.0

    metrics = {
        "variant": variant_name,
        "queue_model": queue_model,
        "maker_fee_bps": round(maker_fee * 1e4, 4),
        "latency_ms": latency_ms,
        "final_pnl": final_pnl,
        "equity_std": float(np.std(equity)) if len(equity) else 0.0,
        "max_drawdown": max_dd,
        "position_std_lots": float(np.std(pos_lots)) if len(pos_lots) else 0.0,
        "position_absmax_lots": float(np.max(np.abs(pos_lots))) if len(pos_lots) else 0.0,
        "n_trades_engine": int(rec["num_trades"][-1]) if len(rec) else 0,
        "n_fills_logged": int(n_fills),
        "n_submitted": int(n_submitted),
        "n_canceled": int(n_canceled),
        "fill_rate": float(n_fills / n_submitted) if n_submitted > 0 else 0.0,
        "order_to_trade_ratio": otr,
        "cancel_to_submit_ratio": cancel_ratio,
        "avg_calibrated_sigma_ticks": float(avg_sigma),
        "avg_calibrated_A": float(avg_A),
        "avg_calibrated_k_ticks": float(avg_k),
        "attribution": attribution,
    }
    series = {
        "timestamp": ts,
        "mid": mid,
        "position_lots": pos_lots,
        "equity": equity,
    }
    return {"metrics": metrics, "series": series}


def _load_feed_and_meta(feed_path: str, tick_override: float | None, lot_override: float | None):
    raw = np.load(feed_path)
    events = raw["data"]
    meta_path = feed_path.replace(".npz", ".meta.json")
    meta = {}
    if os.path.exists(meta_path):
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
    tick_size = float(tick_override or meta.get("tick_size") or 0.01)
    lot_size = float(lot_override or meta.get("lot_size") or 1.0)
    return events, meta, tick_size, lot_size


def main():
    ap = argparse.ArgumentParser(
        description="Run Layers 2–3 GLFT + microstructure + PnL attribution suite on hftbacktest"
    )
    ap.add_argument("--feed", default=DEFAULT_FEED)
    ap.add_argument("--tick-size", type=float, default=None)
    ap.add_argument("--lot-size", type=float, default=None)
    ap.add_argument("--order-qty", type=float, default=None, help="Quote size in base units (default: max(lot_size, 10*lot_size if <0.01))")
    ap.add_argument("--gamma", type=float, default=0.05)
    ap.add_argument("--xi", type=float, default=0.05)
    ap.add_argument("--max-pos-lots", type=float, default=20.0)
    ap.add_argument("--requote-ms", type=float, default=100.0)
    ap.add_argument("--latency-ms", type=float, default=10.0)
    ap.add_argument("--maker-fee-bps", type=float, default=-0.5, help="Baseline maker fee in bps (negative = rebate)")
    ap.add_argument("--queue-model", choices=["prob_queue", "risk_adverse", "log_prob"], default="prob_queue")
    ap.add_argument("--out-prefix", default="track_a_glft")
    args = ap.parse_args()

    if not os.path.exists(args.feed):
        raise SystemExit(f"Feed not found: {args.feed}")

    events, meta, tick_size, lot_size = _load_feed_and_meta(
        args.feed, args.tick_size, args.lot_size
    )
    order_qty = args.order_qty if args.order_qty is not None else (0.1 if lot_size <= 0.001 else lot_size)
    maker_fee = args.maker_fee_bps * 1e-4

    print(f"Loaded {len(events):,} events from {args.feed} (tick={tick_size}, lot={lot_size}, qty={order_qty})")
    print("Calibrating baseline (sigma, A, k) from feed...")
    cal = calibrate_from_events(events, tick_size=tick_size, bucket_s=1.0)
    print(
        f"  Calibration: duration={cal.duration_seconds:.1f}s  trades={cal.n_trades:,}  "
        f"sigma={cal.sigma_ticks_per_sqrt_s:.3f} ticks/sqrt(s)  "
        f"A={cal.A_per_s:.3f}/s  k={cal.k_per_tick:.4f}/tick (R2={cal.fit_r2:.3f})  "
        f"median_spread={cal.median_spread_ticks:.1f} ticks"
    )

    init_sigma = cal.sigma_ticks_per_sqrt_s if np.isfinite(cal.sigma_ticks_per_sqrt_s) else 1.0
    init_A = cal.A_per_s if np.isfinite(cal.A_per_s) else 1.0
    init_k = cal.k_per_tick if np.isfinite(cal.k_per_tick) else 0.5

    # Set naive AS half-spread to match initial GLFT half-spread scale for fair comparison
    init_hs, init_sk = glft_quote_offsets(init_sigma, init_A, init_k, args.gamma, args.xi, 1.0)
    naive_hs = float(max(2.0, min(20.0, init_hs if np.isfinite(init_hs) else 3.0)))
    naive_sk = float(max(0.25, min(5.0, init_sk if np.isfinite(init_sk) else 0.5)))

    common = dict(
        gamma=args.gamma,
        xi=args.xi,
        order_qty=order_qty,
        max_pos_lots=args.max_pos_lots,
        requote_ms=args.requote_ms,
        maker_fee=maker_fee,
        latency_ms=args.latency_ms,
        queue_model=args.queue_model,
        naive_half_spread_ticks=naive_hs,
        naive_skew_ticks=naive_sk,
    )

    ablation_specs = [
        ("symmetric", 0),
        ("as_naive", 1),
        ("glft_calibrated", 2),
        ("glft_micro_guarded", 3),
    ]
    ablation = {}
    ts_dump = {}

    def ds(arr, n=4000):
        step = max(1, len(arr) // n)
        return arr[::step]

    print("\n=== 4-Way Ablation (Layers 2–3) ===")
    for name, mode in ablation_specs:
        res = run_glft_variant(
            events, tick_size, lot_size, mode, name, init_sigma, init_A, init_k, **common
        )
        m = res["metrics"]
        a = m["attribution"]
        mo5 = a["markouts"]["5s"]["markout_pnl"]
        mo30 = a["markouts"]["30s"]["markout_pnl"]
        print(
            f"  {name:20s} pnl={m['final_pnl']:9.4f}  pos_std={m['position_std_lots']:5.2f}  "
            f"fills={m['n_fills_logged']:5d}  OTR={m['order_to_trade_ratio']:6.1f}  "
            f"spread={a['spread_capture']:8.4f}  mo5s={mo5:8.4f}  mo30s={mo30:8.4f}  fee={a['total_fee']:7.4f}"
        )
        ablation[name] = m
        s = res["series"]
        ts_dump[f"{name}_ts"] = ds(s["timestamp"])
        ts_dump[f"{name}_mid"] = ds(s["mid"])
        ts_dump[f"{name}_pos"] = ds(s["position_lots"])
        ts_dump[f"{name}_eq"] = ds(s["equity"])

    # Fee-tier & queue-model sensitivity on glft_micro_guarded
    print("\n=== Fee-Tier & Queue-Model Sensitivity (glft_micro_guarded) ===")
    sensitivity = {}
    for qm in ("prob_queue", "risk_adverse"):
        for fee_bps in (-0.5, 0.0, 2.0):
            key = f"{qm}_fee_{fee_bps:g}bps"
            cfg = dict(common)
            cfg["queue_model"] = qm
            cfg["maker_fee"] = fee_bps * 1e-4
            res = run_glft_variant(
                events, tick_size, lot_size, 3, key, init_sigma, init_A, init_k, **cfg
            )
            m = res["metrics"]
            a = m["attribution"]
            print(
                f"  {key:28s} pnl={m['final_pnl']:9.4f}  fills={m['n_fills_logged']:5d}  "
                f"spread={a['spread_capture']:8.4f}  mo30s={a['markouts']['30s']['markout_pnl']:8.4f}  "
                f"fee={a['total_fee']:7.4f}  net_bps={a['net_pnl_bps']:6.2f}"
            )
            sensitivity[key] = m

    summary = {
        "feed": {
            "path": os.path.relpath(args.feed, ROOT).replace("\\", "/"),
            "meta": meta,
            "tick_size": tick_size,
            "lot_size": lot_size,
            "order_qty": order_qty,
        },
        "calibration": {
            "duration_seconds": cal.duration_seconds,
            "n_trades": cal.n_trades,
            "sigma_ticks_per_sqrt_s": cal.sigma_ticks_per_sqrt_s,
            "sigma_price_per_sqrt_s": cal.sigma_price_per_sqrt_s,
            "A_per_s": cal.A_per_s,
            "k_per_tick": cal.k_per_tick,
            "k_per_price": cal.k_per_price,
            "fit_r2": cal.fit_r2,
            "mean_spread_ticks": cal.mean_spread_ticks,
            "median_spread_ticks": cal.median_spread_ticks,
        },
        "config": {
            "gamma": args.gamma,
            "xi": args.xi,
            "max_pos_lots": args.max_pos_lots,
            "requote_ms": args.requote_ms,
            "latency_ms": args.latency_ms,
            "baseline_maker_fee_bps": args.maker_fee_bps,
            "baseline_queue_model": args.queue_model,
        },
        "ablation": ablation,
        "sensitivity": sensitivity,
    }

    os.makedirs(RESULTS, exist_ok=True)
    out_json = os.path.join(RESULTS, f"{args.out_prefix}_summary.json")
    out_npz = os.path.join(RESULTS, f"{args.out_prefix}_timeseries.npz")
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)
    np.savez_compressed(out_npz, **ts_dump)
    print(f"\nWrote {out_json} and {out_npz}")


if __name__ == "__main__":
    main()
