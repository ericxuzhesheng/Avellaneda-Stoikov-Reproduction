"""Exact fill-level PnL decomposition, adverse-selection markout curves,
and backtest-vs-live fill-rate reconciliation.

Accounting identity enforced to floating-point precision:
    net_pnl
      = gross_trading_pnl - total_fee
      = spread_capture + inventory_mtm - total_fee
      = spread_capture + markout(H_max) + residual_inventory_mtm - total_fee

where for each fill i with side s_i in {+1 (BUY), -1 (SELL)}, quantity q_i > 0,
execution price p_i, prevailing mid-price m_i at fill time t_i, and terminal
mark price M_T:
    spread_capture_i         = s_i * q_i * (m_i - p_i)
    markout_i(tau)           = s_i * q_i * (m(t_i + tau) - m_i)
    inventory_mtm_i          = s_i * q_i * (M_T - m_i)
    residual_inventory_mtm_i = s_i * q_i * (M_T - m(t_i + H_max))
    gross_trading_pnl_i      = s_i * q_i * (M_T - p_i)

Sign convention:
- `spread_capture > 0` means buying below mid or selling above mid (passive edge).
- `markout(tau) < 0` means the mid-price moved against the market maker within
  `tau` seconds after getting filled (adverse selection cost).
- `total_fee < 0` represents a net Maker rebate (adds to `net_pnl`).
"""

from __future__ import annotations

from typing import Dict, Iterable, Sequence

import numpy as np


FILL_DTYPE = np.dtype(
    [
        ("ts_ns", np.int64),
        ("side", np.int8),        # +1 = BUY, -1 = SELL
        ("exec_price", np.float64),
        ("exec_qty", np.float64),
        ("fee", np.float64),      # positive = cost, negative = rebate
        ("mid_at_fill", np.float64),
        ("spread_at_fill", np.float64),
    ]
)


def _lookup_future_mid(
    mid_ts_ns: np.ndarray,
    mid_px: np.ndarray,
    target_ts_ns: np.ndarray,
) -> np.ndarray:
    """Look up the mid-price at or immediately after `target_ts_ns`.

    Falls back to the last available mid-price if `target_ts_ns` exceeds the
    end of the series (so markout at the end of a window smoothly connects to
    terminal MTM without NaN leakage).
    """
    if len(mid_ts_ns) == 0:
        return np.full(len(target_ts_ns), np.nan, dtype=np.float64)
    idx = np.searchsorted(mid_ts_ns, target_ts_ns, side="left")
    idx = np.clip(idx, 0, len(mid_px) - 1)
    return mid_px[idx]


def decompose_fills_pnl(
    fills: np.ndarray,
    mid_ts_ns: np.ndarray,
    mid_px: np.ndarray,
    horizons_s: Sequence[float] = (1.0, 5.0, 30.0),
    terminal_mid: float | None = None,
) -> Dict[str, object]:
    """Decompose net PnL into spread capture, markouts, inventory MTM, and fees.

    Parameters
    ----------
    fills : structured numpy array with `FILL_DTYPE`
    mid_ts_ns : 1D int64 sorted timestamps (nanoseconds)
    mid_px : 1D float64 mid-prices aligned with `mid_ts_ns`
    horizons_s : sequence of forward horizons in seconds (default 1s, 5s, 30s)
    terminal_mid : optional terminal mark-to-market price (defaults to `mid_px[-1]`)

    Returns
    -------
    dict with total dollar PnL components, bps-of-notional metrics, per-horizon
    markout and realized spread, and accounting residual check.
    """
    horizons = sorted(float(h) for h in horizons_s)
    if len(fills) == 0:
        return {
            "n_fills": 0,
            "notional_traded": 0.0,
            "gross_trading_pnl": 0.0,
            "spread_capture": 0.0,
            "inventory_mtm": 0.0,
            "residual_inventory_mtm": 0.0,
            "total_fee": 0.0,
            "net_pnl": 0.0,
            "accounting_error": 0.0,
            "spread_capture_bps": 0.0,
            "fee_bps": 0.0,
            "net_pnl_bps": 0.0,
            "markouts": {
                f"{h:g}s": {
                    "markout_pnl": 0.0,
                    "markout_bps": 0.0,
                    "adverse_selection_cost": 0.0,
                    "realized_spread_pnl": 0.0,
                    "realized_spread_bps": 0.0,
                }
                for h in horizons
            },
        }

    side = fills["side"].astype(np.float64)
    qty = fills["exec_qty"].astype(np.float64)
    px = fills["exec_price"].astype(np.float64)
    fee = fills["fee"].astype(np.float64)
    ts = fills["ts_ns"].astype(np.int64)
    mid_fill = fills["mid_at_fill"].astype(np.float64)

    # Backfill missing mid_at_fill from the mid series if needed.
    missing_mid = (~np.isfinite(mid_fill)) | (mid_fill <= 0.0)
    if np.any(missing_mid) and len(mid_ts_ns) > 0:
        mid_fill = mid_fill.copy()
        mid_fill[missing_mid] = _lookup_future_mid(mid_ts_ns, mid_px, ts[missing_mid])

    if terminal_mid is None:
        if len(mid_px) > 0:
            terminal_mid = float(mid_px[-1])
        else:
            terminal_mid = float(mid_fill[-1])

    signed_qty = side * qty
    notional = float(np.sum(qty * px))
    bps_scale = (1e4 / notional) if notional > 0.0 else 0.0

    # Exact decomposition
    gross_trading_pnl = float(np.sum(signed_qty * (terminal_mid - px)))
    spread_capture = float(np.sum(signed_qty * (mid_fill - px)))
    inventory_mtm = float(np.sum(signed_qty * (terminal_mid - mid_fill)))
    total_fee = float(np.sum(fee))
    net_pnl = gross_trading_pnl - total_fee

    markouts: Dict[str, Dict[str, float]] = {}
    max_h_markout = 0.0
    for h in horizons:
        target_ts = ts + int(round(h * 1e9))
        future_mid = _lookup_future_mid(mid_ts_ns, mid_px, target_ts)
        mo_pnl = float(np.sum(signed_qty * (future_mid - mid_fill)))
        realized_spread = spread_capture + mo_pnl
        markouts[f"{h:g}s"] = {
            "markout_pnl": mo_pnl,
            "markout_bps": mo_pnl * bps_scale,
            # Positive number = adverse selection drag
            "adverse_selection_cost": -mo_pnl,
            "realized_spread_pnl": realized_spread,
            "realized_spread_bps": realized_spread * bps_scale,
        }
        max_h_markout = mo_pnl

    residual_inventory_mtm = inventory_mtm - max_h_markout
    reconstructed = spread_capture + max_h_markout + residual_inventory_mtm - total_fee
    accounting_error = float(abs(net_pnl - reconstructed))

    return {
        "n_fills": int(len(fills)),
        "notional_traded": notional,
        "gross_trading_pnl": gross_trading_pnl,
        "spread_capture": spread_capture,
        "inventory_mtm": inventory_mtm,
        "residual_inventory_mtm": residual_inventory_mtm,
        "total_fee": total_fee,
        "net_pnl": net_pnl,
        "accounting_error": accounting_error,
        "spread_capture_bps": spread_capture * bps_scale,
        "inventory_mtm_bps": inventory_mtm * bps_scale,
        "fee_bps": total_fee * bps_scale,
        "net_pnl_bps": net_pnl * bps_scale,
        "markouts": markouts,
    }


def compare_fill_rates(
    backtest_fills: int,
    backtest_submitted: int,
    backtest_duration_s: float,
    live_fills: int,
    live_submitted: int,
    live_duration_s: float,
) -> Dict[str, float]:
    """Compare replay vs paper/live execution fill rates and quote-to-trade ratios."""
    bt_rate = (backtest_fills / backtest_submitted) if backtest_submitted > 0 else 0.0
    lv_rate = (live_fills / live_submitted) if live_submitted > 0 else 0.0
    bt_fpm = (backtest_fills / (backtest_duration_s / 60.0)) if backtest_duration_s > 0 else 0.0
    lv_fpm = (live_fills / (live_duration_s / 60.0)) if live_duration_s > 0 else 0.0
    return {
        "backtest_fill_rate": float(bt_rate),
        "live_fill_rate": float(lv_rate),
        "fill_rate_ratio_live_over_bt": float(lv_rate / bt_rate) if bt_rate > 0 else float("nan"),
        "fill_rate_diff_pp": float((lv_rate - bt_rate) * 100.0),
        "backtest_fills_per_min": float(bt_fpm),
        "live_fills_per_min": float(lv_fpm),
        "backtest_order_to_trade_ratio": float(backtest_submitted / backtest_fills) if backtest_fills > 0 else float("nan"),
        "live_order_to_trade_ratio": float(live_submitted / live_fills) if live_fills > 0 else float("nan"),
    }
