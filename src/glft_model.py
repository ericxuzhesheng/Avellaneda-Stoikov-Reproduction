"""GLFT (Gueant-Lehalle-Fernandez-Tapia, 2013) market-making model, empirical
parameter calibration (A, k, sigma), and order-book microstructure signals.

Design aligns with canonical open-source implementations in `nkaz001/hftbacktest`
(GLFT market making & order arrival intensity calibration) and extends raw
Avellaneda-Stoikov (2008) for live/L2 markets:

1. GLFT steady-state asymptotic coefficients (no finite-horizon T-t collapse):
       c1 = (1 / (xi * delta)) * ln(1 + xi * delta / k)
       c2 = sqrt( (gamma / (2 * A * delta * k)) * (1 + xi * delta / k)^(k / (xi * delta) + 1) )
   Note: When quoting in ticks with lot size `delta` (default 1.0), the classic
   hftbacktest formulation gives:
       half_spread_ticks = c1 + (delta / 2) * c2 * sigma_ticks
       skew_ticks        = c2 * sigma_ticks
       bid_tick          = fair_tick - half_spread_ticks - skew_ticks * q
       ask_tick          = fair_tick + half_spread_ticks - skew_ticks * q
   (Equivalently, reservation_tick = fair_tick - skew_ticks * q.)

2. Rolling/offline empirical calibration from L2 + trade streams:
   - Realized mid-price volatility `sigma` in price units / sqrt(s) and ticks / sqrt(s).
   - Arrival intensity lambda(delta) = A * exp(-k * delta) via cumulative depth-hit
     counting (`measure_trading_intensity`) + log-linear OLS.

3. Microstructure fair-price adjustments (adverse-selection defense):
   - Volume-weighted top-of-book microprice & multi-level Order Book Imbalance (OBI).
   - Cont-Kukanov-Stoikov Order Flow Imbalance (OFI).
   - Rolling Trade Flow Imbalance (TFI).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Tuple

import numpy as np
from numba import njit


@njit(cache=True)
def compute_glft_coeffs(
    xi: float,
    gamma: float,
    delta: float,
    A: float,
    k: float,
) -> Tuple[float, float]:
    """Compute GLFT (2013) steady-state asymptotic coefficients (c1, c2).

    Matches the formulation in Gueant, Lehalle & Fernandez-Tapia (2013),
    "Dealing with the inventory risk: a solution to the market making problem",
    and the `nkaz001/hftbacktest` GLFT reference implementation.

    Parameters
    ----------
    xi : float
        Inventory risk penalty / effective risk aversion parameter (> 0).
        Typically set equal to `gamma` in standard symmetric GLFT.
    gamma : float
        Absolute risk aversion coefficient (> 0).
    delta : float
        Order size unit (lot multiplier, > 0). Usually 1.0 when inventory `q`
        is measured in multiples of the quoting order size.
    A : float
        Baseline arrival intensity at zero distance from mid (events / second, > 0).
    k : float
        Exponential arrival decay rate per unit distance (1 / tick or 1 / price, > 0).

    Returns
    -------
    (c1, c2) : tuple of float
        `c1` is the liquidity/intensity spread component; `c2` scales volatility
        into inventory skew and risk-adjusted half-spread.
    """
    if xi <= 0.0 or gamma <= 0.0 or delta <= 0.0 or A <= 0.0 or k <= 0.0:
        return np.nan, np.nan
    inv_k = 1.0 / k
    x = xi * delta * inv_k
    c1 = (1.0 / (xi * delta)) * math.log(1.0 + x)
    # Exact GLFT exponent: (1 + xi*delta/k)^(k/(xi*delta) + 1)
    exponent = (k / (xi * delta)) + 1.0
    # Guard against overflow for very small xi*delta/k where (1+x)^(1/x) -> e
    if x < 1e-8:
        power_term = math.e * (1.0 + x)
    else:
        power_term = math.exp(exponent * math.log(1.0 + x))
    c2 = math.sqrt((gamma / (2.0 * A * delta * k)) * power_term)
    return c1, c2


@njit(cache=True)
def glft_quote_offsets(
    sigma_ticks: float,
    A: float,
    k_ticks: float,
    gamma: float,
    xi: float = -1.0,
    delta: float = 1.0,
) -> Tuple[float, float]:
    """Return `(half_spread_ticks, skew_ticks)` for GLFT quoting in tick units."""
    eff_xi = gamma if xi <= 0.0 else xi
    c1, c2 = compute_glft_coeffs(eff_xi, gamma, delta, A, k_ticks)
    half_spread = c1 + 0.5 * delta * c2 * sigma_ticks
    skew = c2 * sigma_ticks
    return half_spread, skew


@njit(cache=True)
def measure_trading_intensity(
    order_arrival_depth: np.ndarray,
    bin_step_ticks: float,
    max_bins: int,
) -> Tuple[np.ndarray, int]:
    """Count cumulative trade arrivals reaching at least depth bin `j`.

    Following `nkaz001/hftbacktest`, a market order that prints at distance `d`
    ticks from mid would have filled any passive limit order resting at distance
    `<= d`. Therefore each observation increments bins `0 .. bin_idx` (inclusive).

    Parameters
    ----------
    order_arrival_depth : 1D float64 array
        Non-negative distances from mid-price (in ticks) observed per interval
        (e.g. max adverse trade excursion in each 1-second bucket, or per trade).
    bin_step_ticks : float
        Bin width in ticks (e.g. 0.5 or 1.0).
    max_bins : int
        Maximum number of depth bins to track.

    Returns
    -------
    counts : float64 array of length `max_bins`
    used_bins : int
        Highest populated bin index + 1.
    """
    out = np.zeros(max_bins, dtype=np.float64)
    max_idx = 0
    for i in range(len(order_arrival_depth)):
        d = order_arrival_depth[i]
        if not np.isfinite(d) or d <= 0.0:
            continue
        # Bin j represents distance (j + 1) * bin_step_ticks
        idx = int(math.floor(d / bin_step_ticks)) - 1
        if idx < 0:
            idx = 0
        if idx >= max_bins:
            idx = max_bins - 1
        for j in range(idx + 1):
            out[j] += 1.0
        if idx + 1 > max_idx:
            max_idx = idx + 1
    return out, max_idx


@njit(cache=True)
def linear_regression_ols(x: np.ndarray, y: np.ndarray) -> Tuple[float, float, float]:
    """Numba-friendly OLS returning `(slope, intercept, r2)`."""
    n = len(x)
    if n < 2:
        return np.nan, np.nan, np.nan
    sx = 0.0
    sy = 0.0
    sx2 = 0.0
    sxy = 0.0
    for i in range(n):
        xi = x[i]
        yi = y[i]
        sx += xi
        sy += yi
        sx2 += xi * xi
        sxy += xi * yi
    denom = n * sx2 - sx * sx
    if abs(denom) < 1e-18:
        return np.nan, np.nan, np.nan
    slope = (n * sxy - sx * sy) / denom
    intercept = (sy - slope * sx) / n
    y_mean = sy / n
    ss_tot = 0.0
    ss_res = 0.0
    for i in range(n):
        yi = y[i]
        y_hat = slope * x[i] + intercept
        ss_tot += (yi - y_mean) ** 2
        ss_res += (yi - y_hat) ** 2
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-18 else 0.0
    return slope, intercept, r2


@njit(cache=True)
def fit_arrival_intensity(
    order_arrival_depth: np.ndarray,
    window_seconds: float,
    bin_step_ticks: float = 0.5,
    max_bins: int = 80,
    min_count: float = 3.0,
) -> Tuple[float, float, float]:
    """Fit lambda(delta) = A * exp(-k * delta) in tick units via log-linear OLS.

    Parameters
    ----------
    order_arrival_depth : 1D float64 array
        Observed arrival depths in ticks (e.g., max excursion per 1s bucket or
        trade distances from prevailing mid-price).
    window_seconds : float
        Total elapsed duration (seconds) over which the observations were gathered.
        Counts are divided by `window_seconds` to yield arrivals/second.
    bin_step_ticks : float
        Width of each depth bin in ticks.
    max_bins : int
        Maximum depth bins considered.
    min_count : float
        Minimum cumulative hit count required to include a bin in the log-linear
        fit (avoids noisy single-hit tail bins).

    Returns
    -------
    (A, k_ticks, r2) : tuple of float
        `A` in events/second, `k_ticks` in 1/tick, and log-linear R^2.
        Returns `(nan, nan, nan)` if fewer than 2 valid bins exist or slope >= 0.
    """
    if window_seconds <= 0.0:
        return np.nan, np.nan, np.nan
    counts, used = measure_trading_intensity(order_arrival_depth, bin_step_ticks, max_bins)
    if used < 2:
        return np.nan, np.nan, np.nan

    # Gather bins with sufficient counts to keep the exponential fit stable.
    xs = np.empty(used, dtype=np.float64)
    ys = np.empty(used, dtype=np.float64)
    m = 0
    for j in range(used):
        if counts[j] >= min_count:
            xs[m] = (j + 1) * bin_step_ticks
            ys[m] = math.log(counts[j] / window_seconds)
            m += 1
    if m < 2:
        return np.nan, np.nan, np.nan

    slope, intercept, r2 = linear_regression_ols(xs[:m], ys[:m])
    if not np.isfinite(slope) or slope >= -1e-9:
        return np.nan, np.nan, np.nan
    k_ticks = -slope
    A = math.exp(intercept)
    return A, k_ticks, r2


@njit(cache=True)
def realized_volatility_ticks(mid_ticks: np.ndarray, sample_interval_s: float) -> float:
    """Compute realized price volatility in ticks / sqrt(second)."""
    n = len(mid_ticks)
    if n < 3 or sample_interval_s <= 0.0:
        return np.nan
    ss = 0.0
    count = 0
    for i in range(1, n):
        a = mid_ticks[i - 1]
        b = mid_ticks[i]
        if np.isfinite(a) and np.isfinite(b) and a > 0.0 and b > 0.0:
            d = b - a
            ss += d * d
            count += 1
    if count < 2:
        return np.nan
    return math.sqrt(ss / (count * sample_interval_s))


@njit(cache=True)
def microprice_skew_ticks(
    best_bid_tick: float,
    best_ask_tick: float,
    best_bid_qty: float,
    best_ask_qty: float,
) -> float:
    """Top-of-book microprice minus mid-price, expressed in ticks.

    microprice = (bid * ask_qty + ask * bid_qty) / (bid_qty + ask_qty)
    microprice - mid = 0.5 * spread * (bid_qty - ask_qty) / (bid_qty + ask_qty)
    """
    denom = best_bid_qty + best_ask_qty
    if denom <= 0.0 or best_ask_tick <= best_bid_tick:
        return 0.0
    spread = best_ask_tick - best_bid_tick
    imbalance = (best_bid_qty - best_ask_qty) / denom
    return 0.5 * spread * imbalance


@njit(cache=True)
def order_flow_imbalance_step(
    prev_bid_tick: int,
    prev_bid_qty: float,
    prev_ask_tick: int,
    prev_ask_qty: float,
    bid_tick: int,
    bid_qty: float,
    ask_tick: int,
    ask_qty: float,
) -> float:
    """Single-step Cont-Kukanov-Stoikov (2014) Level-1 Order Flow Imbalance (OFI)."""
    if prev_bid_tick <= 0 or prev_ask_tick <= 0:
        return 0.0
    if bid_tick > prev_bid_tick:
        e_b = bid_qty
    elif bid_tick == prev_bid_tick:
        e_b = bid_qty - prev_bid_qty
    else:
        e_b = -prev_bid_qty

    if ask_tick < prev_ask_tick:
        e_a = ask_qty
    elif ask_tick == prev_ask_tick:
        e_a = ask_qty - prev_ask_qty
    else:
        e_a = -prev_ask_qty

    return e_b - e_a


@dataclass
class CalibrationSummary:
    """Offline calibration snapshot for reporting and reproducibility."""

    tick_size: float
    duration_seconds: float
    n_trades: int
    sigma_ticks_per_sqrt_s: float
    sigma_price_per_sqrt_s: float
    A_per_s: float
    k_per_tick: float
    k_per_price: float
    fit_r2: float
    mean_spread_ticks: float
    median_spread_ticks: float


def calibrate_from_events(
    events: np.ndarray,
    tick_size: float,
    bucket_s: float = 1.0,
    bin_step_ticks: float = 0.5,
    max_bins: int = 80,
) -> CalibrationSummary:
    """Calibrate `(sigma, A, k)` directly from an `hftbacktest` event array.

    Reconstructs top-of-book BBO from depth/snapshot events, samples mid-price
    at `bucket_s` intervals for realized volatility, and measures per-bucket max
    trade arrival distance from prevailing mid-price to fit `lambda(d) = A*exp(-k*d)`.
    """
    from hftbacktest import (
        BacktestAsset,
        HashMapMarketDepthBacktest,
        BUY_EVENT,
        SELL_EVENT,
    )

    asset = (
        BacktestAsset()
        .data([events])
        .linear_asset(1.0)
        .constant_order_latency(0, 0)
        .risk_adverse_queue_model()
        .no_partial_fill_exchange()
        .trading_value_fee_model(0.0, 0.0)
        .tick_size(tick_size)
        .lot_size(1.0)
        .last_trades_capacity(10_000)
    )
    hbt = HashMapMarketDepthBacktest([asset])
    mids, spreads, depths, n_trades = _scan_calibration_series(
        hbt, int(bucket_s * 1e9), tick_size, BUY_EVENT, SELL_EVENT
    )
    hbt.close()

    valid_mids = mids[np.isfinite(mids) & (mids > 0.0)]
    valid_spreads = spreads[np.isfinite(spreads) & (spreads > 0.0)]
    duration_s = float(len(valid_mids)) * bucket_s
    sigma_ticks = float(realized_volatility_ticks(valid_mids, bucket_s))
    A, k_ticks, r2 = fit_arrival_intensity(
        depths,
        window_seconds=max(duration_s, bucket_s),
        bin_step_ticks=bin_step_ticks,
        max_bins=max_bins,
    )
    return CalibrationSummary(
        tick_size=float(tick_size),
        duration_seconds=duration_s,
        n_trades=int(n_trades),
        sigma_ticks_per_sqrt_s=sigma_ticks,
        sigma_price_per_sqrt_s=sigma_ticks * tick_size if np.isfinite(sigma_ticks) else float("nan"),
        A_per_s=float(A),
        k_per_tick=float(k_ticks),
        k_per_price=float(k_ticks / tick_size) if np.isfinite(k_ticks) else float("nan"),
        fit_r2=float(r2),
        mean_spread_ticks=float(np.mean(valid_spreads)) if len(valid_spreads) else float("nan"),
        median_spread_ticks=float(np.median(valid_spreads)) if len(valid_spreads) else float("nan"),
    )


@njit
def _scan_calibration_series(hbt, step_ns: int, tick_size: float, buy_flag: int, sell_flag: int):
    """Replay the event feed at `step_ns` buckets to sample mid, spread, and arrival depths."""
    cap = 200_000
    mids = np.full(cap, np.nan, dtype=np.float64)
    spreads = np.full(cap, np.nan, dtype=np.float64)
    # Two arrival depth observations per bucket (ask-side buy trades & bid-side sell trades)
    depths = np.full(cap * 2, np.nan, dtype=np.float64)
    t_idx = 0
    d_idx = 0
    total_trades = 0
    prev_mid_tick = np.nan

    while hbt.elapse(step_ns) == 0:
        depth = hbt.depth(0)
        bbt = depth.best_bid_tick
        bat = depth.best_ask_tick
        valid_book = bbt > 0 and bat > 0 and (bat - bbt) < 1_000_000 and bat > bbt

        trades = hbt.last_trades(0)
        n_tr = len(trades)
        total_trades += n_tr

        if valid_book:
            mid_tick = 0.5 * (bbt + bat)
            if t_idx < cap:
                mids[t_idx] = mid_tick
                spreads[t_idx] = float(bat - bbt)
                t_idx += 1

            # Measure max trade arrival excursion from prevailing mid (previous bucket's mid
            # if available, otherwise current mid) following nkaz001/hftbacktest methodology.
            ref_mid = prev_mid_tick if np.isfinite(prev_mid_tick) else mid_tick
            max_up = -1.0
            max_dn = -1.0
            for i in range(n_tr):
                tr = trades[i]
                tr_tick = tr.px / tick_size
                ev = tr.ev
                if (ev & buy_flag) == buy_flag:
                    dist = tr_tick - ref_mid
                    if dist > max_up:
                        max_up = dist
                elif (ev & sell_flag) == sell_flag:
                    dist = ref_mid - tr_tick
                    if dist > max_dn:
                        max_dn = dist
                else:
                    dist = abs(tr_tick - ref_mid)
                    if dist > max_up:
                        max_up = dist
            if max_up > 0.0 and d_idx < len(depths):
                depths[d_idx] = max_up
                d_idx += 1
            if max_dn > 0.0 and d_idx < len(depths):
                depths[d_idx] = max_dn
                d_idx += 1
            prev_mid_tick = mid_tick

        hbt.clear_last_trades(0)

    return mids[:t_idx], spreads[:t_idx], depths[:d_idx], total_trades
