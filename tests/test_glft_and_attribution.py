"""Unit and integration tests for Layers 2–4: GLFT model, empirical (A, k, sigma)
calibration, microstructure signals, exact PnL/markout attribution, Tardis L2
and recorded WebSocket converters, and Hummingbot telemetry reconciliation."""

from __future__ import annotations

import json
import math
import tempfile
from pathlib import Path

import numpy as np
import pytest

from hftbacktest import (
    BUY_EVENT,
    DEPTH_CLEAR_EVENT,
    DEPTH_EVENT,
    DEPTH_SNAPSHOT_EVENT,
    SELL_EVENT,
    TRADE_EVENT,
)

from src.glft_model import (
    calibrate_from_events,
    compute_glft_coeffs,
    fit_arrival_intensity,
    glft_quote_offsets,
    microprice_skew_ticks,
    order_flow_imbalance_step,
    realized_volatility_ticks,
)
from src.pnl_attribution import FILL_DTYPE, compare_fill_rates, decompose_fills_pnl
from track_a_hftbacktest.download_tardis_l2 import (
    convert_recorded_jsonl,
    finalize_hftbacktest_events,
    parse_tardis_depth_lines,
    parse_tardis_trades_lines,
)
from track_a_hftbacktest.run_glft_hft import _load_feed_and_meta, run_glft_variant
from track_b_hummingbot.reconcile_live_vs_replay import reconcile
from track_b_hummingbot.run_live_glft_paper import LiveGLFTPaperEngine


def test_glft_coeffs_monotonicity_and_small_x_limit():
    c1_low, c2_low = compute_glft_coeffs(0.05, 0.05, 1.0, 2.0, 0.5)
    c1_hi, c2_hi = compute_glft_coeffs(0.20, 0.20, 1.0, 2.0, 0.5)
    assert c1_low > 0 and c2_low > 0
    assert c2_hi > c2_low  # higher risk aversion -> stronger inventory skew

    hs_lo, sk_lo = glft_quote_offsets(0.5, 2.0, 0.5, 0.05)
    hs_hi, sk_hi = glft_quote_offsets(2.0, 2.0, 0.5, 0.05)
    assert hs_hi > hs_lo
    assert sk_hi > sk_lo

    # Small xi*delta/k limit should stay finite and smooth
    c1_tiny, c2_tiny = compute_glft_coeffs(1e-10, 1e-10, 1.0, 2.0, 0.5)
    assert math.isfinite(c1_tiny) and c1_tiny == pytest.approx(1.0 / 0.5, rel=1e-4)
    assert math.isfinite(c2_tiny) and c2_tiny > 0.0


def test_fit_arrival_intensity_recovers_exponential_decay():
    rng = np.random.default_rng(42)
    true_k = 0.35
    # Generate exponential depths so P(D >= delta) = exp(-true_k * delta)
    # With 5000 draws over 1000s, expected count >= d is 5000 * exp(-true_k * d) -> A ~ 5.0/s
    depths = rng.exponential(scale=1.0 / true_k, size=5000)
    A_hat, k_hat, r2 = fit_arrival_intensity(
        depths, window_seconds=1000.0, bin_step_ticks=0.5, max_bins=40, min_count=10.0
    )
    assert r2 > 0.98
    assert k_hat == pytest.approx(true_k, rel=0.12)
    assert A_hat == pytest.approx(5.0, rel=0.15)


def test_microstructure_signals_and_realized_vol():
    # Higher bid size pulls microprice above mid -> positive skew
    assert microprice_skew_ticks(100.0, 102.0, 90.0, 10.0) == pytest.approx(0.8)
    assert microprice_skew_ticks(100.0, 102.0, 10.0, 90.0) == pytest.approx(-0.8)
    assert microprice_skew_ticks(100.0, 102.0, 50.0, 50.0) == pytest.approx(0.0)

    # Bid price stepping up adds full new bid qty to OFI
    assert order_flow_imbalance_step(100, 10.0, 101, 10.0, 101, 12.0, 102, 10.0) == pytest.approx(22.0)

    # Random walk with +/- 1 tick steps at 1s interval has sigma = 1.0 tick/sqrt(s)
    mids = np.cumsum(np.tile([1.0, -1.0], 500)) + 10_000.0
    assert realized_volatility_ticks(mids, 1.0) == pytest.approx(1.0, rel=1e-6)


def test_pnl_decomposition_exact_identity_and_markout_signs():
    mid_ts = np.arange(0, 60, dtype=np.int64) * 1_000_000_000
    # Mid rises linearly by $0.10/sec: 100.0 -> 105.9
    mid_px = 100.0 + 0.10 * np.arange(60, dtype=np.float64)

    fills = np.array(
        [
            # Passive BUY below mid at t=5s (mid=100.5, exec=100.4) -> +0.1 spread, favorable markout
            (5_000_000_000, 1, 100.4, 2.0, -0.01, 100.5, 0.2),
            # Passive SELL above mid at t=10s (mid=101.0, exec=101.1) -> +0.1 spread, adverse markout
            (10_000_000_000, -1, 101.1, 1.0, 0.02, 101.0, 0.2),
        ],
        dtype=FILL_DTYPE,
    )
    attr = decompose_fills_pnl(fills, mid_ts, mid_px, horizons_s=(1.0, 5.0, 30.0))
    assert attr["accounting_error"] < 1e-10
    assert attr["spread_capture"] == pytest.approx(2.0 * 0.1 + 1.0 * 0.1)
    assert attr["total_fee"] == pytest.approx(0.01)
    # Net position is +1, so rising mid yields positive markout overall
    assert attr["markouts"]["5s"]["markout_pnl"] == pytest.approx(2.0 * 0.5 - 1.0 * 0.5)
    assert attr["markouts"]["30s"]["markout_pnl"] == pytest.approx(2.0 * 3.0 - 1.0 * 3.0)

    cmp_res = compare_fill_rates(100, 1000, 3600.0, 80, 1000, 3600.0)
    assert cmp_res["fill_rate_ratio_live_over_bt"] == pytest.approx(0.8)
    assert cmp_res["backtest_order_to_trade_ratio"] == pytest.approx(10.0)


def test_tardis_parsers_and_recorded_jsonl_converter():
    trade_lines = [
        "exchange,symbol,timestamp,local_timestamp,id,side,price,amount",
        "binance-futures,ETHUSDT,1714521600100000,1714521600101000,1,buy,3000.05,0.5",
        "binance-futures,ETHUSDT,1714521600200000,1714521600201000,2,sell,3000.00,0.2",
    ]
    depth_lines = [
        "exchange,symbol,timestamp,local_timestamp,is_snapshot,side,price,amount",
        "binance-futures,ETHUSDT,1714521600000000,1714521600001000,true,bid,3000.00,10.0",
        "binance-futures,ETHUSDT,1714521600000000,1714521600001000,true,bid,2999.99,20.0",
        "binance-futures,ETHUSDT,1714521600000000,1714521600001000,true,ask,3000.05,12.0",
        "binance-futures,ETHUSDT,1714521600100000,1714521600101000,false,ask,3000.05,11.5",
    ]
    tr = parse_tardis_trades_lines(trade_lines)
    dp = parse_tardis_depth_lines(depth_lines)
    assert len(tr) == 2
    # 2 clears (bid/ask) + 3 snapshot rows + 1 incremental update = 6
    assert len(dp) == 6
    assert int(dp[0]["ev"]) & DEPTH_CLEAR_EVENT == DEPTH_CLEAR_EVENT
    assert int(dp[1]["ev"]) & DEPTH_SNAPSHOT_EVENT == DEPTH_SNAPSHOT_EVENT
    assert int(dp[-1]["ev"]) & DEPTH_EVENT == DEPTH_EVENT

    merged = finalize_hftbacktest_events(tr, dp)
    assert len(merged) == 8
    # At identical timestamp 1714521600100000000, trade must precede depth update
    same_ts = merged[merged["exch_ts"] == 1714521600100000000]
    assert len(same_ts) == 2
    assert (int(same_ts[0]["ev"]) & TRADE_EVENT) == TRADE_EVENT
    assert (int(same_ts[1]["ev"]) & DEPTH_EVENT) == DEPTH_EVENT

    # Test recorded WebSocket JSONL conversion
    with tempfile.TemporaryDirectory() as tmp:
        jpath = Path(tmp) / "ws.jsonl"
        rows = [
            {
                "type": "snapshot",
                "exch_ts_ns": 1_000_000_000,
                "local_ts_ns": 1_001_000_000,
                "bids": [["3000.00", "5.0"]],
                "asks": [["3000.01", "6.0"]],
            },
            {
                "type": "trade",
                "exch_ts_ns": 1_100_000_000,
                "local_ts_ns": 1_101_000_000,
                "side": "buy",
                "price": 3000.01,
                "qty": 1.0,
            },
            {
                "type": "depth",
                "exch_ts_ns": 1_100_000_000,
                "local_ts_ns": 1_101_000_000,
                "bids": [],
                "asks": [["3000.01", "5.0"]],
            },
        ]
        jpath.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        ev_arr, stats = convert_recorded_jsonl(str(jpath))
        assert stats["n_trades"] == 1
        assert stats["n_depth_events"] == 3
        assert len(ev_arr) == 6  # 1 trade + 2 clears + 2 snapshots + 1 depth


def test_glft_hft_engine_and_reconcile_offline():
    feed_path = Path(__file__).resolve().parents[1] / "track_a_hftbacktest" / "feed_synth.npz"
    if not feed_path.exists():
        pytest.skip("feed_synth.npz not present")

    events, _, tick_size, lot_size = _load_feed_and_meta(str(feed_path), None, None)
    cal = calibrate_from_events(events, tick_size=tick_size, bucket_s=1.0)
    assert cal.duration_seconds > 50.0
    assert cal.n_trades > 1000
    assert math.isfinite(cal.sigma_ticks_per_sqrt_s) and cal.sigma_ticks_per_sqrt_s > 0

    res_cal = run_glft_variant(
        events,
        tick_size,
        lot_size,
        mode=2,
        variant_name="glft_calibrated",
        init_sigma_ticks=cal.sigma_ticks_per_sqrt_s,
        init_A=cal.A_per_s if math.isfinite(cal.A_per_s) else 10.0,
        init_k_ticks=cal.k_per_tick if math.isfinite(cal.k_per_tick) else 1.0,
        order_qty=1.0,
        requote_ms=100.0,
    )
    res_guard = run_glft_variant(
        events,
        tick_size,
        lot_size,
        mode=3,
        variant_name="glft_micro_guarded",
        init_sigma_ticks=cal.sigma_ticks_per_sqrt_s,
        init_A=cal.A_per_s if math.isfinite(cal.A_per_s) else 10.0,
        init_k_ticks=cal.k_per_tick if math.isfinite(cal.k_per_tick) else 1.0,
        order_qty=1.0,
        requote_ms=100.0,
    )

    m_cal = res_cal["metrics"]
    m_grd = res_guard["metrics"]
    assert m_cal["n_fills_logged"] == m_cal["n_trades_engine"]
    assert m_grd["n_fills_logged"] == m_grd["n_trades_engine"]
    assert m_grd["attribution"]["accounting_error"] < 1e-8
    assert m_grd["n_submitted"] <= m_cal["n_submitted"]  # hysteresis reduces quote churn

    # Test Layer 4 reconciliation tool on synthetic telemetry
    with tempfile.TemporaryDirectory() as tmp:
        tpath = Path(tmp) / "glft_telemetry.jsonl"
        rpath = Path(tmp) / "bt.json"
        rpath.write_text(
            json.dumps(
                {
                    "calibration": {"duration_seconds": 60.0},
                    "ablation": {"glft_micro_guarded": m_grd},
                }
            ),
            encoding="utf-8",
        )
        trows = [
            {"type": "mid", "ts_ns": 1_000_000_000, "mid": 100.0},
            {"type": "submit", "ts_ns": 1_000_000_000, "side": "BUY", "price": 99.98, "amount": 1.0},
            {"type": "fill", "ts_ns": 2_000_000_000, "side": "BUY", "price": 99.98, "amount": 1.0, "fee": -0.005, "mid_at_fill": 100.0},
            {"type": "mid", "ts_ns": 7_000_000_000, "mid": 100.05},
            {"type": "mid", "ts_ns": 32_000_000_000, "mid": 100.10},
        ]
        tpath.write_text("\n".join(json.dumps(r) for r in trows), encoding="utf-8")
        rec = reconcile(str(tpath), str(rpath), "glft_micro_guarded")
        assert rec["live_telemetry"]["attribution"]["accounting_error"] < 1e-10
        assert rec["reconciliation"]["comparison"]["live_fill_rate"] == pytest.approx(1.0)


def test_live_glft_paper_engine_queue_matching_and_telemetry():
    with tempfile.TemporaryDirectory() as tmp:
        tpath = Path(tmp) / "live_telemetry.jsonl"
        eng = LiveGLFTPaperEngine(
            symbol="ETHUSDT",
            tick_size=0.01,
            order_qty=0.1,
            refresh_s=1.0,
            latency_ms=100.0,
            maker_fee_bps=-0.5,
            min_half_spread_ticks=1.0,
            max_half_spread_ticks=2.0,
            telemetry_path=str(tpath),
        )
        eng.book.apply_snapshot(
            bids=[["3000.00", "2.0"], ["2999.99", "3.0"]],
            asks=[["3000.01", "2.0"], ["3000.02", "3.0"]],
        )
        t0 = 10_000_000_000
        eng.on_book_tick(t0, allow_quoting=True)
        assert eng.bid_order is not None and eng.ask_order is not None
        bid_px = eng.bid_order.price
        # Before latency elapses (t0 + 50ms), trade through bid must NOT fill
        eng.on_trade(t0 + 50_000_000, "sell", bid_px - 0.05, 5.0)
        assert eng.n_fills == 0
        # After latency elapses (t0 + 200ms), trade strictly through bid MUST fill
        eng.on_trade(t0 + 200_000_000, "sell", bid_px - 0.05, 1.0)
        assert eng.n_fills == 1
        assert eng.inventory_lots == pytest.approx(1.0)
        eng.on_book_tick(t0 + 32_000_000_000, allow_quoting=False)
        eng.close()

        rec = reconcile(str(tpath), None)
        assert rec["live_telemetry"]["n_fills"] == 1
        assert rec["live_telemetry"]["attribution"]["accounting_error"] < 1e-10
