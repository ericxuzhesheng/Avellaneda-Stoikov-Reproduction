"""Cross-track figures combining Track 0 (paper MC), Track A (hftbacktest),
and Track B (Hummingbot cadence). Run after the three track scripts.

    python make_figures.py
Produces figures/fig5_hft_inventory_path.{pdf,png} and
        figures/fig6_cross_track_inventory_std.{pdf,png}.
"""

import json
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

import sys
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
from src import plotstyle
plotstyle.apply()

RESULTS = os.path.join(ROOT, "results")
FIG = os.path.join(ROOT, "figures")


def _save(fig, name):
    os.makedirs(FIG, exist_ok=True)
    fig.savefig(os.path.join(FIG, name + ".pdf"))
    fig.savefig(os.path.join(FIG, name + ".png"), dpi=140)
    plt.close(fig)


def fig_hft_inventory_path():
    """Track A: inventory time series, inventory vs symmetric, in the real LOB engine."""
    npz_path = os.path.join(RESULTS, "track_a_timeseries.npz")
    if not os.path.exists(npz_path):
        print(
            f"[skip] {npz_path} not found; run "
            "'python track_a_hftbacktest/run_hft.py' first to generate fig5_hft_inventory_path."
        )
        return False
    ts = np.load(npz_path)
    inv_t = (ts["inv_ts"] - ts["inv_ts"][0]) / 1e9
    sym_t = (ts["sym_ts"] - ts["sym_ts"][0]) / 1e9
    fig, ax = plt.subplots(figsize=(8, 4.2))
    ax.plot(sym_t, ts["sym_pos"], color=plotstyle.COLOR_SYMMETRIC, lw=1.0, label="对称基准（库存漂移）")
    ax.plot(inv_t, ts["inv_pos"], color=plotstyle.COLOR_INVENTORY, lw=1.1, label="库存策略（受控）")
    ax.axhline(0, color="black", lw=0.5, alpha=0.5)
    ax.set_xlabel("时间 (秒)")
    ax.set_ylabel("库存 (手)")
    ax.set_title("Track A（hftbacktest 真实撮合引擎）：A–S 报价下的库存路径")
    ax.legend(loc="best", fontsize=9)
    fig.tight_layout()
    _save(fig, "fig5_hft_inventory_path")
    return True


def _load(name):
    path = os.path.join(RESULTS, name)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def fig_cross_track_inventory_std():
    """Inventory std (risk) across every available track, inventory vs symmetric.

    Real-data tracks are added automatically when their summaries exist, so the
    figure grows from the offline-only baseline to the full comparison without
    code changes (graceful fallback)."""
    t0 = _load("summary.json")
    # (label, summary-dict, inv-key, sym-key) -- only included if the file exists
    specs = []
    if t0:
        specs.append(("Track 0\n论文蒙特卡洛", {"inventory": t0["0.1"]["inventory"],
                      "symmetric": t0["0.1"]["symmetric"]}, "final_q_std"))
    for fname, label in [
        ("track_a_summary.json", "Track A\nhftbacktest(合成)"),
        ("track_a_real_summary.json", "Track A\nhftbacktest(真实)"),
        ("track_b_summary.json", "Track B\nHummingbot(离线)"),
        ("track_b_real_summary.json", "Track B\nHummingbot(真实)"),
    ]:
        d = _load(fname)
        if d:
            specs.append((label, d, "position_std"))

    if not specs:
        print("[skip] no track summary JSON files found; skipped fig6_cross_track_inventory_std.")
        return False

    labels = [s[0] for s in specs]
    inv_std = [s[1]["inventory"][s[2]] for s in specs]
    sym_std = [s[1]["symmetric"][s[2]] for s in specs]

    x = np.arange(len(labels))
    w = 0.38
    fig, ax = plt.subplots(figsize=(max(8, 1.7 * len(labels)), 4.6))
    b1 = ax.bar(x - w / 2, inv_std, w, color=plotstyle.COLOR_INVENTORY, label="库存策略")
    b2 = ax.bar(x + w / 2, sym_std, w, color=plotstyle.COLOR_SYMMETRIC, label="对称基准")
    ax.bar_label(b1, fmt="%.1f", fontsize=9)
    ax.bar_label(b2, fmt="%.1f", fontsize=9)
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=9)
    ax.set_ylabel("终端库存标准差")
    ax.set_title("各轨道库存风险对照：A–S 库存控制 vs 对称基准")
    ax.legend(loc="upper left", fontsize=9)
    ax.grid(alpha=0.3, axis="y")
    fig.tight_layout()
    _save(fig, "fig6_cross_track_inventory_std")
    return True


def fig_track_a_real_pnl():
    """Track A real data: P&L mean +/- std ACROSS windows -- the risk story.

    The symmetric benchmark's huge P&L dispersion is the directional risk it
    takes; the inventory strategy's P&L is far more stable. Skipped if the real
    summary is absent."""
    d = _load("track_a_real_summary.json")
    if not d or "pnl_std" not in d.get("inventory", {}):
        return False
    names = ["库存策略", "对称基准"]
    means = [d["inventory"]["pnl_mean"], d["symmetric"]["pnl_mean"]]
    stds = [d["inventory"]["pnl_std"], d["symmetric"]["pnl_std"]]
    colors = [plotstyle.COLOR_INVENTORY, plotstyle.COLOR_SYMMETRIC]
    nwin = d["inventory"].get("n_windows", "?")

    fig, ax = plt.subplots(figsize=(6.4, 4.4))
    bars = ax.bar(names, means, yerr=stds, capsize=8, color=colors, alpha=0.9,
                  error_kw={"elinewidth": 1.6, "ecolor": "#222"})
    ax.axhline(0, color="black", lw=0.6)
    for b, m, s in zip(bars, means, stds):
        ax.text(b.get_x() + b.get_width() / 2, m, f"  {m:.1f}±{s:.1f}",
                ha="center", va="bottom" if m >= 0 else "top", fontsize=10)
    ax.set_ylabel("终端盈亏（跨窗口）")
    ax.set_title(f"Track A 真实 Binance 数据：盈亏均值 ± 跨窗口标准差（{nwin} 个窗口）")
    ax.grid(alpha=0.3, axis="y")
    fig.tight_layout()
    _save(fig, "fig7_track_a_real_pnl")
    return True


def fig_glft_l2_attribution():
    """Layers 2-3 real Tardis L2: 4-way ablation, PnL attribution, and fee-tier sensitivity."""
    btc = _load("track_a_glft_btcusdt_l2_summary.json")
    eth = _load("track_a_glft_ethusdt_l2_summary.json")
    if not btc and not eth:
        return False

    primary = btc or eth
    primary_label = "BTCUSDT 2020-02-01 (2h L2)" if btc else "ETHUSDT 2024-05-01 (1h L2)"
    ts_name = "track_a_glft_btcusdt_l2_timeseries.npz" if btc else "track_a_glft_ethusdt_l2_timeseries.npz"
    ts_path = os.path.join(RESULTS, ts_name)

    fig, axes = plt.subplots(1, 3, figsize=(15.0, 4.4))

    # Panel A: 4-way ablation Net PnL on BTC & ETH
    variants = ["symmetric", "as_naive", "glft_calibrated", "glft_micro_guarded"]
    vlabels = ["对称基准", "朴素AS", "GLFT校准", "GLFT+微结构\n+风控"]
    x = np.arange(len(variants))
    ax0 = axes[0]
    if btc and eth:
        w = 0.36
        b_pnl = [btc["ablation"][v]["final_pnl"] for v in variants]
        e_pnl = [eth["ablation"][v]["final_pnl"] for v in variants]
        ax0.bar(x - w / 2, b_pnl, w, label="BTCUSDT (2h)", color=plotstyle.COLOR_INVENTORY)
        ax0.bar(x + w / 2, e_pnl, w, label="ETHUSDT (1h)", color=plotstyle.COLOR_SYMMETRIC)
        ax0.legend(fontsize=8)
    else:
        p_pnl = [primary["ablation"][v]["final_pnl"] for v in variants]
        ax0.bar(x, p_pnl, 0.55, color=plotstyle.COLOR_INVENTORY)
    ax0.axhline(0, color="black", lw=0.7)
    ax0.set_xticks(x)
    ax0.set_xticklabels(vlabels, fontsize=8.5)
    ax0.set_ylabel("净盈亏 (USDT, -0.5 bp返佣)")
    ax0.set_title("A. 真实 L2 四档消融净盈亏")
    ax0.grid(alpha=0.3, axis="y")

    # Panel B: PnL decomposition across fee tiers on primary L2 feed (glft_micro_guarded)
    ax1 = axes[1]
    tiers = ["prob_queue_fee_-0.5bps", "prob_queue_fee_0bps", "prob_queue_fee_2bps"]
    tlabels = ["-0.5 bp\nMaker返佣", "0 bp\nVIP零费", "+2.0 bp\n普通Maker"]
    comp_names = ["价差捕获", "30s Markout", "残余库存", "费率/返佣", "净PnL"]
    comp_colors = ["#2A9D8F", "#E76F51", "#8D99AE", "#F4A261", "#264653"]
    tx = np.arange(len(tiers))
    bw = 0.15
    for idx_c, cname in enumerate(comp_names):
        vals = []
        for tk in tiers:
            a = primary["sensitivity"][tk]["attribution"]
            if cname == "价差捕获":
                vals.append(a["spread_capture"])
            elif cname == "30s Markout":
                vals.append(a["markouts"]["30s"]["markout_pnl"])
            elif cname == "残余库存":
                vals.append(a["residual_inventory_mtm"])
            elif cname == "费率/返佣":
                vals.append(-a["total_fee"])
            else:
                vals.append(a["net_pnl"])
        ax1.bar(tx + (idx_c - 2) * bw, vals, bw, label=cname, color=comp_colors[idx_c])
    ax1.axhline(0, color="black", lw=0.7)
    ax1.set_xticks(tx)
    ax1.set_xticklabels(tlabels, fontsize=8.5)
    ax1.set_ylabel("USDT")
    ax1.set_title(f"B. 损益归因与费率敏感性 ({primary_label})")
    ax1.legend(fontsize=7.5, ncol=2, loc="upper right")
    ax1.grid(alpha=0.3, axis="y")

    # Panel C: Inventory path comparison on primary L2 feed
    ax2 = axes[2]
    if os.path.exists(ts_path):
        ts = np.load(ts_path)
        t_min = (ts["symmetric_ts"] - ts["symmetric_ts"][0]) / 60e9
        ax2.plot(t_min, ts["symmetric_pos"], color=plotstyle.COLOR_SYMMETRIC, lw=0.9, alpha=0.85, label="对称基准")
        t_m2 = (ts["glft_calibrated_ts"] - ts["glft_calibrated_ts"][0]) / 60e9
        ax2.plot(t_m2, ts["glft_calibrated_pos"], color="#457B9D", lw=1.0, alpha=0.9, label="GLFT校准")
        t_m3 = (ts["glft_micro_guarded_ts"] - ts["glft_micro_guarded_ts"][0]) / 60e9
        ax2.plot(t_m3, ts["glft_micro_guarded_pos"], color=plotstyle.COLOR_INVENTORY, lw=1.1, label="GLFT+微结构+风控")
        ax2.axhline(0, color="black", lw=0.6, alpha=0.5)
        ax2.set_xlabel("时间 (分钟)")
        ax2.set_ylabel("库存 (手)")
        ax2.set_title(f"C. 真实 L2 库存路径 ({primary_label})")
        ax2.legend(fontsize=8, loc="best")
        ax2.grid(alpha=0.3)
    else:
        ax2.text(0.5, 0.5, "timeseries npz not found", ha="center", va="center")

    fig.tight_layout()
    _save(fig, "fig10_glft_l2_attribution")
    return True


def main():
    written = []
    if fig_hft_inventory_path():
        written.append("fig5")
    if fig_cross_track_inventory_std():
        written.append("fig6")
    if fig_track_a_real_pnl():
        written.append("fig7")
    if fig_glft_l2_attribution():
        written.append("fig10")
    if written:
        print(f"wrote {'/'.join(written)} to", FIG)
    else:
        print("no figures written; missing required inputs in", RESULTS)


if __name__ == "__main__":
    main()
