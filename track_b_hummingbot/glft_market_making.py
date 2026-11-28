"""GLFT + Microstructure + Risk-Guarded Market Making as a Hummingbot v2 script
(Layer 3–4 counterpart to `track_a_hftbacktest/run_glft_hft.py`).

Upgrades `as_market_making.py` with the three production extensions required for
live / long-horizon paper trading:
  1. Steady-state GLFT (2013) asymptotic quotes + hard inventory cap (`max_pos_lots`),
     removing the finite-horizon (T - t) terminal collapse.
  2. Top-of-book microprice + 5-level Order Book Imbalance (OBI) fair-price skew
     to mitigate adverse selection.
  3. Fee-aware minimum profitable spread floor + cancel-hysteresis / minimum order
     lifetime throttling (OTR control) + structured JSONL telemetry for exact
     1s / 5s / 30s markout and PnL attribution via `parse_hummingbot_logs.py`.

Copy into Hummingbot `scripts/` and start via:
    start --script glft_market_making.py
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from collections import deque
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Dict, List, Optional

from pydantic import Field

from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.core.data_type.common import MarketDict, OrderType, PriceType, TradeType
from hummingbot.core.data_type.order_candidate import OrderCandidate
from hummingbot.core.event.events import OrderFilledEvent
from hummingbot.strategy.strategy_v2_base import StrategyV2Base, StrategyV2ConfigBase


def compute_glft_coeffs_py(xi: float, gamma: float, delta: float, A: float, k: float):
    """Pure-Python GLFT steady-state coefficients (c1, c2) matching `src/glft_model.py`."""
    x = xi * delta / k
    c1 = (1.0 / (xi * delta)) * math.log(1.0 + x)
    exponent = (k / (xi * delta)) + 1.0
    power_term = (math.e * (1.0 + x)) if x < 1e-8 else math.exp(exponent * math.log(1.0 + x))
    c2 = math.sqrt((gamma / (2.0 * A * delta * k)) * power_term)
    return c1, c2


class GLFTConfig(StrategyV2ConfigBase):
    script_file_name: str = os.path.basename(__file__)
    controllers_config: List[str] = []
    exchange: str = Field("binance_perpetual_testnet")
    trading_pair: str = Field("ETH-USDT")
    order_amount: Decimal = Field(Decimal("0.05"))
    tick_size: Decimal = Field(Decimal("0.01"))
    order_refresh_time: float = Field(1.0)         # control loop interval (seconds)
    min_order_lifetime: float = Field(2.0)         # OTR guard: min seconds before cancel/replace
    requote_hysteresis_ticks: int = Field(1)       # only replace if target moves > N ticks
    gamma: float = Field(0.05)                     # GLFT risk aversion
    xi: float = Field(0.05)                        # GLFT inventory penalty
    arrival_A: float = Field(1.5)                  # baseline arrival intensity (events/s)
    arrival_k_ticks: float = Field(0.5)            # exponential decay rate (1/tick)
    max_pos_lots: float = Field(10.0)              # hard inventory cap in multiples of order_amount
    vol_window: int = Field(120)                   # mid samples for realized volatility
    maker_fee_bps: float = Field(2.0)              # maker fee bps (negative for rebate)
    min_half_spread_ticks: float = Field(1.0)      # minimum half-spread floor in ticks
    w_microprice: float = Field(1.0)               # weight on top-of-book microprice skew
    w_obi: float = Field(1.0)                      # weight on 5-level OBI (in ticks)
    max_alpha_ticks: float = Field(6.0)            # clamp on fair-price alpha shift
    telemetry_path: str = Field("data/glft_telemetry.jsonl")

    def update_markets(self, markets: MarketDict) -> MarketDict:
        markets[self.exchange] = markets.get(self.exchange, set()) | {self.trading_pair}
        return markets


class GLFTMarketMaking(StrategyV2Base):
    create_timestamp = 0.0

    def __init__(self, connectors: Dict[str, ConnectorBase], config: GLFTConfig):
        super().__init__(connectors, config)
        self.config = config
        self._mids: deque = deque(maxlen=config.vol_window)
        self._inventory_lots: float = 0.0
        self._last_bid_ts: float = 0.0
        self._last_ask_ts: float = 0.0
        self._submitted_orders: int = 0
        self._canceled_orders: int = 0
        self._filled_orders: int = 0
        os.makedirs(os.path.dirname(config.telemetry_path) or ".", exist_ok=True)

    def _log_telemetry(self, payload: dict) -> None:
        payload["ts_ns"] = time.time_ns()
        with open(self.config.telemetry_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload) + "\n")

    def _quantize_price(self, price: float, is_bid: bool) -> Decimal:
        tick = self.config.tick_size
        units = Decimal(str(price)) / tick
        q = units.to_integral_value(rounding=ROUND_FLOOR if is_bid else ROUND_CEILING)
        return q * tick

    def _estimate_sigma_ticks(self) -> Optional[float]:
        if len(self._mids) < max(15, self.config.vol_window // 4):
            return None
        tick = float(self.config.tick_size)
        pts = list(self._mids)
        ss = 0.0
        for i in range(1, len(pts)):
            d = (pts[i] - pts[i - 1]) / tick
            ss += d * d
        dt_s = max(float(self.config.order_refresh_time), 0.1)
        return math.sqrt(ss / ((len(pts) - 1) * dt_s))

    def _book_microstructure(self):
        conn = self.connectors[self.config.exchange]
        ob = conn.get_order_book(self.config.trading_pair)
        bids = list(ob.bid_entries())[:5]
        asks = list(ob.ask_entries())[:5]
        if not bids or not asks:
            return None
        bb, bbq = float(bids[0].price), float(bids[0].amount)
        ba, baq = float(asks[0].price), float(asks[0].amount)
        if ba <= bb:
            return None
        tick = float(self.config.tick_size)
        mid = 0.5 * (bb + ba)
        spread_ticks = (ba - bb) / tick
        denom_top = bbq + baq
        mp_skew = 0.5 * spread_ticks * ((bbq - baq) / denom_top) if denom_top > 0 else 0.0
        bid_v5 = sum(float(e.amount) for e in bids)
        ask_v5 = sum(float(e.amount) for e in asks)
        obi = (bid_v5 - ask_v5) / (bid_v5 + ask_v5) if (bid_v5 + ask_v5) > 0 else 0.0
        return bb, ba, mid, spread_ticks, mp_skew, obi

    def on_tick(self):
        snap = self._book_microstructure()
        if snap is None:
            return
        bb, ba, mid, spread_ticks, mp_skew, obi = snap
        self._mids.append(mid)
        self._log_telemetry({"type": "mid", "mid": mid, "bid": bb, "ask": ba})

        if self.create_timestamp > self.current_timestamp:
            return
        sigma_ticks = self._estimate_sigma_ticks()
        if sigma_ticks is None:
            return

        tick = float(self.config.tick_size)
        c1, c2 = compute_glft_coeffs_py(
            self.config.xi, self.config.gamma, 1.0, self.config.arrival_A, self.config.arrival_k_ticks
        )
        half_spread_ticks = c1 + 0.5 * c2 * sigma_ticks
        skew_ticks = c2 * sigma_ticks

        # Fee-aware minimum profitable spread floor
        fee_floor_ticks = max(0.0, (self.config.maker_fee_bps * 1e-4) * mid / tick)
        half_spread_ticks = max(half_spread_ticks, self.config.min_half_spread_ticks, fee_floor_ticks + 0.5)

        vol_scale = max(sigma_ticks, 1.0)
        alpha_ticks = self.config.w_microprice * mp_skew + vol_scale * (self.config.w_obi * obi)
        alpha_cap = self.config.max_alpha_ticks * vol_scale
        alpha_ticks = max(-alpha_cap, min(alpha_cap, alpha_ticks))

        fair_tick = (mid / tick) + alpha_ticks
        res_tick = fair_tick - skew_ticks * self._inventory_lots

        desired_bid = self._quantize_price((res_tick - half_spread_ticks) * tick, is_bid=True)
        desired_ask = self._quantize_price((res_tick + half_spread_ticks) * tick, is_bid=False)

        # Post-only safety
        ba_dec = self._quantize_price(ba, is_bid=True)
        bb_dec = self._quantize_price(bb, is_bid=False)
        if desired_bid >= ba_dec:
            desired_bid = ba_dec - self.config.tick_size
        if desired_ask <= bb_dec:
            desired_ask = bb_dec + self.config.tick_size

        bid_ok = self._inventory_lots < self.config.max_pos_lots
        ask_ok = self._inventory_lots > -self.config.max_pos_lots

        # Asymmetric cancel hysteresis (pull back immediately if too aggressive; throttle passive improvements)
        bid_exists = False
        ask_exists = False
        now = float(self.current_timestamp)
        hyst_px = Decimal(self.config.requote_hysteresis_ticks) * self.config.tick_size

        for order in self.get_active_orders(connector_name=self.config.exchange):
            if order.is_buy:
                aged = (now - self._last_bid_ts) >= self.config.min_order_lifetime
                too_aggressive = order.price > desired_bid
                if (not bid_ok) or (order.price >= ba_dec) or too_aggressive or ((desired_bid - order.price) > hyst_px and aged):
                    self.cancel(self.config.exchange, order.trading_pair, order.client_order_id)
                    self._canceled_orders += 1
                else:
                    bid_exists = True
            else:
                aged = (now - self._last_ask_ts) >= self.config.min_order_lifetime
                too_aggressive = order.price < desired_ask
                if (not ask_ok) or (order.price <= bb_dec) or too_aggressive or ((order.price - desired_ask) > hyst_px and aged):
                    self.cancel(self.config.exchange, order.trading_pair, order.client_order_id)
                    self._canceled_orders += 1
                else:
                    ask_exists = True

        proposal: List[OrderCandidate] = []
        if bid_ok and not bid_exists:
            proposal.append(
                OrderCandidate(
                    trading_pair=self.config.trading_pair,
                    is_maker=True,
                    order_type=OrderType.LIMIT_MAKER,
                    order_side=TradeType.BUY,
                    amount=self.config.order_amount,
                    price=desired_bid,
                )
            )
        if ask_ok and not ask_exists:
            proposal.append(
                OrderCandidate(
                    trading_pair=self.config.trading_pair,
                    is_maker=True,
                    order_type=OrderType.LIMIT_MAKER,
                    order_side=TradeType.SELL,
                    amount=self.config.order_amount,
                    price=desired_ask,
                )
            )

        if proposal:
            adjusted = self.connectors[self.config.exchange].budget_checker.adjust_candidates(
                proposal, all_or_none=False
            )
            for cand in adjusted:
                if cand.amount <= Decimal("0"):
                    continue
                if cand.order_side == TradeType.BUY:
                    self.buy(
                        connector_name=self.config.exchange,
                        trading_pair=cand.trading_pair,
                        amount=cand.amount,
                        order_type=cand.order_type,
                        price=cand.price,
                    )
                    self._last_bid_ts = now
                else:
                    self.sell(
                        connector_name=self.config.exchange,
                        trading_pair=cand.trading_pair,
                        amount=cand.amount,
                        order_type=cand.order_type,
                        price=cand.price,
                    )
                    self._last_ask_ts = now
                self._submitted_orders += 1
                self._log_telemetry(
                    {
                        "type": "submit",
                        "side": cand.order_side.name,
                        "price": float(cand.price),
                        "amount": float(cand.amount),
                        "mid": mid,
                        "inv_lots": self._inventory_lots,
                    }
                )

        self.create_timestamp = now + self.config.order_refresh_time

    def did_fill_order(self, event: OrderFilledEvent):
        unit = float(self.config.order_amount)
        delta = (float(event.amount) / unit) if unit else 0.0
        self._inventory_lots += delta if event.trade_type == TradeType.BUY else -delta
        self._filled_orders += 1
        mid_now = self._mids[-1] if self._mids else float(event.price)
        fee_quote = float(getattr(event.trade_fee, "flat_fees", [{}])[0].amount) if getattr(event, "trade_fee", None) and getattr(event.trade_fee, "flat_fees", None) else 0.0
        self._log_telemetry(
            {
                "type": "fill",
                "side": event.trade_type.name,
                "price": float(event.price),
                "amount": float(event.amount),
                "fee": fee_quote,
                "mid_at_fill": mid_now,
                "inv_lots": self._inventory_lots,
                "submitted_total": self._submitted_orders,
                "canceled_total": self._canceled_orders,
            }
        )
        self.log_with_clock(
            logging.INFO,
            f"GLFT FILL {event.trade_type.name} {float(event.amount)} @ {float(event.price)} "
            f"| inv={self._inventory_lots:.2f} lots | OTR={self._submitted_orders / max(1, self._filled_orders):.1f}",
        )
