"""Stream & convert REAL Tardis.dev full Level-2 order book + trades data (and
locally recorded Binance WebSocket L2 JSONL logs) into `hftbacktest` `.npz` feeds.

Why this exists
---------------
Binance's free `data.binance.vision` archive only publishes `bookTicker` (top-of-book
BBO) and `aggTrades` — not multi-level L2 order book depth. Tardis.dev publishes
complete historical `incremental_book_L2` + `trades` for the **1st of every month**
without an API key (e.g. `binance-futures` BTCUSDT / ETHUSDT / SOLUSDT).

This converter mirrors `hftbacktest.data.utils.tardis.convert` without requiring
`polars`, and adds **streaming UTC-window cutoff** over `.csv.gz` so a 2-hour L2
slice downloads only ~10% of the daily archive instead of 800+ MB.

Usage (Tardis free 1st-of-month full L2):
    python track_a_hftbacktest/download_tardis_l2.py \
        --exchange binance-futures --symbol ETHUSDT --date 2024-05-01 \
        --start-hour 0 --end-hour 2

Usage (convert local Tardis .csv.gz files):
    python track_a_hftbacktest/download_tardis_l2.py \
        --trades-file ETHUSDT_trades.csv.gz \
        --depth-file ETHUSDT_incremental_book_L2.csv.gz \
        --symbol ETHUSDT --date 2024-05-01 --start-hour 0 --end-hour 2

Usage (convert locally recorded Binance WebSocket L2 JSONL from record_binance_l2.py):
    python track_a_hftbacktest/download_tardis_l2.py \
        --from-recorded-jsonl data/raw/ETHUSDT_l2_ws.jsonl \
        --symbol ETHUSDT --out track_a_hftbacktest/ETHUSDT_ws_l2.npz
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import math
import os
import urllib.request
import zlib
from typing import Iterable, Iterator, Optional, Tuple

import numpy as np
from hftbacktest import (
    BUY_EVENT,
    DEPTH_CLEAR_EVENT,
    DEPTH_EVENT,
    DEPTH_SNAPSHOT_EVENT,
    SELL_EVENT,
    TRADE_EVENT,
    event_dtype,
)
from hftbacktest.data.validation import (
    correct_event_order,
    correct_local_timestamp,
    validate_event_order,
)

TARDIS_BASE = "https://datasets.tardis.dev/v1"

KNOWN_TICK = {
    "BTCUSDT": 0.10,
    "ETHUSDT": 0.01,
    "SOLUSDT": 0.001,
    "BNBUSDT": 0.01,
}
KNOWN_LOT = {
    "BTCUSDT": 0.001,
    "ETHUSDT": 0.001,
    "SOLUSDT": 1.0,
    "BNBUSDT": 0.01,
}


def _infer_tick(prices: np.ndarray, fallback: Optional[float]) -> float:
    """Infer tick size from smallest positive price step, snapped to 1-2-5 grid."""
    if fallback is not None and fallback > 0:
        return float(fallback)
    uniq = np.unique(prices[np.isfinite(prices) & (prices > 0)])
    if uniq.size < 2:
        return 0.01
    diffs = np.diff(uniq)
    diffs = diffs[diffs > 1e-12]
    if diffs.size == 0:
        return 0.01
    gap = float(np.min(diffs))
    exp = math.floor(math.log10(gap))
    base = 10.0 ** exp
    for mult in (1, 2, 5, 10):
        if gap <= mult * base * 1.5:
            return round(mult * base, 10)
    return round(base, 10)


def _utc_window_us(date: str, start_hour: float, end_hour: float) -> Tuple[int, int]:
    """Return [lo_us, hi_us) UTC microsecond bounds matching Tardis timestamps."""
    day = dt.datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
    day_us = int(day.timestamp() * 1_000_000)
    return day_us + int(start_hour * 3_600_000_000), day_us + int(end_hour * 3_600_000_000)


def _iter_gzip_lines_url(url: str, api_key: Optional[str] = None, chunk_bytes: int = 262_144) -> Iterator[str]:
    """Stream lines from a remote `.csv.gz` URL, stopping early when caller breaks."""
    headers = {"User-Agent": "Mozilla/5.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, headers=headers)
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    buf = b""
    with urllib.request.urlopen(req, timeout=120) as resp:
        while True:
            chunk = resp.read(chunk_bytes)
            if not chunk:
                break
            data = decomp.decompress(chunk)
            if not data:
                continue
            buf += data
            lines = buf.split(b"\n")
            buf = lines.pop()
            for raw in lines:
                yield raw.decode("utf-8", errors="ignore")
        tail = decomp.flush()
        if tail:
            buf += tail
        if buf:
            for raw in buf.split(b"\n"):
                if raw:
                    yield raw.decode("utf-8", errors="ignore")


def _iter_local_lines(path: str) -> Iterator[str]:
    """Iterate lines from a local `.csv.gz` or plain `.csv` file."""
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8", errors="ignore") as f:
            for line in f:
                yield line.rstrip("\r\n")
    else:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                yield line.rstrip("\r\n")


def parse_tardis_trades_lines(
    lines: Iterable[str],
    lo_us: Optional[int] = None,
    hi_us: Optional[int] = None,
) -> np.ndarray:
    """Parse Tardis `trades` CSV lines into `hftbacktest` `event_dtype` array.

    Expected header:
        exchange,symbol,timestamp,local_timestamp,id,side,price,amount
    """
    evs = []
    exch_ts = []
    local_ts = []
    pxs = []
    qtys = []

    buy_ev = int(BUY_EVENT | TRADE_EVENT)
    sell_ev = int(SELL_EVENT | TRADE_EVENT)
    other_ev = int(TRADE_EVENT)

    it = iter(lines)
    header = next(it, None)
    if header is None:
        return np.zeros(0, dtype=event_dtype)

    for line in it:
        if not line:
            continue
        parts = line.split(",")
        if len(parts) < 8:
            continue
        l_us = int(parts[3])
        if hi_us is not None and l_us >= hi_us:
            break
        if lo_us is not None and l_us < lo_us:
            continue
        e_us = int(parts[2])
        side = parts[5].strip().lower()
        ev = buy_ev if side == "buy" else (sell_ev if side == "sell" else other_ev)
        evs.append(ev)
        exch_ts.append(e_us * 1000)
        local_ts.append(l_us * 1000)
        pxs.append(float(parts[6]))
        qtys.append(float(parts[7]))

    arr = np.zeros(len(evs), dtype=event_dtype)
    if len(evs):
        arr["ev"] = np.asarray(evs, dtype=np.uint64)
        arr["exch_ts"] = np.asarray(exch_ts, dtype=np.int64)
        arr["local_ts"] = np.asarray(local_ts, dtype=np.int64)
        arr["px"] = np.asarray(pxs, dtype=np.float64)
        arr["qty"] = np.asarray(qtys, dtype=np.float64)
    return arr


def parse_tardis_depth_lines(
    lines: Iterable[str],
    lo_us: Optional[int] = None,
    hi_us: Optional[int] = None,
    snapshot_mode: str = "process",
) -> np.ndarray:
    """Parse Tardis `incremental_book_L2` CSV lines into `hftbacktest` `event_dtype`.

    Preserves the exact snapshot-clear semantics of `hftbacktest.data.utils.tardis`:
    when a block of `is_snapshot=true` rows ends, emits `DEPTH_CLEAR_EVENT` before
    the `DEPTH_SNAPSHOT_EVENT` rows for bid and ask sides respectively.
    """
    evs = []
    exch_ts = []
    local_ts = []
    pxs = []
    qtys = []

    ss_bid = []  # tuples (e_ns, l_ns, px, qty)
    ss_ask = []
    is_snapshot = False
    is_sod_snapshot = True

    def flush_snapshot():
        nonlocal ss_bid, ss_ask
        if ss_bid:
            e0, l0 = ss_bid[0][0], ss_bid[0][1]
            # Clear bid range up to deepest snapshot level
            evs.append(int(DEPTH_CLEAR_EVENT | BUY_EVENT))
            exch_ts.append(e0)
            local_ts.append(l0)
            pxs.append(ss_bid[-1][2])
            qtys.append(0.0)
            for e_ns, l_ns, p, q in ss_bid:
                evs.append(int(DEPTH_SNAPSHOT_EVENT | BUY_EVENT))
                exch_ts.append(e_ns)
                local_ts.append(l_ns)
                pxs.append(p)
                qtys.append(q)
            ss_bid = []
        if ss_ask:
            e0, l0 = ss_ask[0][0], ss_ask[0][1]
            evs.append(int(DEPTH_CLEAR_EVENT | SELL_EVENT))
            exch_ts.append(e0)
            local_ts.append(l0)
            pxs.append(ss_ask[-1][2])
            qtys.append(0.0)
            for e_ns, l_ns, p, q in ss_ask:
                evs.append(int(DEPTH_SNAPSHOT_EVENT | SELL_EVENT))
                exch_ts.append(e_ns)
                local_ts.append(l_ns)
                pxs.append(p)
                qtys.append(q)
            ss_ask = []

    it = iter(lines)
    header = next(it, None)
    if header is None:
        return np.zeros(0, dtype=event_dtype)

    for line in it:
        if not line:
            continue
        parts = line.split(",")
        if len(parts) < 8:
            continue
        l_us = int(parts[3])
        if hi_us is not None and l_us >= hi_us:
            break
        snap = parts[4].strip().lower() == "true"
        # Always allow the initial SOD snapshot through when lo_us starts at hour 0,
        # otherwise skip rows strictly before lo_us unless inside SOD snapshot? If lo_us > 0,
        # keep updates from lo_us onward (snapshot_mode='process' will also accept any later snapshot).
        if lo_us is not None and l_us < lo_us:
            if not snap:
                is_sod_snapshot = False
            continue

        e_ns = int(parts[2]) * 1000
        l_ns = l_us * 1000
        side_str = parts[5].strip().lower()
        is_bid = side_str in ("bid", "buy")
        px = float(parts[6])
        qty = float(parts[7])

        if snap:
            if snapshot_mode == "ignore" or (snapshot_mode == "ignore_sod" and is_sod_snapshot):
                continue
            if not is_snapshot:
                is_snapshot = True
                ss_bid = []
                ss_ask = []
            if is_bid:
                ss_bid.append((e_ns, l_ns, px, qty))
            else:
                ss_ask.append((e_ns, l_ns, px, qty))
        else:
            is_sod_snapshot = False
            if is_snapshot:
                is_snapshot = False
                flush_snapshot()
            evs.append(int(DEPTH_EVENT | (BUY_EVENT if is_bid else SELL_EVENT)))
            exch_ts.append(e_ns)
            local_ts.append(l_ns)
            pxs.append(px)
            qtys.append(qty)

    if is_snapshot:
        flush_snapshot()

    arr = np.zeros(len(evs), dtype=event_dtype)
    if len(evs):
        arr["ev"] = np.asarray(evs, dtype=np.uint64)
        arr["exch_ts"] = np.asarray(exch_ts, dtype=np.int64)
        arr["local_ts"] = np.asarray(local_ts, dtype=np.int64)
        arr["px"] = np.asarray(pxs, dtype=np.float64)
        arr["qty"] = np.asarray(qtys, dtype=np.float64)
    return arr


def finalize_hftbacktest_events(
    trades_arr: np.ndarray,
    depth_arr: np.ndarray,
    base_latency_ns: int = 0,
) -> np.ndarray:
    """Merge trades BEFORE depth, correct latency/order, and validate for hftbacktest.

    Trades are concatenated before depth so ties at identical timestamps process
    trades first, preventing double queue-position reduction (matches hftbacktest
    `tardis.convert`).
    """
    if len(trades_arr) == 0 and len(depth_arr) == 0:
        return np.zeros(0, dtype=event_dtype)
    merged = np.concatenate([trades_arr, depth_arr])
    merged = correct_local_timestamp(merged, base_latency_ns)
    data = correct_event_order(
        merged,
        np.argsort(merged["exch_ts"], kind="mergesort"),
        np.argsort(merged["local_ts"], kind="mergesort"),
    )
    validate_event_order(data)
    return data


def convert_recorded_jsonl(path: str, base_latency_ns: int = 0) -> Tuple[np.ndarray, dict]:
    """Convert locally recorded Binance Futures WebSocket L2 JSONL (`record_binance_l2.py`)
    into `hftbacktest` event format.

    Each JSON line has `{"type": "snapshot"|"depth"|"trade", ...}`:
      - snapshot: `exch_ts_ns`, `local_ts_ns`, `bids`: [[px, qty], ...], `asks`: [[px, qty], ...]
      - depth:    `exch_ts_ns`, `local_ts_ns`, `bids`: [[px, qty], ...], `asks`: [[px, qty], ...]
      - trade:    `exch_ts_ns`, `local_ts_ns`, `side`: "buy"|"sell", `price`, `qty`
    """
    t_evs, t_exch, t_loc, t_px, t_qty = [], [], [], [], []
    d_evs, d_exch, d_loc, d_px, d_qty = [], [], [], [], []

    n_trades = 0
    n_depth = 0
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            kind = rec.get("type")
            e_ns = int(rec["exch_ts_ns"])
            l_ns = int(rec["local_ts_ns"])
            if kind == "trade":
                side = str(rec["side"]).lower()
                ev = int((BUY_EVENT if side == "buy" else SELL_EVENT) | TRADE_EVENT)
                t_evs.append(ev)
                t_exch.append(e_ns)
                t_loc.append(l_ns)
                t_px.append(float(rec["price"]))
                t_qty.append(float(rec["qty"]))
                n_trades += 1
            elif kind == "snapshot":
                bids = rec.get("bids", [])
                asks = rec.get("asks", [])
                if bids:
                    d_evs.append(int(DEPTH_CLEAR_EVENT | BUY_EVENT))
                    d_exch.append(e_ns)
                    d_loc.append(l_ns)
                    d_px.append(float(bids[-1][0]))
                    d_qty.append(0.0)
                    for px, qty in bids:
                        d_evs.append(int(DEPTH_SNAPSHOT_EVENT | BUY_EVENT))
                        d_exch.append(e_ns)
                        d_loc.append(l_ns)
                        d_px.append(float(px))
                        d_qty.append(float(qty))
                        n_depth += 1
                if asks:
                    d_evs.append(int(DEPTH_CLEAR_EVENT | SELL_EVENT))
                    d_exch.append(e_ns)
                    d_loc.append(l_ns)
                    d_px.append(float(asks[-1][0]))
                    d_qty.append(0.0)
                    for px, qty in asks:
                        d_evs.append(int(DEPTH_SNAPSHOT_EVENT | SELL_EVENT))
                        d_exch.append(e_ns)
                        d_loc.append(l_ns)
                        d_px.append(float(px))
                        d_qty.append(float(qty))
                        n_depth += 1
            elif kind == "depth":
                for px, qty in rec.get("bids", []):
                    d_evs.append(int(DEPTH_EVENT | BUY_EVENT))
                    d_exch.append(e_ns)
                    d_loc.append(l_ns)
                    d_px.append(float(px))
                    d_qty.append(float(qty))
                    n_depth += 1
                for px, qty in rec.get("asks", []):
                    d_evs.append(int(DEPTH_EVENT | SELL_EVENT))
                    d_exch.append(e_ns)
                    d_loc.append(l_ns)
                    d_px.append(float(px))
                    d_qty.append(float(qty))
                    n_depth += 1

    trades_arr = np.zeros(len(t_evs), dtype=event_dtype)
    if t_evs:
        trades_arr["ev"] = np.asarray(t_evs, dtype=np.uint64)
        trades_arr["exch_ts"] = np.asarray(t_exch, dtype=np.int64)
        trades_arr["local_ts"] = np.asarray(t_loc, dtype=np.int64)
        trades_arr["px"] = np.asarray(t_px, dtype=np.float64)
        trades_arr["qty"] = np.asarray(t_qty, dtype=np.float64)

    depth_arr = np.zeros(len(d_evs), dtype=event_dtype)
    if d_evs:
        depth_arr["ev"] = np.asarray(d_evs, dtype=np.uint64)
        depth_arr["exch_ts"] = np.asarray(d_exch, dtype=np.int64)
        depth_arr["local_ts"] = np.asarray(d_loc, dtype=np.int64)
        depth_arr["px"] = np.asarray(d_px, dtype=np.float64)
        depth_arr["qty"] = np.asarray(d_qty, dtype=np.float64)

    data = finalize_hftbacktest_events(trades_arr, depth_arr, base_latency_ns=base_latency_ns)
    stats = {"n_trades": n_trades, "n_depth_events": n_depth}
    return data, stats


def build_tardis_feed(
    exchange: str,
    symbol: str,
    date: str,
    start_hour: float,
    end_hour: float,
    out_path: str,
    trades_file: Optional[str] = None,
    depth_file: Optional[str] = None,
    snapshot_mode: str = "process",
    base_latency_ns: int = 0,
    api_key: Optional[str] = None,
) -> dict:
    """Download/stream Tardis L2 + trades and save compressed `.npz` + `.meta.json`."""
    lo_us, hi_us = _utc_window_us(date, start_hour, end_hour)
    yyyy, mm, dd = date.split("-")

    if trades_file:
        print(f"Reading local trades: {trades_file}")
        trades_lines = _iter_local_lines(trades_file)
    else:
        tr_url = f"{TARDIS_BASE}/{exchange}/trades/{yyyy}/{mm}/{dd}/{symbol}.csv.gz"
        print(f"Streaming Tardis trades ({start_hour}-{end_hour}h UTC): {tr_url}")
        trades_lines = _iter_gzip_lines_url(tr_url, api_key=api_key)
    trades_arr = parse_tardis_trades_lines(trades_lines, lo_us=lo_us, hi_us=hi_us)
    print(f"  parsed {len(trades_arr):,} trade events")

    if depth_file:
        print(f"Reading local incremental_book_L2: {depth_file}")
        depth_lines = _iter_local_lines(depth_file)
    else:
        dp_url = f"{TARDIS_BASE}/{exchange}/incremental_book_L2/{yyyy}/{mm}/{dd}/{symbol}.csv.gz"
        print(f"Streaming Tardis incremental_book_L2 ({start_hour}-{end_hour}h UTC): {dp_url}")
        depth_lines = _iter_gzip_lines_url(dp_url, api_key=api_key)
    depth_arr = parse_tardis_depth_lines(
        depth_lines, lo_us=lo_us, hi_us=hi_us, snapshot_mode=snapshot_mode
    )
    print(f"  parsed {len(depth_arr):,} L2 depth/snapshot events")

    if len(trades_arr) == 0 or len(depth_arr) == 0:
        raise RuntimeError(
            f"Empty feed for {exchange}/{symbol} {date} {start_hour}-{end_hour}h "
            f"(trades={len(trades_arr)}, depth={len(depth_arr)})."
        )

    data = finalize_hftbacktest_events(trades_arr, depth_arr, base_latency_ns=base_latency_ns)
    tick_size = _infer_tick(trades_arr["px"], KNOWN_TICK.get(symbol.upper()))
    lot_size = KNOWN_LOT.get(symbol.upper(), 0.001)

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    np.savez_compressed(out_path, data=data)

    pos_px = data["px"][data["px"] > 0]
    span_s = float(data["local_ts"][-1] - data["local_ts"][0]) / 1e9 if len(data) > 1 else 0.0
    meta = {
        "exchange": exchange,
        "symbol": symbol,
        "date": date,
        "start_hour": start_hour,
        "end_hour": end_hour,
        "duration_seconds": round(span_s, 3),
        "n_events": int(len(data)),
        "n_trades": int(len(trades_arr)),
        "n_depth_events": int(len(depth_arr)),
        "tick_size": tick_size,
        "lot_size": lot_size,
        "price_min": float(pos_px.min()) if len(pos_px) else 0.0,
        "price_max": float(pos_px.max()) if len(pos_px) else 0.0,
        "feed_type": "full_l2",
        "source": f"tardis.dev {exchange} (trades + incremental_book_L2, full multi-level L2)",
    }
    meta_path = out_path.replace(".npz", ".meta.json")
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)
    print(f"Saved {len(data):,} events ({span_s:.1f}s) -> {out_path}")
    print(f"Saved metadata -> {meta_path}")
    return meta


def main():
    ap = argparse.ArgumentParser(
        description="Stream Tardis.dev full L2 + trades (or recorded Binance WS JSONL) into hftbacktest .npz"
    )
    ap.add_argument("--exchange", default="binance-futures")
    ap.add_argument("--symbol", default="ETHUSDT")
    ap.add_argument("--date", default="2024-05-01", help="YYYY-MM-DD (1st of month is free on Tardis)")
    ap.add_argument("--start-hour", type=float, default=0.0)
    ap.add_argument("--end-hour", type=float, default=2.0)
    ap.add_argument("--trades-file", default=None, help="Optional local Tardis trades .csv/.csv.gz")
    ap.add_argument("--depth-file", default=None, help="Optional local Tardis incremental_book_L2 .csv/.csv.gz")
    ap.add_argument("--from-recorded-jsonl", default=None, help="Convert local WebSocket L2 JSONL instead of Tardis")
    ap.add_argument("--snapshot-mode", choices=["process", "ignore_sod", "ignore"], default="process")
    ap.add_argument("--base-latency-ns", type=int, default=0)
    ap.add_argument("--api-key", default=os.environ.get("TARDIS_API_KEY"))
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    here = os.path.dirname(os.path.abspath(__file__))
    if args.from_recorded_jsonl:
        out_path = args.out or os.path.join(here, f"{args.symbol}_ws_l2.npz")
        data, stats = convert_recorded_jsonl(args.from_recorded_jsonl, base_latency_ns=args.base_latency_ns)
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        np.savez_compressed(out_path, data=data)
        pos_px = data["px"][data["px"] > 0]
        tick_size = _infer_tick(pos_px, KNOWN_TICK.get(args.symbol.upper()))
        span_s = float(data["local_ts"][-1] - data["local_ts"][0]) / 1e9 if len(data) > 1 else 0.0
        meta = {
            "exchange": args.exchange,
            "symbol": args.symbol,
            "duration_seconds": round(span_s, 3),
            "n_events": int(len(data)),
            "n_trades": stats["n_trades"],
            "n_depth_events": stats["n_depth_events"],
            "tick_size": tick_size,
            "lot_size": KNOWN_LOT.get(args.symbol.upper(), 0.001),
            "price_min": float(pos_px.min()) if len(pos_px) else 0.0,
            "price_max": float(pos_px.max()) if len(pos_px) else 0.0,
            "feed_type": "full_l2",
            "source": "local Binance Futures WebSocket L2 recorder (depth@100ms + aggTrade)",
        }
        with open(out_path.replace(".npz", ".meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)
        print(f"Converted {len(data):,} events ({span_s:.1f}s) -> {out_path}")
        return

    tag = f"{args.symbol}-tardis-{args.date}_h{args.start_hour:g}-{args.end_hour:g}"
    out_path = args.out or os.path.join(here, f"{tag}.npz")
    build_tardis_feed(
        exchange=args.exchange,
        symbol=args.symbol,
        date=args.date,
        start_hour=args.start_hour,
        end_hour=args.end_hour,
        out_path=out_path,
        trades_file=args.trades_file,
        depth_file=args.depth_file,
        snapshot_mode=args.snapshot_mode,
        base_latency_ns=args.base_latency_ns,
        api_key=args.api_key,
    )


if __name__ == "__main__":
    main()
