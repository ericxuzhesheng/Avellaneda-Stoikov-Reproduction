import sys
from pathlib import Path
import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from track_c_tushare_etf.execution_validation import prepare_sample, simulate


def test_calibration_does_not_see_later_prices():
    times = pd.DatetimeIndex([pd.Timestamp("2024-01-01") + pd.Timedelta(days=d, minutes=i) for d in range(4) for i in range(8)])
    close = 4 + np.arange(len(times)) % 3 * .001
    bars = pd.DataFrame({"trade_time": times, "close": close, "high": close + .01, "low": close - .01})
    _, sigma, _ = prepare_sample(bars, 2)
    bars.loc[bars.trade_time >= "2024-01-03", ["close", "high", "low"]] *= 10
    assert prepare_sample(bars, 2)[1] == sigma


def test_paired_fees_reconcile_and_gap_does_not_fill():
    close = np.full(5, 4.)
    high, low = close + .02, close.copy()
    draws = np.zeros((5, 2))
    continuous, remaining = np.ones(5, dtype=bool), np.ones(5)
    zero = simulate(close, high, low, continuous, remaining, draws, .01, False, 0., .75, 0)
    fee = simulate(close, high, low, continuous, remaining, draws, .01, False, 10., .75, 0)
    assert fee[4] == zero[4] == 4
    assert zero[0] - fee[0] == pytest.approx(fee[3] * .001)
    assert fee[8] <= 20
    gap = simulate(close, high, low, ~continuous, remaining, draws, .01, True, 0., .75, 0)
    assert gap[4] == 0
    both = simulate(close, high, close - .02, continuous, remaining, draws, .01, True, 0., .75, 0)
    assert both[4] == 0 and both[5] == 4
