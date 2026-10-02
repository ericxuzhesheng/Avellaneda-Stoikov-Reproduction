"""Frozen-calibration, paired-randomness execution/cost stress test on saved ETF bars."""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
from numba import njit

ROOT = Path(__file__).resolve().parents[1]


def prepare_sample(bars, calibration_days=20):
    bars = bars.copy().sort_values("trade_time").reset_index(drop=True)
    bars["trade_time"] = pd.to_datetime(bars.trade_time)
    if bars.trade_time.duplicated().any():
        raise ValueError("Duplicate minute timestamps")
    prices = bars[["close", "high", "low"]].to_numpy(float)
    if not np.isfinite(prices).all() or (prices <= 0).any() or (bars.high < bars.low).any():
        raise ValueError("Invalid OHLC prices")
    days = bars.trade_time.dt.normalize().unique()
    if calibration_days < 2 or len(days) <= calibration_days:
        raise ValueError("Need at least two calibration days and a later evaluation day")
    boundary = pd.Timestamp(days[calibration_days])
    training = bars.loc[bars.trade_time < boundary]
    differences = training.groupby(training.trade_time.dt.normalize()).close.diff().dropna()
    sigma = float(differences.std(ddof=1))
    if not np.isfinite(sigma) or sigma <= 0:
        raise ValueError("Calibration volatility must be positive")
    return bars.loc[bars.trade_time >= boundary].reset_index(drop=True), sigma, {
        "calibration_start": str(training.trade_time.min()), "calibration_end": str(training.trade_time.max()),
        "evaluation_start": str(boundary), "sigma_price_per_minute": sigma, "calibration_days": calibration_days}


@njit(cache=True)
def simulate(close, high, low, continuous, remaining, draws, sigma, inventory_skew,
             fee_bps, fill_probability, penetration_ticks, tick=.001, limit=20):
    """One-share proxy; post at t, test only the next observed one-minute bar.

    If both quotes are touched, skip the ambiguous bar instead of inventing an
    intrabar order. Mark inventory across session gaps; do not fill stale quotes.
    """
    q, cash, fees, notional, fills, ambiguous, qsum, qsq, qabs, maxq = 0, 0., 0., 0., 0, 0, 0., 0., 0., 0
    gamma, k, spread_scale = 10., 1.5, .01
    half = max(tick, spread_scale / gamma * np.log1p(gamma / k))
    for i in range(len(close) - 1):
        mid = close[i]
        center = mid - q * gamma * sigma**2 * remaining[i] if inventory_skew else mid
        bid, ask = center - half, center + half
        if continuous[i]:
            sell_touch = high[i + 1] >= ask + penetration_ticks * tick
            buy_touch = low[i + 1] <= bid - penetration_ticks * tick
            if sell_touch and buy_touch:
                ambiguous += 1
            else:
                ap = fill_probability * np.exp(-k * max(ask - mid, tick) / tick)
                bp = fill_probability * np.exp(-k * max(mid - bid, tick) / tick)
                if sell_touch and q > -limit and draws[i, 0] < ap:
                    q -= 1
                    cash += ask
                    notional += ask
                    fees += ask * fee_bps / 1e4
                    fills += 1
                if buy_touch and q < limit and draws[i, 1] < bp:
                    q += 1
                    cash -= bid
                    notional += bid
                    fees += bid * fee_bps / 1e4
                    fills += 1
        qsum += q
        qsq += q * q
        qabs += abs(q)
        maxq = max(maxq, abs(q))
    terminal_inventory = q
    # Explicit final liquidation at one adverse tick, with the same fee rate.
    liquidation = close[-1] - np.sign(q) * tick
    cash += q * liquidation
    notional += abs(q) * liquidation
    fees += abs(q) * liquidation * fee_bps / 1e4
    observations = len(close) - 1
    mean = qsum / observations
    std = np.sqrt(max(0., (qsq - observations * mean**2) / max(1, observations - 1)))
    return cash - fees, cash, fees, notional, fills, ambiguous, std, qabs / observations, maxq, terminal_inventory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "data/raw/510300_SH_1min_20230101_20260630.csv")
    parser.add_argument("--calibration-days", type=int, default=20)
    args = parser.parse_args()
    bars = pd.read_csv(args.input, parse_dates=["trade_time"])
    evaluation, sigma, provenance = prepare_sample(bars, args.calibration_days)
    close, high, low = [evaluation[c].to_numpy(float) for c in ("close", "high", "low")]
    continuous = (evaluation.trade_time.diff().shift(-1) == pd.Timedelta(minutes=1)).to_numpy()
    remaining = ((15 * 60 - evaluation.trade_time.dt.hour * 60 - evaluation.trade_time.dt.minute) / 240).clip(0, 1).to_numpy(float)
    rows = []
    for seed in (42, 43, 44):
        draws = np.random.default_rng(seed).random((len(close), 2))
        for probability in (.25, .75):
            for penetration in (0, 1):
                for fee in (0., 3., 10.):
                    for strategy in ("inventory", "symmetric"):
                        values = simulate(close, high, low, continuous, remaining, draws, sigma,
                                          strategy == "inventory", fee, probability, penetration)
                        row = dict(zip(("net_pnl", "gross_pnl_after_liquidation_slippage", "fees", "traded_notional", "fills", "ambiguous_bars_skipped", "inventory_std", "inventory_abs_mean", "max_abs_inventory", "terminal_inventory_before_liquidation"), values))
                        row.update(seed=seed, strategy=strategy, fee_bps=fee, fill_probability=probability, penetration_ticks=penetration)
                        rows.append(row)
    results = pd.DataFrame(rows)
    out = ROOT / "results" / "execution_validation"
    out.mkdir(parents=True, exist_ok=True)
    results.to_csv(out / "scenarios.csv", index=False)
    grouped = results.groupby(["strategy", "fee_bps", "fill_probability", "penetration_ticks"], as_index=False).agg(
        mean_net_pnl=("net_pnl", "mean"), min_net_pnl=("net_pnl", "min"), max_net_pnl=("net_pnl", "max"),
        mean_inventory_std=("inventory_std", "mean"), mean_fills=("fills", "mean"))
    grouped.to_csv(out / "summary.csv", index=False)
    provenance.update(input=args.input.name, evaluation_end=str(evaluation.trade_time.max()), evaluation_rows=len(evaluation),
        seeds=[42,43,44], tick_assumption=.001, unit="one share per fill, CNY P&L", level2_available=False,
        gamma=10., k=1.5, spread_scale=.01, inventory_limit=20, ambiguous_bars="skip both orders", terminal_liquidation="one adverse tick plus fee",
        data_refresh=False, historical_results="Legacy whole-sample calibration results retained; not directly comparable to this later evaluation sample.")
    (out / "provenance.json").write_text(json.dumps(provenance, indent=2), encoding="utf-8")
    report = "# Minute execution validation / 分钟代理成交与费用验证\n\n"
    report += f"训练区间 {provenance['calibration_start']} 至 {provenance['calibration_end']}；验证区间 {provenance['evaluation_start']} 至 {provenance['evaluation_end']}。仅使用缓存行情，未补充新行情。\n\n"
    report += "波动率只由初始训练期的日内价差计算并冻结。两策略共用逐分钟随机数；比较 0/3/10 bp 每边费用、两种成交概率与触及/穿透一跳条件。双边同时触及时放弃该分钟，跨午休、隔夜或缺失分钟不成交，期末按不利一跳及费用清仓。\n\n"
    report += grouped.to_markdown(index=False, floatfmt=".5f")
    report += "\n\n以上是每次一份的人民币绝对盈亏，不是收益率。三个种子范围不是统计置信区间；价差、概率、tick 和库存上限均为模型情景，未校准真实队列、延迟、盘口深度、最小交易单位、券源或可卖库存。历史全样本校准的 C2 表保留为旧版本，不与这里的冻结校准结果直接比较。hftbacktest 合成簿及历史加密货币演示仍只证明框架行为。\n\n复跑：`python track_c_tushare_etf/execution_validation.py`。\n"
    (out / "report.md").write_text(report, encoding="utf-8")
    print(grouped.to_string(index=False))


if __name__ == "__main__":
    main()
