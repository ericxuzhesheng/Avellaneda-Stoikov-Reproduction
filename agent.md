# Avellaneda-Stoikov Reproduction Agent Notes

Use this file when updating the teacher-facing LaTeX report or backtest evidence
for this repository.

## Report Logic

- Write one article-style LaTeX report in `report/report.tex` and compile
  `report/report.pdf`.
- Follow the user's `leadlag2复现报告.pdf` style: title page, abstract, table of
  contents, model derivation, data and assumptions, backtest design, result
  tables, figures, limitations, and a short human learning reflection.
- Keep the tone factual and studious. Explain what is faithful to
  Avellaneda-Stoikov and what is an engineering approximation.
- The main teacher-facing data story should use `510300.SH` CSI 300 ETF minute
  bars as the China-market proxy, with hftbacktest as the execution-framework
  check.
- Older SOLUSDT hftbacktest public-archive runs and ETH-USDT Hummingbot paper
  runs are framework demonstrations. Do not present them as the same market or
  same sample as the `510300.SH` China ETF proxy.
- If crypto data is mentioned, explain that it was used because Hummingbot and
  public Binance archives provide accessible connector/order-event examples.
- Label synthetic or BBO-only feeds clearly. They are not historical full
  Level2 replay.

## Completion Checks

- `README.md`, `report/report.tex`, `report/report.pdf`, and
  `results/hftbacktest/summary.json` must agree on data source, market, sample
  window, framework, and limitations.
- Remove LaTeX auxiliary files before committing.
- Stage only task-relevant files.
