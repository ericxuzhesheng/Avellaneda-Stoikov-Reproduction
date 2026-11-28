"""Offline unit tests for Track 0 simulation, metrics, figure fallback, and Track C2 CLI."""

from __future__ import annotations

import csv
import datetime as dt
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
import pytest

import config
import make_figures
from src import metrics
from src.simulate import simulate, simulate_stale, simulate_trace
from track_c_tushare_etf import run_tushare_minute


def test_simulate_deterministic_and_inventory_controls_risk():
    params = config.ASParams(gamma=0.1)
    inv_a = simulate(params, 0.1, "inventory", n_sims=60, seed=config.SEED)
    inv_b = simulate(params, 0.1, "inventory", n_sims=60, seed=config.SEED)
    sym = simulate(params, 0.1, "symmetric", n_sims=60, seed=config.SEED)

    np.testing.assert_array_equal(inv_a["profit"], inv_b["profit"])
    np.testing.assert_array_equal(inv_a["final_q"], inv_b["final_q"])
    assert inv_a["final_q_std"] < sym["final_q_std"]
    assert inv_a["profit_std"] < sym["profit_std"]


def test_simulate_trace_and_stale_shapes():
    params = config.ASParams(gamma=0.1)
    tr = simulate_trace(params, 0.1, seed=config.SEED)
    expected_len = params.n_steps + 1
    for key in ("t", "mid", "reservation", "bid", "ask", "inv"):
        assert len(tr[key]) == expected_len
    assert tr["t"][0] == pytest.approx(0.0)
    assert tr["t"][-1] == pytest.approx(params.T)
    assert tr["mid"][0] == pytest.approx(params.s0)

    stale = simulate_stale(params, 0.1, "inventory", n_sims=30, requote_every=5, seed=config.SEED)
    assert len(stale["profit"]) == 30
    assert np.isfinite(stale["profit_mean"])
    assert np.isfinite(stale["final_q_std"])


def test_metrics_result_row_csv_and_latex():
    res_inv = {"profit_mean": 64.28, "profit_std": 5.97, "final_q_mean": -0.1, "final_q_std": 2.93}
    res_sym = {"profit_mean": 68.91, "profit_std": 13.55, "final_q_mean": -0.226, "final_q_std": 8.61}
    rows = [
        metrics.result_row("inventory", res_inv),
        metrics.result_row("symmetric", res_sym),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        csv_path = Path(tmp) / "table.csv"
        metrics.write_csv(str(csv_path), rows)
        with open(csv_path, encoding="utf-8") as f:
            parsed = list(csv.reader(f))
    assert parsed[0] == metrics.TABLE_COLUMNS
    assert parsed[1][0] == "inventory"
    assert parsed[1][1] == "64.2800"

    tex = metrics.latex_table(0.1, rows, config.PAPER_RESULTS)
    assert r"\label{tab:gamma_0p1}" in tex
    assert "64.28" in tex
    assert "62.94" in tex


def test_make_figures_skips_missing_track_a_npz_gracefully(capsys, monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        monkeypatch.setattr(make_figures, "RESULTS", str(tmp_path))
        monkeypatch.setattr(make_figures, "FIG", str(tmp_path / "figures"))

        ok = make_figures.fig_hft_inventory_path()
        out = capsys.readouterr().out
        assert ok is False
        assert "run_hft.py" in out
        assert not (tmp_path / "figures" / "fig5_hft_inventory_path.png").exists()


def test_run_tushare_minute_requires_token_and_passes_api(monkeypatch):
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="TUSHARE_TOKEN"):
        run_tushare_minute.fetch_minute_bars("510300.SH", "20240102", "20240103")

    monkeypatch.setenv("TUSHARE_TOKEN", "dummy-token")
    fake_api = object()
    sample = pd.DataFrame({
        "ts_code": ["510300.SH"],
        "trade_time": ["2024-01-02 09:31:00"],
        "open": [3.5],
        "high": [3.51],
        "low": [3.49],
        "close": [3.5],
        "vol": [1000.0],
        "amount": [3500.0],
    })
    fake_ts = types.ModuleType("tushare")
    fake_ts.set_token = mock.Mock()
    fake_ts.pro_api = mock.Mock(return_value=fake_api)
    fake_ts.pro_bar = mock.Mock(return_value=sample)
    with mock.patch.dict(sys.modules, {"tushare": fake_ts}):
        df = run_tushare_minute.fetch_minute_bars("510300.SH", "20240102", "20240103")

    fake_ts.set_token.assert_called_once_with("dummy-token")
    fake_ts.pro_api.assert_called_once_with("dummy-token")
    assert fake_ts.pro_bar.call_args.kwargs["api"] is fake_api
    assert len(df) == 1


def test_run_tushare_minute_default_end_date_is_today():
    args = run_tushare_minute.build_parser().parse_args([])
    assert args.end_date == dt.date.today().strftime("%Y%m%d")
