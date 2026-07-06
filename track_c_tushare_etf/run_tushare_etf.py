"""Track C -- Tushare ETF-calibrated Avellaneda-Stoikov reproduction.

This script uses public ETF daily OHLCV data from Tushare only to calibrate the
mid-price level and one-session volatility. The market-making fill process still
follows Avellaneda-Stoikov's exponential intensity model, so the result is a
controlled China-ETF proxy rather than a tick-level order-book backtest.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config
from src import plotstyle
from src.simulate import simulate

plotstyle.apply()


def _safe_slug(ts_code: str) -> str:
    return ts_code.replace(".", "_").replace("-", "_")


def fetch_fund_daily(ts_code: str, start_date: str, end_date: str) -> pd.DataFrame:
    token = os.environ.get("TUSHARE_TOKEN")
    if not token:
        raise RuntimeError("TUSHARE_TOKEN is not set. Set it in the local environment before running Track C.")

    import tushare as ts

    pro = ts.pro_api(token)
    df = pro.fund_daily(
        ts_code=ts_code,
        start_date=start_date,
        end_date=end_date,
        fields="ts_code,trade_date,open,high,low,close,vol,amount",
    )
    if df.empty:
        raise RuntimeError(f"Tushare returned no fund_daily rows for {ts_code} from {start_date} to {end_date}.")

    df = df.sort_values("trade_date").reset_index(drop=True)
    df["trade_date"] = pd.to_datetime(df["trade_date"], format="%Y%m%d")
    return df


def calibrate_from_daily(df: pd.DataFrame) -> dict[str, float | int | str]:
    close = df["close"].astype(float)
    log_ret = np.log(close).diff().dropna()
    if len(log_ret) < 30:
        raise RuntimeError("Need at least 30 daily returns for a stable volatility proxy.")

    s0 = float(close.iloc[-1])
    sigma_daily_price = float(log_ret.std(ddof=1) * s0)
    realized_vol_annual = float(log_ret.std(ddof=1) * np.sqrt(252.0))
    return {
        "ts_code": str(df["ts_code"].iloc[-1]),
        "start_date": df["trade_date"].iloc[0].strftime("%Y-%m-%d"),
        "end_date": df["trade_date"].iloc[-1].strftime("%Y-%m-%d"),
        "observations": int(len(df)),
        "s0": s0,
        "sigma_daily_price": sigma_daily_price,
        "realized_vol_annual": realized_vol_annual,
        "mean_daily_amount": float(df["amount"].astype(float).mean()),
        "mean_daily_volume": float(df["vol"].astype(float).mean()),
    }


def run_proxy(calibration: dict[str, float | int | str], gamma: float, sims: int, seed: int) -> list[dict[str, float | str]]:
    params = replace(config.ASParams(gamma=gamma), s0=float(calibration["s0"]), sigma=float(calibration["sigma_daily_price"]))
    rows = []
    for strategy in ("inventory", "symmetric"):
        res = simulate(params, gamma, strategy, sims, seed)
        rows.append(
            {
                "strategy": strategy,
                "gamma": gamma,
                "profit_mean": res["profit_mean"],
                "profit_std": res["profit_std"],
                "final_q_mean": res["final_q_mean"],
                "final_q_std": res["final_q_std"],
            }
        )
    return rows


def plot_summary(rows: list[dict[str, float | str]], output: Path) -> None:
    df = pd.DataFrame(rows)
    fig, ax = plt.subplots(figsize=(7.5, 4.5))
    pivot = df.pivot(index="gamma", columns="strategy", values="final_q_std").sort_index()
    x = np.arange(len(pivot))
    width = 0.36
    ax.bar(x - width / 2, pivot["inventory"], color="#2F73C9", width=width, label="Inventory-skewed")
    ax.bar(x + width / 2, pivot["symmetric"], color="#E84D3D", width=width, label="Symmetric")
    ax.set_xticks(x)
    ax.set_xticklabels([f"{g:g}" for g in pivot.index])
    ax.set_xlabel("Risk aversion gamma")
    ax.set_ylabel("Terminal inventory standard deviation")
    ax.set_title("Tushare-calibrated CSI 300 ETF proxy")
    ax.legend(loc="best")
    for i, gamma in enumerate(pivot.index):
        for offset, strategy in [(-width / 2, "inventory"), (width / 2, "symmetric")]:
            value = pivot.loc[gamma, strategy]
            ax.text(i + offset, value, f"{value:.2f}", ha="center", va="bottom", fontsize=9)
    fig.tight_layout()
    output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output, dpi=160)
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ts-code", default="510300.SH")
    parser.add_argument("--start-date", default="20210101")
    parser.add_argument("--end-date", default="20260630")
    parser.add_argument("--gamma", type=float, default=None, help="Single gamma. Overrides --gamma-grid when set.")
    parser.add_argument("--gamma-grid", default="0.1,1,10", help="Comma-separated gamma values for the ETF proxy.")
    parser.add_argument("--sims", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=config.SEED + 510300)
    args = parser.parse_args()

    raw_dir = ROOT / "data" / "raw"
    processed_dir = ROOT / "data" / "processed"
    results_dir = ROOT / "results"
    fig_dir = ROOT / "figures"
    raw_dir.mkdir(parents=True, exist_ok=True)
    processed_dir.mkdir(parents=True, exist_ok=True)
    results_dir.mkdir(parents=True, exist_ok=True)

    slug = _safe_slug(args.ts_code)
    df = fetch_fund_daily(args.ts_code, args.start_date, args.end_date)
    df.to_csv(raw_dir / f"{slug}_fund_daily.csv", index=False)

    calibration = calibrate_from_daily(df)
    with open(processed_dir / f"{slug}_calibration.json", "w", encoding="utf-8") as f:
        json.dump(calibration, f, indent=2)

    if args.gamma is not None:
        gamma_values = [args.gamma]
    else:
        gamma_values = [float(x.strip()) for x in args.gamma_grid.split(",") if x.strip()]

    rows = []
    for gamma in gamma_values:
        rows.extend(run_proxy(calibration, gamma, args.sims, args.seed + int(gamma * 1000)))
    summary = {
        "calibration": calibration,
        "simulation": {
            "gamma_values": gamma_values,
            "sims": args.sims,
            "seed": args.seed,
            "rows": rows,
        },
    }
    pd.DataFrame(rows).to_csv(results_dir / "tushare_etf_summary.csv", index=False)
    with open(results_dir / "tushare_etf_summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)

    plot_summary(rows, fig_dir / "fig8_tushare_inventory_comparison.png")

    print("Track C Tushare ETF calibration complete")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
