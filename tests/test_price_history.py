import asyncio
import time

import pytest

from trader.integrations import Discovery
from trader.store import Store


def test_discovery_derives_15m_change_from_local_samples_only():
    discovery = Discovery(client=None, chain=None)
    market = {"mint": "mint", "pair_address": "pool", "price_usd": 1.0}
    discovery._attach_15m_change([market], now=1_000.0)
    assert "change_15m_pct" not in market

    updated = {"mint": "mint", "pair_address": "pool", "price_usd": 0.85}
    discovery._attach_15m_change([updated], now=1_900.0)
    assert updated["change_15m_pct"] == pytest.approx(-15.0)


def test_discovery_does_not_assign_15m_change_to_a_new_mint():
    discovery = Discovery(client=None, chain=None)
    market = {"mint": "new-mint", "pair_address": "pool", "price_usd": 2.0}

    discovery._attach_15m_change([market], now=10_000.0)

    assert "change_15m_pct" not in market


def test_discovery_resets_history_when_selected_pool_changes():
    discovery = Discovery(client=None, chain=None)
    discovery._attach_15m_change(
        [{"mint": "mint", "pair_address": "pool-a", "price_usd": 1.0}], now=1_000.0
    )
    changed_pool = {"mint": "mint", "pair_address": "pool-b", "price_usd": 0.5}

    discovery._attach_15m_change([changed_pool], now=1_900.0)

    assert "change_15m_pct" not in changed_pool


def test_position_price_uses_highest_liquidity_pool_not_highest_price():
    discovery = Discovery(client=None, chain=None)
    mint = "mint"
    pairs = [
        {
            "baseToken": {"address": mint},
            "priceUsd": "1.20",
            "liquidity": {"usd": "500"},
        },
        {
            "baseToken": {"address": mint},
            "priceUsd": "1.00",
            "liquidity": {"usd": "12000"},
        },
    ]

    async def fake_json(_path, *, params=None):
        return pairs

    discovery._json = fake_json
    result = asyncio.run(discovery.prices([mint]))

    assert result == {mint: 1.0}


def test_discovery_captures_candles_once_per_pool_refresh_window(tmp_path):
    discovery = Discovery(client=None, chain=None)
    store = Store(tmp_path / "state.sqlite3")
    calls = []

    async def fake_pool_ohlcv(pool):
        calls.append(pool)
        now = int(time.time()) // 60 * 60
        return [
            {"opened_at": now - 60 * (16 - i), "open": 1 + i / 1000,
             "high": 1.01 + i / 1000, "low": 0.99 + i / 1000,
             "close": 1 + (i + 0.5) / 1000, "volume_usd": 100}
            for i in range(16)
        ]

    discovery._pool_ohlcv = fake_pool_ohlcv
    market = {"mint": "mint", "pair_address": "pool", "signal": {"score": 75}}

    first = asyncio.run(discovery.capture_candles([market], store))
    second = asyncio.run(discovery.capture_candles([market], store))

    assert first == {"requests": 1, "bars": 16, "errors": 0}
    assert second == {"requests": 0, "bars": 0, "errors": 0}
    assert calls == ["pool"]
    assert len(store.candle_history("pool")) == 16
    assert market["candle_features"]["bars_available"] == 16


def test_geckoterminal_ohlcv_request_is_parsed_and_validated():
    calls = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": {"attributes": {"ohlcv_list": [
                [1_800_000_000, 1.0, 2.0, 0.5, 1.5, 20.0],
                [1_800_000_060, 2.0, 1.0, 0.5, 0.8, 10.0],
            ]}}}

    class FakeClient:
        async def get(self, url, **kwargs):
            calls.append((url, kwargs))
            return FakeResponse()

    discovery = Discovery(client=FakeClient(), chain=None)
    discovery._last_candle_request = time.monotonic() - 8
    result = asyncio.run(discovery._pool_ohlcv("pool/address"))

    assert len(calls) == 1
    url, kwargs = calls[0]
    assert url.endswith("/networks/solana/pools/pool%2Faddress/ohlcv/minute")
    assert kwargs["params"] == {"aggregate": 1, "limit": 60, "currency": "usd", "token": "base"}
    assert kwargs["headers"]["Accept"] == "application/json;version=20230203"
    assert result == [{
        "opened_at": 1_800_000_000, "open": 1.0, "high": 2.0,
        "low": 0.5, "close": 1.5, "volume_usd": 20.0,
    }]
