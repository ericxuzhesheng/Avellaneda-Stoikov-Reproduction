"""Layer 4: Run a Hummingbot-cadence (1s refresh, 100ms network latency, passive
limit-maker) GLFT paper-trade check on real Tardis L2 data and reconcile its
fill rate, OTR, and 1s/5s/30s markout attribution against the 100ms `hftbacktest`
replay (`results/track_a_glft_btcusdt_l2_summary.json`).

This exercises the exact same telemetry schema (`glft_telemetry.jsonl`) and
reconciliation pipeline (`reconcile_live_vs_replay.py`) as the Docker
`glft_market_making.py` bot, isolating the cadence & latency gap between
second-level bot execution and 100ms HFT replay without requiring Docker Desktop.

Usage:
    python track_b_hummingbot/run_glft_reconciliation.py \
        --feed track_a_hftbacktest/BTCUSDT-tardis-2020-02-01_h0-2.npz \
        --replay-summary results/track_a_glft_btcusdt_l2_summary.json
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

from src.glft_model import calibrate_from_events
from src.pnl_attribution import compare_fill_rates
from track_a_hftbacktest.run_glft_hft import _load_feed_and_meta, run_glft_variant

RESULTS = os.path.join(ROOT, "results")


def main():
    ap = argparse.ArgumentParser(
        description="Compare Hummingbot 1s-cadence GLFT paper execution vs 100ms HFT L2 replay"
    )
    ap.add_argument(
        "--feed",
        default=os.path.join(ROOT, "track_a_hftbacktest", "BTCUSDT-tardis-2020-02-01_h0-2.npz"),
    )
    ap.add_argument(
        "--replay-summary",
        default=os.path.join(RESULTS, "track_a_glft_btcusdt_l2_summary.json"),
    )
    ap.add_argument("--replay-variant", default="glft_micro_guarded")
    ap.add_argument("--order-qty", type=float, default=0.01)
    ap.add_argument("--hb-refresh-ms", type=float, default=1000.0, help="Hummingbot order_refresh_time in ms")
    ap.add_argument("--hb-latency-ms", type=float, default=100.0, help="REST/WS round-trip latency in ms")
    ap.add_argument("--maker-fee-bps", type=float, default=-0.5)
    ap.add_argument("--out", default=os.path.join(RESULTS, "track_b_glft_reconciliation.json"))
    args = ap.parse_args()

    if not os.path.exists(args.feed):
        raise SystemExit(f"Feed not found: {args.feed}")

    events, meta, tick_size, lot_size = _load_feed_and_meta(args.feed, None, None)
    cal = calibrate_from_events(events, tick_size=tick_size, bucket_s=1.0)

    # Emulate Hummingbot's 1-second polling cadence + 100ms API latency + 2s min order lifetime
    # on the identical real L2 order book and fee model.
    hb_res = run_glft_variant(
        events,
        tick_size,
        lot_size,
        mode=3,
        variant_name="hummingbot_1s_cadence_glft",
        init_sigma_ticks=cal.sigma_ticks_per_sqrt_s if np.isfinite(cal.sigma_ticks_per_sqrt_s) else 1.0,
        init_A=cal.A_per_s if np.isfinite(cal.A_per_s) else 1.0,
        init_k_ticks=cal.k_per_tick if np.isfinite(cal.k_per_tick) else 0.5,
        gamma=0.05,
        xi=0.05,
        order_qty=args.order_qty,
        max_pos_lots=20.0,
        requote_ms=args.hb_refresh_ms,
        latency_ms=args.hb_latency_ms,
        maker_fee=args.maker_fee_bps * 1e-4,
        queue_model="prob_queue",
        min_order_lifetime_ms=2000.0,
    )
    hb_m = hb_res["metrics"]

    comparison = None
    bt_m = None
    if os.path.exists(args.replay_summary):
        with open(args.replay_summary, "r", encoding="utf-8") as f:
            bt = json.load(f)
        bt_m = bt.get("ablation", {}).get(args.replay_variant)
        bt_dur = float(bt.get("calibration", {}).get("duration_seconds", cal.duration_seconds))
        if bt_m:
            comparison = compare_fill_rates(
                backtest_fills=int(bt_m["n_fills_logged"]),
                backtest_submitted=int(bt_m["n_submitted"]),
                backtest_duration_s=bt_dur,
                live_fills=int(hb_m["n_fills_logged"]),
                live_submitted=int(hb_m["n_submitted"]),
                live_duration_s=cal.duration_seconds,
            )

    payload = {
        "feed": {
            "path": os.path.relpath(args.feed, ROOT).replace("\\", "/"),
            "duration_seconds": cal.duration_seconds,
            "meta": meta,
        },
        "hummingbot_cadence_config": {
            "order_refresh_ms": args.hb_refresh_ms,
            "latency_ms": args.hb_latency_ms,
            "min_order_lifetime_ms": 2000.0,
            "maker_fee_bps": args.maker_fee_bps,
        },
        "hummingbot_cadence_metrics": hb_m,
        "hft_replay_reference": {
            "variant": args.replay_variant,
            "final_pnl": bt_m["final_pnl"] if bt_m else None,
            "position_std_lots": bt_m["position_std_lots"] if bt_m else None,
            "n_fills_logged": bt_m["n_fills_logged"] if bt_m else None,
            "n_submitted": bt_m["n_submitted"] if bt_m else None,
            "fill_rate": bt_m["fill_rate"] if bt_m else None,
            "order_to_trade_ratio": bt_m["order_to_trade_ratio"] if bt_m else None,
            "attribution": bt_m["attribution"] if bt_m else None,
        },
        "fill_rate_reconciliation": comparison,
    }

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)

    print(
        f"Hummingbot 1s cadence (100ms lat): pnl={hb_m['final_pnl']:+.4f}  "
        f"pos_std={hb_m['position_std_lots']:.2f}  fills={hb_m['n_fills_logged']}  "
        f"fill_rate={hb_m['fill_rate']*100:.2f}%  OTR={hb_m['order_to_trade_ratio']:.1f}  "
        f"mo30s={hb_m['attribution']['markouts']['30s']['markout_pnl']:+.4f}"
    )
    if comparison:
        print(
            f"Reconciliation vs 100ms HFT replay: "
            f"bt_fill_rate={comparison['backtest_fill_rate']*100:.2f}% vs "
            f"hb_fill_rate={comparison['live_fill_rate']*100:.2f}% "
            f"(ratio={comparison['fill_rate_ratio_live_over_bt']:.2f}x, "
            f"fills/min: {comparison['backtest_fills_per_min']:.2f} vs {comparison['live_fills_per_min']:.2f})"
        )
    print(f"Wrote {args.out}")


if __name__ == "__main__":
    main()
