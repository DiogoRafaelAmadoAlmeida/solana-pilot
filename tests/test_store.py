import sqlite3
import time

import trader.store as store_module
from trader.store import Store


def test_uncertain_buy_is_tracked_per_mode(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    store.add_trade(mode="live", side="BUY", symbol="TEST", mint="mint",
                    amount_sol=0.1, price_usd=1, status="uncertain")
    assert store.has_uncertain_buy("mint", "live")
    assert not store.has_uncertain_buy("mint", "paper")
    assert not store.has_uncertain_buy("another-mint", "live")


def test_trade_market_context_is_additive_and_readable(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    trade_id = store.add_trade(
        mode="paper", side="BUY", symbol="TEST", mint="mint", price_usd=1,
        pair_address="pool-address", market_context={"change_15m_pct": 2.5},
    )

    saved = next(row for row in store.trades() if row["id"] == trade_id)
    assert saved["pair_address"] == "pool-address"
    assert saved["market_context"] == '{"change_15m_pct":2.5}'


def test_schema_migration_preserves_existing_trade_rows(tmp_path):
    path = tmp_path / "state.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE trades (id TEXT PRIMARY KEY, created_at REAL NOT NULL, mode TEXT NOT NULL, "
            "side TEXT NOT NULL, symbol TEXT NOT NULL, mint TEXT NOT NULL, amount_sol REAL NOT NULL, "
            "price_usd REAL NOT NULL, pnl_sol REAL NOT NULL DEFAULT 0, signature TEXT, status TEXT NOT NULL, "
            "note TEXT NOT NULL DEFAULT '', amount_usd REAL NOT NULL DEFAULT 0, "
            "pnl_usd REAL NOT NULL DEFAULT 0, quote_currency TEXT NOT NULL DEFAULT 'USD', "
            "sol_price_usd REAL NOT NULL DEFAULT 0)"
        )
        db.execute(
            "INSERT INTO trades(id, created_at, mode, side, symbol, mint, amount_sol, price_usd, "
            "pnl_usd, status, note, amount_usd, quote_currency) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("existing", 1234.5, "paper", "SELL", "OLD", "old-mint", 0, 1.25,
             0.42, "filled", "take profit", 3.42, "USD"),
        )

    store = Store(path)
    saved = store.trades()[0]

    assert saved["id"] == "existing"
    assert saved["created_at"] == 1234.5
    assert saved["pnl_usd"] == 0.42
    assert saved["note"] == "take profit"
    assert saved["pair_address"] is None
    assert saved["market_context"] == "{}"


def test_candles_are_upserted_and_queryable_in_time_order(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    now = int(time.time())
    store.save_candles("pool", [
        {"opened_at": now, "open": 2, "high": 3, "low": 1.5, "close": 2.5, "volume_usd": 12},
        {"opened_at": now - 60, "open": 1, "high": 2, "low": 0.8, "close": 2, "volume_usd": 8},
    ])
    store.save_candles("pool", [
        {"opened_at": now, "open": 2, "high": 4, "low": 1.5, "close": 3.5, "volume_usd": 20},
    ])

    history = store.candle_history("pool")
    assert [row["opened_at"] for row in history] == [now - 60, now]
    assert history[-1]["close"] == 3.5
    assert history[-1]["volume_usd"] == 20
    assert store.candle_storage_stats()["bars"] == 2

    recent = store.candle_history("pool", limit=1)
    assert [row["opened_at"] for row in recent] == [now]


def test_candle_validation_ignores_invalid_ohlc(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    now = int(time.time())
    written = store.save_candles("pool", [
        {"opened_at": now - 60, "open": 2, "high": 1, "low": 0.8, "close": 2, "volume_usd": 8},
        {"opened_at": now, "open": 1, "high": 2, "low": 0.8, "close": 1.5, "volume_usd": 8},
    ])

    assert written == 1
    assert [row["opened_at"] for row in store.candle_history("pool")] == [now]


def test_candle_history_obeys_row_cap_and_sub_gigabyte_footprint_guard(tmp_path, monkeypatch):
    store = Store(tmp_path / "state.sqlite3")
    now = int(time.time())
    monkeypatch.setattr(store_module, "CANDLE_MAX_ROWS", 2)
    store.save_candles("pool", [
        {"opened_at": now - 120, "open": 1, "high": 1.2, "low": 0.9, "close": 1.1, "volume_usd": 1},
        {"opened_at": now - 60, "open": 1, "high": 1.2, "low": 0.9, "close": 1.1, "volume_usd": 1},
        {"opened_at": now, "open": 1, "high": 1.2, "low": 0.9, "close": 1.1, "volume_usd": 1},
    ])

    stats = store.candle_storage_stats()
    assert stats["bars"] == 2
    assert stats["footprint_limit_bytes"] < 1024 ** 3
    assert stats["retention_days"] == 90


def test_candle_compaction_keeps_recent_rows_and_reclaims_space(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    now = int(time.time())
    store.save_candles("pool", [
        {"opened_at": now - 120, "open": 1, "high": 1.2, "low": 0.9, "close": 1.1, "volume_usd": 1},
        {"opened_at": now - 60, "open": 1, "high": 1.2, "low": 0.9, "close": 1.1, "volume_usd": 1},
        {"opened_at": now, "open": 1, "high": 1.2, "low": 0.9, "close": 1.1, "volume_usd": 1},
    ])

    store._compact_candle_storage()

    assert [row["opened_at"] for row in store.candle_history("pool")] == [now - 60, now]
