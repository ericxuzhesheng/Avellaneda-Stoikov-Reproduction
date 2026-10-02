# Avellaneda-Stoikov Market Making Reproduction | 经典库存型做市模型复现

## 2026-10-02：冻结校准与执行敏感性补充

[完整实验](results/execution_validation/report.md)及[论文 PDF](report/report.pdf)新增中国 ETF 主样本验证。使用现有 `510300.SH` 分钟数据：前 20 个交易日（2023-01-03 至 02-07）估计并冻结波动率，后续 191,595 行（2023-02-08 至 2026-06-29）用于检验。本轮未更新行情。

两策略共用随机数，运行 3 个种子 × 2 种成交概率 × 触及/穿透一跳 × 0/3/10 bp 每边费用，共 72 个结果。跨午休、隔夜、缺分钟不成交；双边同时触及的分钟跳过；期末扣不利一跳及费用清仓。每次成交为一份的人民币绝对盈亏，不是账户收益率。

在 3 bp、0.25 成交概率、触及条件下，库存策略三种子平均盈亏为 -1.51 元，对称策略为 -8.32 元，库存标准差分别为 1.65 和 7.91。全部设定的平均盈亏均为负，包括零费率情景；风险降低不足以支持盈利结论。分钟 OHLC 不能恢复实际队列、盘口、延迟、最小交易单位或可卖库存，合成 hftbacktest 和历史加密货币实验仍是独立框架演示。

```bash
python track_c_tushare_etf/execution_validation.py
```

English: a separate, frozen-calibration minute proxy now uses paired random draws and explicit fill, fee, inventory and liquidation scenarios. All tested seed-average P&Ls are negative. Earlier C2 tables below retain their whole-sample calibration and are historical demonstrations; they are not directly comparable to this later evaluation sample.

<p align="center">
  <a href="#中文"><img src="https://img.shields.io/badge/语言-中文-E84D3D?style=for-the-badge&labelColor=3B3F47" alt="中文"></a>
  &nbsp;
  <a href="#english"><img src="https://img.shields.io/badge/Language-English-2F73C9?style=for-the-badge&labelColor=3B3F47" alt="English"></a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/Model-Avellaneda--Stoikov-4CAF50?style=for-the-badge" alt="Avellaneda-Stoikov">
  <img src="https://img.shields.io/badge/Data-Tushare%20ETF%20%2B%20Monte%20Carlo-F2C94C?style=for-the-badge" alt="Tushare ETF">
  <img src="https://img.shields.io/badge/License-MIT-9B51E0?style=for-the-badge" alt="MIT">
</p>

---

## 中文

### 一句话概览

本项目复现 Marco Avellaneda 和 Sasha Stoikov 在 *Quantitative Finance* 发表的经典论文 **High-frequency trading in a limit order book**。核心结论是：做市商不应总是围绕中间价对称挂单，而应围绕库存相关的保留价格报价，用少量利润让渡换取显著的库存风险下降。

历史 Tushare 中国 ETF 代理实验先用 `510300.SH` 日线校准长期尺度，再用 `2023-01-03` 至 `2026-06-29` 的 **196,415** 条 1 分钟数据做回测代理。原 C2 全样本校准结果为：库存策略成交 **12,652** 笔、库存标准差 **2.58**，对称策略成交 **9,901** 笔、库存标准差 **11.82**。这些是旧口径演示值；冻结校准、费用与保守成交条件下的新验证见本文开头。

### 快速导航

| 你想看什么 | 入口 |
|---|---|
| 论文和选题理由 | [文献来源](#文献来源) |
| 模型公式 | [模型定位](#模型定位) |
| 复现轨道 | [复现设计](#复现设计) |
| Tushare ETF 结果 | [最新结果](#最新结果) |
| 如何运行 | [快速开始](#快速开始) |
| 局限性 | [稳健性与边界](#稳健性与边界) |

### 文献来源

| 条目 | 内容 |
|---|---|
| 论文 | Marco Avellaneda and Sasha Stoikov, "High-frequency trading in a limit order book" |
| 期刊 | *Quantitative Finance*, 8(3), 217-224, 2008 |
| DOI | https://doi.org/10.1080/14697680701381228 |
| 选择理由 | 库存型最优做市的经典起点，直接给出保留价格、最优价差和成交强度，适合从论文公式、本地仿真和中国 ETF 代理三个层次复现 |

这篇论文优先级最高，不是因为它最前沿，而是因为它是后续库存风险、最优报价和高频做市研究的基础模型。新增 Tushare 轨道用于把经典模型放到中国可获得 ETF 数据上做尺度校准。

### 研究问题

> 在不预测短期方向的情况下，做市商如何根据自身库存动态调整买卖报价，降低库存风险，同时保留赚取买卖价差的能力？

对称报价基准始终围绕中间价 `s` 挂买卖单。Avellaneda-Stoikov 策略围绕保留价格 `r(s,q,t)` 报价：当库存为正时，保留价格下移，鼓励卖出并抑制继续买入；当库存为负时，保留价格上移，鼓励买入并抑制继续卖出。

### 模型定位

| 模块 | 作用 |
|---|---|
| 保留价格 | `r(s,q,t) = s - q * gamma * sigma^2 * (T-t)`，把库存风险转成报价中心偏移 |
| 最优总价差 | `(2/gamma) * ln(1 + gamma/k) + gamma * sigma^2 * (T-t)` |
| 成交强度 | `lambda(delta) = A * exp(-k * delta)`，报价越远，成交概率越低 |
| 库存策略 | 围绕保留价格报价 |
| 对称基准 | 围绕中间价报价，价差设定相同 |

### 方法摘要

| 步骤 | 实现 |
|---|---|
| 论文复现 | `track0_paper/run_paper.py` 使用论文参数做 Monte Carlo |
| 中国 ETF 校准 | `track_c_tushare_etf/run_tushare_etf.py` 用 Tushare `fund_daily` 估计 `510300.SH` 日频价格波动 |
| 基准比较 | 每个参数下同时运行库存偏斜策略和对称报价策略 |
| 输出 | CSV/JSON 结果表、库存风险对比图、论文图表 |
| 验证 | `pytest` 检查公式与校准函数，脚本运行生成结果 |

### 数据与市场设定

Track C 使用 Tushare ETF 日线数据：

| 字段 | 数值 |
|---|---:|
| 标的 | `510300.SH` 沪深 300 ETF |
| 日线起始日期 | `2021-01-04` |
| 日线结束日期 | `2026-06-30` |
| 日线观测数 | 1328 |
| 最新收盘价 `s0` | 5.019 |
| 日频价格波动 `sigma` | 0.0575 |
| 年化实现波动率 | 18.20% |
| 分钟级窗口 | `2023-01-03 09:30:00` 至 `2026-06-29 15:00:00` |
| 分钟级观测数 | 196,415 |
| 分钟级价格波动 | 0.00328 |

日线数据只用于长期价格尺度和波动率参照；分钟数据是当前主回测证据。Tushare 分钟 bar 仍不包含真实 Level2 队列、盘口深度和延迟，因此成交过程使用可解释的 bar 内高低价触达 + 指数衰减成交概率代理。

### 复现设计

| 轨道 | 目标 | 状态 |
|---|---|---|
| Track 0: Paper Monte Carlo | 复现论文表 1-3 与报价路径图 | 可运行 |
| Track A: hftbacktest | 用真实/合成盘口框架测试 AS 规则 | 保留原工程 |
| Track B: Hummingbot | 提供实盘/纸面交易框架入口 | 保留原工程 |
| Track C1: Tushare ETF daily | 用中国 ETF 日线校准 AS 参数并做代理实验 | 已完成 |
| Track C2: Tushare ETF minute | 用 Tushare 1 分钟数据做分钟级库存回测代理 | 已完成 |

### 最新结果

Track C 的默认命令运行 `gamma = 0.1, 1, 10` 三组参数，每组 1000 条 Monte Carlo 路径。

| gamma | 策略 | 利润均值 | 利润 std | 终端库存均值 | 终端库存 std |
|---:|---|---:|---:|---:|---:|
| 0.1 | 库存偏斜 | 68.54 | 5.49 | 0.34 | 9.04 |
| 0.1 | 对称报价 | 68.55 | 5.50 | 0.35 | 9.12 |
| 1.0 | 库存偏斜 | 66.45 | 4.77 | -0.42 | 8.36 |
| 1.0 | 对称报价 | 66.48 | 4.78 | -0.45 | 9.19 |
| 10.0 | 库存偏斜 | 41.53 | 2.07 | 0.19 | **5.04** |
| 10.0 | 对称报价 | 42.08 | 2.12 | 0.65 | 9.96 |

解释：原论文 `gamma=0.1` 搬到低价 ETF 日频尺度时，库存偏斜项较弱，效果不明显；当 `gamma=10` 时，库存控制效果明显，但利润均值略低。这正是 AS 模型的经济含义：做市商通过偏斜报价换取更低库存风险。

分钟级 Tushare 代理进一步提高了复现标准：

| 策略 | 最终 NAV | NAV std | 库存均值 | 库存 std | 平均绝对库存 | 成交笔数 | 平均价差 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 库存偏斜 | -4.2001 | 1.3576 | 0.19 | **2.58** | **1.53** | 12,652 | 0.0041 |
| 对称报价 | -16.2738 | 10.1202 | -0.14 | 11.82 | 10.04 | 9,901 | 0.0041 |

### 关键图表

<p align="center"><img src="figures/fig8_tushare_inventory_comparison.png" width="760" alt="Tushare ETF inventory comparison"></p>

<p align="center"><img src="figures/fig9_tushare_minute_inventory_path.png" width="760" alt="Tushare minute inventory path"></p>

### 稳健性与边界

| 边界 | 说明 |
|---|---|
| 分钟 bar 仍不是 Level2 | Tushare 1 分钟数据没有订单簿、逐笔成交和队列位置 |
| 成交强度未由真实订单簿估计 | Track C 保留论文的 `A exp(-k delta)` 假设 |
| 参数有尺度问题 | `gamma` 在不同价格单位、波动单位、时间尺度下不能机械照搬 |
| Track 0 高 gamma 利润均值敏感 | 本地 300 路径烟测中库存 std 与论文一致，但 `gamma=0.5` 利润均值对仿真细节敏感，应以 1000 路径正式结果和库存风险指标为主 |
| 不是交易建议 | 本项目是论文复现和方法论研究，不构成实盘策略建议 |

### 项目结构

```text
.
|-- config.py                         # 论文参数
|-- src/                              # AS 公式、仿真和指标工具
|-- track0_paper/                     # 论文 Monte Carlo 复现
|-- track_a_hftbacktest/              # hftbacktest 轨道
|-- track_b_hummingbot/               # Hummingbot 轨道
|-- track_c_tushare_etf/              # Tushare ETF 校准轨道
|-- data/raw/                         # Tushare 原始导出
|-- data/processed/                   # 校准参数 JSON
|-- results/                          # CSV/JSON 结果
|-- figures/                          # 图表
|-- report/                           # LaTeX 报告
`-- tests/                            # 单元测试
```

### 快速开始

```bash
pip install -r requirements.txt

# 论文 Monte Carlo 复现
python track0_paper/run_paper.py

# Tushare ETF 校准复现，需要本地环境变量 TUSHARE_TOKEN
python track_c_tushare_etf/run_tushare_etf.py \
  --ts-code 510300.SH \
  --start-date 20210101 \
  --end-date 20260630 \
  --sims 1000

# Tushare 1 分钟回测代理
python track_c_tushare_etf/run_tushare_minute.py \
  --ts-code 510300.SH \
  --start-date 20230101 \
  --end-date 20260630 \
  --gamma 10 \
  --spread-scale 0.01

# 单元测试
python -m pytest
```

---

## English

### At A Glance

This repository reproduces Marco Avellaneda and Sasha Stoikov's classic market-making paper, **High-frequency trading in a limit order book**. The central mechanism is inventory-aware quoting: a market maker shifts quotes around a reservation price instead of quoting symmetrically around the mid-price.

The new Tushare track calibrates the model scale from the CSI 300 ETF proxy `510300.SH` and adds a minute-level proxy backtest. Using **196,415** one-minute bars from `2023-01-03` to `2026-06-29`, inventory-skewed quoting produces 12,652 fills and inventory standard deviation of **2.58**, while the symmetric benchmark produces 9,901 fills, inventory standard deviation of **11.82**, and a much larger absolute inventory load.

### Navigation

| Looking for | Section |
|---|---|
| Paper source | [Source](#source) |
| Model equations | [Model Positioning](#model-positioning) |
| Reproduction tracks | [Reproduction Design](#reproduction-design) |
| Tushare ETF results | [Latest Results](#latest-results) |
| Run commands | [Quick Start](#quick-start) |
| Limitations | [Robustness And Boundaries](#robustness-and-boundaries) |

### Source

| Item | Detail |
|---|---|
| Paper | Marco Avellaneda and Sasha Stoikov, "High-frequency trading in a limit order book" |
| Journal | *Quantitative Finance*, 8(3), 217-224, 2008 |
| DOI | https://doi.org/10.1080/14697680701381228 |
| Why this paper | It is the canonical starting point for inventory-based optimal market making and gives directly reproducible formulas for reservation price, spread, and fill intensity |

### Research Question

> How should a market maker quote bid and ask prices when it wants to earn spread while controlling inventory risk?

The symmetric benchmark quotes around the mid-price. The Avellaneda-Stoikov strategy quotes around a reservation price that falls when inventory is long and rises when inventory is short.

### Model Positioning

| Component | Role |
|---|---|
| Reservation price | `r(s,q,t) = s - q * gamma * sigma^2 * (T-t)` |
| Optimal spread | `(2/gamma) * ln(1 + gamma/k) + gamma * sigma^2 * (T-t)` |
| Fill intensity | `lambda(delta) = A * exp(-k * delta)` |
| Inventory strategy | Center quotes on the reservation price |
| Symmetric benchmark | Center the same spread on the mid-price |

### Method Summary

| Step | Implementation |
|---|---|
| Paper reproduction | `track0_paper/run_paper.py` runs Monte Carlo with the paper's parameters |
| China ETF calibration | `track_c_tushare_etf/run_tushare_etf.py` estimates price scale and volatility from Tushare `fund_daily` |
| Benchmarking | Each setting compares inventory-skewed quoting against symmetric quoting |
| Outputs | CSV/JSON tables and figures |
| Validation | Unit tests plus runnable reproduction scripts |

### Data And Market Setup

Track C uses Tushare daily ETF data:

| Field | Value |
|---|---:|
| Asset | `510300.SH` CSI 300 ETF |
| Start date | `2021-01-04` |
| End date | `2026-06-30` |
| Observations | 1328 |
| Latest close `s0` | 5.019 |
| Daily price volatility `sigma` | 0.0575 |
| Annualized realized volatility | 18.20% |
| Minute window | `2023-01-03 09:30:00` to `2026-06-29 15:00:00` |
| Minute observations | 196,415 |
| Minute price volatility | 0.00328 |

The daily data calibrate the long-window scale. The minute bars are the main intraday evidence. They still are not Level2 data, so the execution model is a bar-touch proxy with an exponential fill-probability decay.

### Reproduction Design

| Track | Purpose | Status |
|---|---|---|
| Track 0: Paper Monte Carlo | Reproduce the paper tables and quote-path figures | Runnable |
| Track A: hftbacktest | Test the AS rule inside a market-data backtesting framework | Preserved |
| Track B: Hummingbot | Provide a paper/live bot implementation path | Preserved |
| Track C1: Tushare ETF daily | Calibrate the AS proxy from China ETF daily data | Added here |
| Track C2: Tushare ETF minute | Run a minute-level intraday proxy backtest | Added here |

### Latest Results

| gamma | Strategy | Profit Mean | Profit Std | Final Inventory Mean | Final Inventory Std |
|---:|---|---:|---:|---:|---:|
| 0.1 | Inventory-skewed | 68.54 | 5.49 | 0.34 | 9.04 |
| 0.1 | Symmetric | 68.55 | 5.50 | 0.35 | 9.12 |
| 1.0 | Inventory-skewed | 66.45 | 4.77 | -0.42 | 8.36 |
| 1.0 | Symmetric | 66.48 | 4.78 | -0.45 | 9.19 |
| 10.0 | Inventory-skewed | 41.53 | 2.07 | 0.19 | **5.04** |
| 10.0 | Symmetric | 42.08 | 2.12 | 0.65 | 9.96 |

At the original paper-like `gamma=0.1`, the ETF daily-volatility scale makes the inventory skew small. At `gamma=10`, the inventory-control effect is clear, but average profit is slightly lower. This is the model's intended trade-off.

Minute-level proxy result:

| Strategy | Final NAV | NAV Std | Inventory Mean | Inventory Std | Mean Absolute Inventory | Fills | Avg Spread |
|---|---:|---:|---:|---:|---:|---:|---:|
| Inventory-skewed | -4.2001 | 1.3576 | 0.19 | **2.58** | **1.53** | 12,652 | 0.0041 |
| Symmetric | -16.2738 | 10.1202 | -0.14 | 11.82 | 10.04 | 9,901 | 0.0041 |

### Key Figures

<p align="center"><img src="figures/fig8_tushare_inventory_comparison.png" width="760" alt="Tushare ETF inventory comparison"></p>

<p align="center"><img src="figures/fig9_tushare_minute_inventory_path.png" width="760" alt="Tushare minute inventory path"></p>

### Robustness And Boundaries

| Boundary | Explanation |
|---|---|
| Minute bars are not Level2 | Tushare 1-minute bars have no queue position, order book depth, or tick-level fills |
| Fill intensity is assumed, not estimated | Track C keeps the paper's `A exp(-k delta)` intensity |
| Parameters are scale-sensitive | `gamma` must be interpreted relative to price unit, volatility unit, and time scale |
| High-gamma paper reproduction is profit-sensitive | Inventory standard deviation matches the paper more robustly than high-gamma mean profit |
| Not trading advice | This is a research reproduction, not a live trading recommendation |

### Repository Structure

```text
.
|-- config.py
|-- src/
|-- track0_paper/
|-- track_a_hftbacktest/
|-- track_b_hummingbot/
|-- track_c_tushare_etf/
|-- data/
|-- results/
|-- figures/
|-- report/
`-- tests/
```

### Quick Start

```bash
pip install -r requirements.txt

python track0_paper/run_paper.py

python track_c_tushare_etf/run_tushare_etf.py \
  --ts-code 510300.SH \
  --start-date 20210101 \
  --end-date 20260630 \
  --sims 1000

python track_c_tushare_etf/run_tushare_minute.py \
  --ts-code 510300.SH \
  --start-date 20230101 \
  --end-date 20260630 \
  --gamma 10 \
  --spread-scale 0.01

python -m pytest
```

---

## License

MIT License.

## hftbacktest Framework Run (2026-07-12)

Run `python track_a_hftbacktest/run_suite_backtest.py`. The comparison uses
`hftbacktest 2.4.x` for latency, risk-adverse queueing, post-only orders,
matching, and fees, and writes to `results/hftbacktest/`. Its supplied feed is
reproducible synthetic L2, not historical 510300.SH Level2.
