# Track C: Tushare ETF Calibration

This track calibrates the Avellaneda-Stoikov simulation scale from a China ETF
that can be queried through Tushare. It is not an order-book reproduction: the
Tushare daily data are used to set the mid-price level and daily volatility,
then the paper's arrival-intensity model is used for controlled Monte Carlo.

Default asset: `510300.SH` (CSI 300 ETF).

```powershell
python track_c_tushare_etf/run_tushare_etf.py --ts-code 510300.SH --start-date 20210101 --end-date 20260630 --gamma-grid 0.1,1,10 --sims 1000
```

Outputs:

- `data/raw/510300_SH_fund_daily.csv`
- `data/processed/510300_SH_calibration.json`
- `results/tushare_etf_summary.csv`
- `results/tushare_etf_summary.json`
- `figures/fig8_tushare_inventory_comparison.png`

Minute-level proxy:

```powershell
python track_c_tushare_etf/run_tushare_minute.py --ts-code 510300.SH --start-date 20260601 --end-date 20260605 --gamma 10 --spread-scale 0.01
```

Additional outputs:

- `data/raw/510300_SH_1min_20260601_20260605.csv`
- `results/tushare_minute_summary.csv`
- `results/tushare_minute_summary.json`
- `results/tushare_minute_inventory_path.csv`
- `figures/fig9_tushare_minute_inventory_path.png`

The minute track is the primary intraday evidence. It is still a bar-based
proxy, not Level2 replay, because Tushare minute bars do not include order book
depth or queue position.

The script reads the token from `TUSHARE_TOKEN`; it does not write the token to
disk.
