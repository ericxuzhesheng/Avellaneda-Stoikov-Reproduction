"""Track C2 -- minute-level Tushare ETF proxy for Avellaneda-Stoikov.

The script uses Tushare 1-minute bars to calibrate the intraday price path and
then runs a bar-by-bar market-making proxy. It is still not Level2: bid/ask
queues, displayed depth, and latency are unavailable. The proxy improves over a
daily-only calibration by using the real intraday path and minute cadence.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _default_end_date() -> str:
    return dt.date.today().strftime("%Y%m%d")


def fetch_minute_bars(ts_code: str, start_date: str, end_date: str) -> pd.DataFrame:
    token = os.environ.get("TUSHARE_TOKEN")
    if not token:
        raise RuntimeError(
            "TUSHARE_TOKEN is not set. Set it in the local environment before running Track C."
        )
    import tushare as ts

    ts.set_token(token)
    api = ts.pro_api(token)

    start = pd.to_datetime(start_date, format="%Y%m%d")
    end = pd.to_datetime(end_date, format="%Y%m%d")
    frames = []
    for month_start in pd.date_range(start=start.replace(day=1), end=end, freq="MS"):
        chunk_start = max(month_start, start)
        chunk_end = min(month_start + pd.offsets.MonthEnd(0), end)
        df = ts.pro_bar(
            ts_code=ts_code,
            api=api,
            start_date=chunk_start.strftime("%Y%m%d"),
            end_date=chunk_end.strftime("%Y%m%d"),
            freq="1min",
            asset="FD",
            adj=None,
        )
        if df is not None and not df.empty:
            frames.append(df)
    if not frames:
        raise RuntimeError(f"No Tushare 1min rows returned for {ts_code} from {start_date} to {end_date}.")
    df = pd.concat(frames, ignore_index=True)
    df = df.sort_values("trade_time").reset_index(drop=True)
    df = df.drop_duplicates(subset=["ts_code", "trade_time"], keep="last").reset_index(drop=True)
    df["trade_time"] = pd.to_datetime(df["trade_time"])
    return df


def estimate_parameters(df: pd.DataFrame) -> dict[str, float | int | str]:
    close = df["close"].astype(float)
    ret = close.diff().dropna()
    median_price = float(close.median())
    tick_proxy = float(max(0.001, round(close.diff().abs().replace(0, np.nan).median(), 4)))
    sigma_minute_price = float(ret.std(ddof=1))
    return {
        "ts_code": str(df["ts_code"].iloc[-1]),
        "start_time": df["trade_time"].iloc[0].strftime("%Y-%m-%d %H:%M:%S"),
        "end_time": df["trade_time"].iloc[-1].strftime("%Y-%m-%d %H:%M:%S"),
        "observations": int(len(df)),
        "median_price": median_price,
        "sigma_minute_price": sigma_minute_price,
        "tick_proxy": tick_proxy,
        "mean_minute_amount": float(df["amount"].astype(float).mean()),
        "mean_minute_volume": float(df["vol"].astype(float).mean()),
    }


def run_minute_proxy(
    df: pd.DataFrame,
    gamma: float,
    k: float,
    base_fill_prob: float,
    spread_scale: float,
    inventory_limit: int,
    seed: int,
) -> tuple[pd.DataFrame, dict[str, float | int]]:
    rng = np.random.default_rng(seed)
    close = df["close"].astype(float).to_numpy()
    sigma = float(np.diff(close).std(ddof=1))
    tick = float(max(0.001, round(pd.Series(close).diff().abs().replace(0, np.nan).median(), 4)))

    rows = []
    summary = {}
    for strategy in ("inventory", "symmetric"):
        q = 0
        cash = 0.0
        q_path = []
        nav_path = []
        spread_path = []
        fill_count = 0
        for i, s in enumerate(close[:-1]):
            t_remaining = (len(close) - i) / max(len(close), 1)
            raw_half_spread = (1.0 / gamma) * np.log1p(gamma / k)
            half_spread = max(tick, spread_scale * raw_half_spread)
            if strategy == "inventory":
                center = s - q * gamma * sigma * sigma * t_remaining
            else:
                center = s
            bid = center - half_spread
            ask = center + half_spread

            next_low = float(df["low"].iloc[i + 1])
            next_high = float(df["high"].iloc[i + 1])
            ask_distance = max(ask - s, tick)
            bid_distance = max(s - bid, tick)
            ask_prob = min(1.0, base_fill_prob * np.exp(-k * ask_distance / tick))
            bid_prob = min(1.0, base_fill_prob * np.exp(-k * bid_distance / tick))

            if q > -inventory_limit and next_high >= ask and rng.random() < ask_prob:
                q -= 1
                cash += ask
                fill_count += 1
            if q < inventory_limit and next_low <= bid and rng.random() < bid_prob:
                q += 1
                cash -= bid
                fill_count += 1

            nav = cash + q * close[i + 1]
            q_path.append(q)
            nav_path.append(nav)
            spread_path.append(2.0 * half_spread)
            rows.append(
                {
                    "trade_time": df["trade_time"].iloc[i + 1],
                    "strategy": strategy,
                    "mid": close[i + 1],
                    "inventory": q,
                    "cash": cash,
                    "nav": nav,
                    "spread": 2.0 * half_spread,
                }
            )

        nav_arr = np.array(nav_path)
        q_arr = np.array(q_path)
        summary[strategy] = {
            "final_nav": float(nav_arr[-1]) if len(nav_arr) else 0.0,
            "nav_std": float(nav_arr.std(ddof=1)) if len(nav_arr) > 1 else 0.0,
            "inventory_mean": float(q_arr.mean()) if len(q_arr) else 0.0,
            "inventory_std": float(q_arr.std(ddof=1)) if len(q_arr) > 1 else 0.0,
            "inventory_abs_mean": float(np.abs(q_arr).mean()) if len(q_arr) else 0.0,
            "fill_count": int(fill_count),
            "avg_spread": float(np.mean(spread_path)) if spread_path else 0.0,
        }
    return pd.DataFrame(rows), summary


def plot_inventory(path_df: pd.DataFrame, output: Path) -> None:
    fig, ax = plt.subplots(figsize=(9, 4.8))
    for strategy, label, color in [
        ("inventory", "Inventory-skewed", "#2F73C9"),
        ("symmetric", "Symmetric", "#E84D3D"),
    ]:
        part = path_df[path_df["strategy"] == strategy]
        ax.plot(part["trade_time"], part["inventory"], label=label, color=color, linewidth=1.0)
    ax.set_title("Minute-level Tushare ETF inventory path")
    ax.set_xlabel("Time")
    ax.set_ylabel("Inventory")
    ax.legend(loc="best")
    fig.autofmt_xdate()
    fig.tight_layout()
    output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output, dpi=160)
    plt.close(fig)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ts-code", default="510300.SH")
    parser.add_argument("--start-date", default="20230101")
    parser.add_argument("--end-date", default=_default_end_date())
    parser.add_argument("--gamma", type=float, default=10.0)
    parser.add_argument("--k", type=float, default=1.5)
    parser.add_argument("--base-fill-prob", type=float, default=0.75)
    parser.add_argument("--spread-scale", type=float, default=0.01)
    parser.add_argument("--inventory-limit", type=int, default=20)
    parser.add_argument("--seed", type=int, default=20260706)
    return parser


def main() -> None:
    args = build_parser().parse_args()

    slug = args.ts_code.replace(".", "_")
    raw_dir = ROOT / "data" / "raw"
    processed_dir = ROOT / "data" / "processed"
    result_dir = ROOT / "results"
    figure_dir = ROOT / "figures"
    for directory in (raw_dir, processed_dir, result_dir, figure_dir):
        directory.mkdir(parents=True, exist_ok=True)

    bars = fetch_minute_bars(args.ts_code, args.start_date, args.end_date)
    bars.to_csv(raw_dir / f"{slug}_1min_{args.start_date}_{args.end_date}.csv", index=False)

    calibration = estimate_parameters(bars)
    path_df, strategy_summary = run_minute_proxy(
        bars,
        gamma=args.gamma,
        k=args.k,
        base_fill_prob=args.base_fill_prob,
        spread_scale=args.spread_scale,
        inventory_limit=args.inventory_limit,
        seed=args.seed,
    )
    path_df.to_csv(result_dir / "tushare_minute_inventory_path.csv", index=False)
    summary = {
        "calibration": calibration,
        "parameters": {
            "gamma": args.gamma,
            "k": args.k,
            "base_fill_prob": args.base_fill_prob,
            "spread_scale": args.spread_scale,
            "inventory_limit": args.inventory_limit,
            "seed": args.seed,
            "level2_available": False,
            "level2_note": "Tushare minute bars do not include queue depth or order book levels; this is a minute-bar proxy.",
        },
        "strategies": strategy_summary,
    }
    with open(result_dir / "tushare_minute_summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)
    pd.DataFrame(strategy_summary).T.to_csv(result_dir / "tushare_minute_summary.csv")
    plot_inventory(path_df, figure_dir / "fig9_tushare_minute_inventory_path.png")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
