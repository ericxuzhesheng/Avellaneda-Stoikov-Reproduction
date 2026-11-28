"""Layer 4: Parse Hummingbot GLFT telemetry JSONL for 1s/5s/30s markout & PnL
attribution, and reconcile paper/live fill rate against `hftbacktest` L2 replay.

Usage:
    python track_b_hummingbot/reconcile_live_vs_replay.py \
        --telemetry data/glft_telemetry.jsonl \
        --replay-summary results/track_a_glft_summary.json \
        --replay-variant glft_micro_guarded
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.pnl_attribution import FILL_DTYPE, compare_fill_rates, decompose_fills_pnl

RESULTS = os.path.join(ROOT, "results")


def load_glft_telemetry(path: str):
    """Load `glft_telemetry.jsonl` written by `glft_market_making.py`."""
    mid_ts, mid_px = [], []
    fill_rows = []
    n_submitted = 0
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            kind = rec.get("type")
            ts_ns = int(rec["ts_ns"])
            if kind == "mid":
                mid_ts.append(ts_ns)
                mid_px.append(float(rec["mid"]))
            elif kind == "submit":
                n_submitted += 1
            elif kind == "fill":
                side = 1 if str(rec["side"]).upper() == "BUY" else -1
                fill_rows.append(
                    (
                        ts_ns,
                        side,
                        float(rec["price"]),
                        float(rec["amount"]),
                        float(rec.get("fee", 0.0)),
                        float(rec.get("mid_at_fill", rec["price"])),
                        0.0,
                    )
                )

    mid_ts_arr = np.asarray(mid_ts, dtype=np.int64)
    mid_px_arr = np.asarray(mid_px, dtype=np.float64)
    if len(mid_ts_arr) > 1:
        order = np.argsort(mid_ts_arr, kind="stable")
        mid_ts_arr = mid_ts_arr[order]
        mid_px_arr = mid_px_arr[order]

    fills = np.array(fill_rows, dtype=FILL_DTYPE) if fill_rows else np.zeros(0, dtype=FILL_DTYPE)
    if len(fills) > 1:
        fills = fills[np.argsort(fills["ts_ns"], kind="stable")]

    duration_s = (
        float(mid_ts_arr[-1] - mid_ts_arr[0]) / 1e9
        if len(mid_ts_arr) > 1
        else (float(fills["ts_ns"][-1] - fills["ts_ns"][0]) / 1e9 if len(fills) > 1 else 0.0)
    )
    return fills, mid_ts_arr, mid_px_arr, n_submitted, duration_s


def reconcile(
    telemetry_path: str,
    replay_summary_path: str | None = None,
    replay_variant: str = "glft_micro_guarded",
) -> dict:
    fills, mid_ts, mid_px, n_submitted, duration_s = load_glft_telemetry(telemetry_path)
    attribution = decompose_fills_pnl(fills, mid_ts, mid_px, horizons_s=(1.0, 5.0, 30.0))

    rel_path = telemetry_path
    try:
        rel_path = os.path.relpath(telemetry_path, ROOT).replace("\\", "/")
    except ValueError:
        pass

    report = {
        "live_telemetry": {
            "path": rel_path,
            "duration_seconds": duration_s,
            "n_fills": int(len(fills)),
            "n_submitted": int(n_submitted),
            "attribution": attribution,
        },
        "reconciliation": None,
    }

    if replay_summary_path and os.path.exists(replay_summary_path):
        with open(replay_summary_path, "r", encoding="utf-8") as f:
            bt = json.load(f)
        bt_m = bt.get("ablation", {}).get(replay_variant)
        bt_dur = float(bt.get("calibration", {}).get("duration_seconds", 0.0))
        if bt_m:
            report["reconciliation"] = {
                "replay_variant": replay_variant,
                "comparison": compare_fill_rates(
                    backtest_fills=int(bt_m["n_fills_logged"]),
                    backtest_submitted=int(bt_m["n_submitted"]),
                    backtest_duration_s=bt_dur,
                    live_fills=int(len(fills)),
                    live_submitted=int(n_submitted),
                    live_duration_s=duration_s,
                ),
            }
    return report


def main():
    ap = argparse.ArgumentParser(description="Attribute Hummingbot GLFT telemetry and reconcile fill rates vs replay")
    ap.add_argument("--telemetry", required=True, help="Path to glft_telemetry.jsonl")
    ap.add_argument("--replay-summary", default=os.path.join(RESULTS, "track_a_glft_summary.json"))
    ap.add_argument("--replay-variant", default="glft_micro_guarded")
    ap.add_argument("--out", default=os.path.join(RESULTS, "track_b_glft_reconciliation.json"))
    args = ap.parse_args()

    out = reconcile(args.telemetry, args.replay_summary, args.replay_variant)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
