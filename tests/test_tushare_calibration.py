import pandas as pd

from track_c_tushare_etf.run_tushare_etf import calibrate_from_daily


def test_calibration_uses_sorted_daily_prices():
    dates = pd.date_range("2024-01-01", periods=40, freq="B")
    df = pd.DataFrame(
        {
            "ts_code": ["510300.SH"] * len(dates),
            "trade_date": dates,
            "open": 4.0,
            "high": 4.1,
            "low": 3.9,
            "close": [4.0 + i * 0.01 for i in range(len(dates))],
            "vol": 1000.0,
            "amount": 4000.0,
        }
    )
    out = calibrate_from_daily(df)
    assert out["ts_code"] == "510300.SH"
    assert out["observations"] == 40
    assert out["s0"] > 4.0
    assert out["sigma_daily_price"] > 0
