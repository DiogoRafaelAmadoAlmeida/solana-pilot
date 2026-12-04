#!/usr/bin/env python3
"""Replay recorded Paper or Live entries against free pool candles; never submits transactions.

The replay uses recorded net P&L for the selected mode. Paper results reflect the
simulation model active at each fill; live results reflect the app's swap ledger
and may omit separate network fees. A candidate entry filter only removes an
observed trade; it does not invent substitute trades.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen


DEX_BASE = "https://api.dexscreener.com"
GECKO_BASE = "https://api.geckoterminal.com/api/v2"
USER_AGENT = "SolanaPilot-Research/1.0"
GECKO_MIN_INTERVAL = 7.5  # Conservative against the public endpoint's stated ~10 req/min.


def _get_json(url: str) -> Any:
    request = Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/json;version=20230203",
    })
    with urlopen(request, timeout=20) as response:
        return json.load(response)


def load_trades(db_path: Path, mode: str, since: float | None = None) -> list[dict[str, Any]]:
    if mode not in {"paper", "live"}:
        raise ValueError("Mode must be paper or live.")
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=8)
    connection.row_factory = sqlite3.Row
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(trades)").fetchall()}
        pair_column = "pair_address" if "pair_address" in columns else "NULL AS pair_address"
        context_column = "market_context" if "market_context" in columns else "'{}' AS market_context"
        where_since = " AND created_at>=?" if since is not None else ""
        params: tuple[Any, ...] = (mode, since) if since is not None else (mode,)
        rows = connection.execute(
            "SELECT created_at, mode, side, status, symbol, mint, amount_usd, "
            f"price_usd, pnl_usd, note, {pair_column}, {context_column} FROM trades "
            f"WHERE mode=? AND status='filled'{where_since} ORDER BY created_at, id", params
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def _read_saved_candles(db_path: Path | None, pool: str) -> list[list[float]]:
    if not db_path or not db_path.exists():
        return []
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=8)
    connection.row_factory = sqlite3.Row
    try:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='candle_bars'"
        ).fetchone()
        if not exists:
            return []
        rows = connection.execute(
            "SELECT opened_at, open, high, low, close, volume_usd FROM candle_bars "
            "WHERE pool_address=? AND timeframe='1m' ORDER BY opened_at", (pool,),
        ).fetchall()
        return [[float(row[key]) for key in ("opened_at", "open", "high", "low", "close", "volume_usd")]
                for row in rows]
    finally:
        connection.close()


def fetch_market_history(trades: list[dict[str, Any]], output: Path, mode: str = "live",
                         db_path: Path | None = None) -> dict[str, Any]:
    mints = sorted({str(row["mint"]) for row in trades if row.get("mint")})
    if not mints:
        raise RuntimeError("No filled live trades with token mints are recorded.")

    best: dict[str, dict[str, Any]] = {}
    for trade in trades:
        mint = str(trade.get("mint") or "")
        address = str(trade.get("pair_address") or "")
        if not address:
            try:
                address = str((json.loads(trade.get("market_context") or "{}")).get("pair_address") or "")
            except (TypeError, ValueError):
                address = ""
        if mint in mints and address and mint not in best:
            best[mint] = {
                "pool": address, "dex": None, "symbol": trade.get("symbol"),
                "liquidity_usd": None, "pool_source": "trade-time snapshot",
            }

    lookup_mints = [mint for mint in mints if mint not in best]
    if lookup_mints:
        url = f"{DEX_BASE}/tokens/v1/solana/{','.join(lookup_mints)}"
        pair_rows = _get_json(url)
        if not isinstance(pair_rows, list):
            raise RuntimeError("DEX Screener returned an unexpected token-pairs response.")
        for pair in pair_rows:
            if not isinstance(pair, dict) or pair.get("chainId") != "solana":
                continue
            base = pair.get("baseToken") or {}
            mint = base.get("address")
            address = pair.get("pairAddress")
            if mint not in lookup_mints or not address:
                continue
            liquidity = float((pair.get("liquidity") or {}).get("usd") or 0)
            if mint not in best or liquidity > float(best[mint].get("liquidity_usd") or 0):
                best[mint] = {
                    "pool": address,
                    "dex": pair.get("dexId"),
                    "symbol": base.get("symbol"),
                    "liquidity_usd": liquidity,
                    "pool_source": "current DexScreener lookup (historical pool may differ)",
                }

    missing = [mint for mint in mints if mint not in best]
    candles: dict[str, list[list[float]]] = {}
    last_request = 0.0
    for index, mint in enumerate(mints, start=1):
        info = best.get(mint)
        if not info:
            print(f"[{index}/{len(mints)}] No indexed pool found for {mint[:8]}…", flush=True)
            continue
        local = _read_saved_candles(db_path, str(info["pool"]))
        if local:
            candles[mint] = local
            print(f"[{index}/{len(mints)}] {info.get('symbol') or mint[:8]}: "
                  f"{len(local)} saved one-minute candles from the trade pool", flush=True)
            continue
        delay = GECKO_MIN_INTERVAL - (time.monotonic() - last_request)
        if delay > 0:
            time.sleep(delay)
        query = urlencode({"aggregate": 1, "limit": 1000, "currency": "usd", "token": "base"})
        endpoint = f"{GECKO_BASE}/networks/solana/pools/{info['pool']}/ohlcv/minute?{query}"
        try:
            payload = _get_json(endpoint)
            raw = payload.get("data", {}).get("attributes", {}).get("ohlcv_list", [])
            candles[mint] = sorted(
                [[float(value) for value in candle[:6]] for candle in raw if len(candle) >= 6],
                key=lambda row: row[0],
            )
            last_request = time.monotonic()
            print(
                f"[{index}/{len(mints)}] {info.get('symbol') or mint[:8]}: "
                f"{len(candles[mint])} one-minute candles, pool liquidity snapshot "
                f"${info['liquidity_usd']:,.0f}", flush=True,
            )
        except Exception as exc:  # Missing archives must not abort the other tokens.
            last_request = time.monotonic()
            print(f"[{index}/{len(mints)}] Candle fetch failed for {mint[:8]}…: {type(exc).__name__}", flush=True)
            candles[mint] = []

    result = {
        "mode": mode,
        "source": "GeckoTerminal public OHLCV + DexScreener pool lookup",
        "fetched_at": time.time(),
        "trades": trades,
        "pools": best,
        "missing_pool_mints": missing,
        "candles": candles,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")
    print(f"Saved read-only research data to {output}")
    return result


def pair_round_trips(trades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    queues: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
    pairs: list[dict[str, Any]] = []
    for trade in sorted(trades, key=lambda item: float(item["created_at"])):
        mint = str(trade.get("mint") or "")
        if trade.get("side") == "BUY":
            queues[mint].append(trade)
        elif trade.get("side") == "SELL" and queues[mint]:
            entry = queues[mint].popleft()
            cost = float(entry.get("amount_usd") or 0)
            if cost <= 0:
                continue
            exit_price = float(trade.get("price_usd") or 0)
            entry_price = float(entry.get("price_usd") or 0)
            pairs.append({
                "symbol": trade.get("symbol"),
                "mint": mint,
                "entry_at": float(entry["created_at"]),
                "exit_at": float(trade["created_at"]),
                "entry_price_mark": entry_price,
                "exit_price_mark": exit_price,
                "mark_return": exit_price / entry_price - 1 if entry_price > 0 else 0.0,
                # This is net recorded fill P&L, including actual live trading costs.
                "net_return": float(trade.get("pnl_usd") or 0) / cost,
                "net_pnl_usd": float(trade.get("pnl_usd") or 0),
                "exit_reason": str(trade.get("note") or ""),
            })
    return pairs


def entry_features(pair: dict[str, Any], candles: list[list[float]]) -> dict[str, float] | None:
    # A one-minute candle is usable only after it has closed; this avoids lookahead.
    completed = [candle for candle in candles if candle[0] + 60 <= pair["entry_at"]]
    if len(completed) < 16:
        return None
    recent_window = completed[-16:]
    if any(recent_window[index][0] - recent_window[index - 1][0] > 120
           for index in range(1, len(recent_window))):
        return None
    current = completed[-1][4]
    five_ago = completed[-6][4]
    fifteen_ago = completed[-16][4]
    one_ago = completed[-2][4]
    if min(current, five_ago, fifteen_ago, one_ago) <= 0:
        return None
    last = completed[-1]
    last_range = max(last[2] - last[3], 1e-15)
    close_location = (last[4] - last[3]) / last_range
    upper_wick = last[2] - max(last[1], last[4])
    recent_volume = sum(candle[5] for candle in completed[-5:])
    prior_volume = sum(candle[5] for candle in completed[-10:-5])
    return {
        "return_1m": current / one_ago - 1,
        "return_5m": current / five_ago - 1,
        "return_15m": current / fifteen_ago - 1,
        "last_close_location": close_location,
        "last_upper_wick": upper_wick / last_range,
        "volume_5m_ratio": recent_volume / prior_volume if prior_volume > 0 else 0.0,
        "trend_aligned": float(current > one_ago and current > five_ago and current > fifteen_ago),
    }


def report(payload: dict[str, Any]) -> None:
    mode = str(payload.get("mode") or "live")
    pairs = pair_round_trips(payload["trades"])
    candles = payload.get("candles") or {}
    sells = [trade for trade in payload["trades"] if trade.get("side") == "SELL"]
    by_reason: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trade in sells:
        by_reason[str(trade.get("note") or "unspecified")].append(trade)
    print(f"Recorded {mode} outcomes by exit reason:")
    for reason, rows in sorted(by_reason.items()):
        pnl = sum(float(row.get("pnl_usd") or 0) for row in rows)
        print(f"  {reason}: {len(rows)} exits, net ${pnl:+.2f}")

    enriched = []
    for pair in pairs:
        feature = entry_features(pair, candles.get(pair["mint"], []))
        if feature:
            enriched.append({**pair, **feature})

    pools = payload.get("pools") or {}
    trade_time_pools = sum(
        1 for mint in {pair["mint"] for pair in pairs}
        if (pools.get(mint) or {}).get("pool_source") == "trade-time snapshot"
    )
    print(f"Trade-time pool mapping: {trade_time_pools}/{len({pair['mint'] for pair in pairs})} tokens; "
          "older trades without a saved pair use a current-pool proxy.")

    print(f"Filled {mode} round trips: {len(pairs)}")
    print(f"Trips with pre-entry candle features: {len(enriched)}")
    print(f"Tokens without candle coverage: {len({p['mint'] for p in pairs} - {m for m, cs in candles.items() if cs})}")
    if not pairs:
        return

    def metrics(rows: list[dict[str, Any]]) -> tuple[int, float, float]:
        return len(rows), sum(p["net_pnl_usd"] for p in rows), sum(p["net_return"] > 0 for p in rows) / max(1, len(rows))

    base_count, base_net, base_win = metrics(pairs)
    print(f"Observed baseline: {base_count} trades, net ${base_net:+.2f}, win rate {base_win:.1%} (recorded fills)")
    if not enriched:
        return

    ordered = sorted(enriched, key=lambda row: row["entry_at"])
    split = max(1, int(len(ordered) * 0.65))
    training, holdout = ordered[:split], ordered[split:]
    print(f"Chronological split: {len(training)} calibration trades / {len(holdout)} later holdout trades")
    _, train_baseline, _ = metrics(training)
    _, holdout_baseline, _ = metrics(holdout)
    print(f"  unfiltered covered baseline: calibration ${train_baseline:+.2f}; holdout ${holdout_baseline:+.2f}")
    print("Fixed no-chase sensitivity (entry 5m momentum cap; skipped trades retain cash):")
    for cap in (0.10, 0.15, 0.20):
        kept_train = [p for p in training if p["return_5m"] <= cap]
        kept_hold = [p for p in holdout if p["return_5m"] <= cap]
        _, train_net, _ = metrics(kept_train)
        _, hold_net, _ = metrics(kept_hold)
        print(
            f"  cap {cap:.0%}: train {len(kept_train)}/{len(training)} trades, ${train_net:+.2f}; "
            f"holdout {len(kept_hold)}/{len(holdout)}, ${hold_net:+.2f}"
        )
    print("Fixed 15m overextension sensitivity (independent single-feature screen):")
    for cap in (0.30, 0.50, 0.75):
        kept_train = [p for p in training if p["return_15m"] <= cap]
        kept_hold = [p for p in holdout if p["return_15m"] <= cap]
        _, train_net, _ = metrics(kept_train)
        _, hold_net, _ = metrics(kept_hold)
        print(
            f"  cap {cap:.0%}: train {len(kept_train)}/{len(training)} trades, ${train_net:+.2f}; "
            f"holdout {len(kept_hold)}/{len(holdout)}, ${hold_net:+.2f}"
        )
    print("15m falling-trend sensitivity (entries below each floor are skipped):")
    for floor in (-0.10, -0.20, -0.30):
        kept_train = [p for p in training if p["return_15m"] >= floor]
        kept_hold = [p for p in holdout if p["return_15m"] >= floor]
        _, train_net, _ = metrics(kept_train)
        _, hold_net, _ = metrics(kept_hold)
        print(
            f"  floor {floor:+.0%}: train {len(kept_train)}/{len(training)} trades, ${train_net:+.2f}; "
            f"holdout {len(kept_hold)}/{len(holdout)}, ${hold_net:+.2f}"
        )
    print("Fixed sharp-selloff screen (skip if the last closed 1m candle fell at least 5%):")
    kept_train = [p for p in training if p["return_1m"] > -0.05]
    kept_hold = [p for p in holdout if p["return_1m"] > -0.05]
    _, train_net, _ = metrics(kept_train)
    _, hold_net, _ = metrics(kept_hold)
    print(
        f"  train {len(kept_train)}/{len(training)} trades, ${train_net:+.2f}; "
        f"holdout {len(kept_hold)}/{len(holdout)}, ${hold_net:+.2f}"
    )
    aligned_train = [p for p in training if p["trend_aligned"]]
    aligned_hold = [p for p in holdout if p["trend_aligned"]]
    _, aligned_train_net, _ = metrics(aligned_train)
    _, aligned_hold_net, _ = metrics(aligned_hold)
    print("Multi-timeframe confirmation cohort (1m/5m/15m closes all rising):")
    print(f"  train {len(aligned_train)}/{len(training)} trades, ${aligned_train_net:+.2f}; "
          f"holdout {len(aligned_hold)}/{len(holdout)}, ${aligned_hold_net:+.2f}")
    print("Per-entry outcomes and pre-entry candle features:")
    for pair in ordered:
        print(
            f"  {pair['symbol']}: 1m {pair['return_1m']:+.1%}, 5m {pair['return_5m']:+.1%}, "
            f"15m {pair['return_15m']:+.1%}, close-location {pair['last_close_location']:.0%}, "
            f"5m volume ratio {pair['volume_5m_ratio']:.2f}, "
            f"net {pair['net_return']:+.1%} (${pair['net_pnl_usd']:+.2f}), {pair['exit_reason']}"
        )
    print("Caution: this is a small same-session skip-only replay, not proof of profitability. "
          "The Conservative Momentum one-minute selloff guard is provisional; most older fills lack "
          "saved pool IDs, so these features may come from a proxy pool. New fills will record the exact pool.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/solana-pilot.sqlite3"))
    parser.add_argument("--data", type=Path, default=Path("/tmp/solana-pilot-live-history.json"))
    parser.add_argument("--mode", choices=("paper", "live"), default="live")
    parser.add_argument("--since", type=float, help="Only include fills at or after this Unix timestamp")
    parser.add_argument("--fetch", action="store_true", help="Fetch public pools/candles; read-only, no trades")
    args = parser.parse_args()
    try:
        if args.fetch or not args.data.exists():
            trades = load_trades(args.db, args.mode, since=args.since)
            payload = fetch_market_history(trades, args.data, args.mode, db_path=args.db)
        else:
            payload = json.loads(args.data.read_text(encoding="utf-8"))
        report(payload)
    except Exception as exc:
        print(f"Backtest failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
