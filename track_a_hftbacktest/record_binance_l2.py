"""Lightweight local Binance Level-2 order book + aggTrade WebSocket recorder.

Supports two Binance market endpoints:
  - `spot-vision` (default): geo-unrestricted public market-data mirrors
      REST: https://data-api.binance.vision/api/v3/depth
      WS  : wss://data-stream.binance.vision/stream
  - `futures`: Binance USD-M Futures endpoints (requires non-restricted region)
      REST: https://fapi.binance.com/fapi/v1/depth
      WS  : wss://fstream.binance.com/stream

Writes a JSONL file directly consumable by:
    python track_a_hftbacktest/download_tardis_l2.py \
        --from-recorded-jsonl data/raw/ETHUSDT_l2_ws.jsonl --symbol ETHUSDT

Requires `websockets` (`pip install websockets`).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import urllib.request

ENDPOINTS = {
    "spot-vision": {
        "rest": "https://data-api.binance.vision/api/v3/depth?symbol={symbol}&limit=1000",
        "ws": "wss://data-stream.binance.vision/stream?streams={sym_l}@depth@100ms/{sym_l}@aggTrade",
    },
    "futures": {
        "rest": "https://fapi.binance.com/fapi/v1/depth?symbol={symbol}&limit=1000",
        "ws": "wss://fstream.binance.com/stream?streams={sym_l}@depth@100ms/{sym_l}@aggTrade",
    },
}


def fetch_rest_snapshot(symbol: str, market: str = "spot-vision") -> dict:
    """Fetch initial Binance L2 depth snapshot via public REST API."""
    url = ENDPOINTS[market]["rest"].format(symbol=symbol.upper())
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    now_ns = time.time_ns()
    exch_ns = int(payload["E"]) * 1_000_000 if "E" in payload else now_ns
    return {
        "type": "snapshot",
        "market": market,
        "lastUpdateId": int(payload["lastUpdateId"]),
        "exch_ts_ns": exch_ns,
        "local_ts_ns": now_ns,
        "bids": payload.get("bids", []),
        "asks": payload.get("asks", []),
    }


async def record_stream(
    symbol: str,
    duration_s: float,
    out_path: str,
    market: str = "spot-vision",
) -> dict:
    try:
        import websockets
    except ImportError as exc:
        raise SystemExit(
            "Please install `websockets` (`pip install websockets`) to record live L2."
        ) from exc

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    url = ENDPOINTS[market]["ws"].format(sym_l=symbol.lower())
    deadline = time.monotonic() + duration_s
    n_depth = 0
    n_trade = 0
    n_snap_levels = 0

    with open(out_path, "w", encoding="utf-8") as f:
        async with websockets.connect(url, ping_interval=20, max_size=2**23, open_timeout=20) as ws:
            snap = fetch_rest_snapshot(symbol, market=market)
            last_uid = snap["lastUpdateId"]
            n_snap_levels = len(snap["bids"]) + len(snap["asks"])
            f.write(json.dumps(snap) + "\n")
            synced = False

            while time.monotonic() < deadline:
                rem = max(0.1, deadline - time.monotonic())
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=rem)
                except asyncio.TimeoutError:
                    break
                local_ns = time.time_ns()
                msg = json.loads(raw)
                stream = msg.get("stream", "")
                data = msg.get("data", {})
                if stream.endswith("@depth@100ms"):
                    u = int(data["u"])
                    U = int(data["U"])
                    if u < last_uid:
                        continue
                    if not synced:
                        if U <= last_uid + 1 <= u or u >= last_uid:
                            synced = True
                        else:
                            continue
                    rec = {
                        "type": "depth",
                        "exch_ts_ns": int(data["E"]) * 1_000_000,
                        "local_ts_ns": local_ns,
                        "bids": data.get("b", []),
                        "asks": data.get("a", []),
                    }
                    f.write(json.dumps(rec) + "\n")
                    n_depth += 1
                elif stream.endswith("@aggTrade"):
                    # m=True means buyer is maker -> aggressor SOLD
                    side = "sell" if data.get("m") else "buy"
                    rec = {
                        "type": "trade",
                        "exch_ts_ns": int(data["T"]) * 1_000_000,
                        "local_ts_ns": local_ns,
                        "side": side,
                        "price": float(data["p"]),
                        "qty": float(data["q"]),
                    }
                    f.write(json.dumps(rec) + "\n")
                    n_trade += 1

    summary = {
        "market": market,
        "symbol": symbol.upper(),
        "duration_s": duration_s,
        "n_snap_levels": n_snap_levels,
        "n_depth_msgs": n_depth,
        "n_trades": n_trade,
        "out_path": out_path,
    }
    print(
        f"Recorded [{market}] {symbol.upper()}: snapshot={n_snap_levels:,} levels, "
        f"depth_msgs={n_depth:,}, aggTrades={n_trade:,} -> {out_path}"
    )
    return summary


def main():
    ap = argparse.ArgumentParser(description="Record Binance live L2 + aggTrades to JSONL")
    ap.add_argument("--symbol", default="ETHUSDT")
    ap.add_argument("--market", choices=list(ENDPOINTS.keys()), default="spot-vision")
    ap.add_argument("--duration", type=float, default=60.0, help="Recording duration in seconds")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    out_path = args.out or os.path.join("data", "raw", f"{args.symbol.upper()}_l2_ws.jsonl")
    asyncio.run(record_stream(args.symbol, args.duration, out_path, market=args.market))


if __name__ == "__main__":
    main()
