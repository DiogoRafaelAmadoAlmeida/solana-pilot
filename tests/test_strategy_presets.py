import asyncio
import time

import httpx

import trader.app as app_module
from trader.store import DEFAULTS, Store
from trader.strategy import STRATEGY_PRESETS, score_candidate


def _request_preset(preset):
    async def run():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            return await client.post("/api/strategy/preset", json={"preset": preset})

    return asyncio.run(run())


def test_strategy_preset_updates_guardrails_without_changing_account_risk(tmp_path, monkeypatch):
    store = Store(tmp_path / "strategy-preset.sqlite3")
    store.set_settings({
        "mode": "paper",
        "paper_trade_size_usd": 3.0,
        "live_trade_size_usd": 3.0,
        "max_daily_loss_usd": 5.0,
        "max_daily_loss_live_usd": 5.0,
        "paper_balance_usd": 9.61,
    })
    monkeypatch.setattr(app_module, "store", store)
    monkeypatch.setattr(app_module.engine, "store", store)
    monkeypatch.setattr(app_module.engine, "active", False)

    response = _request_preset("conservative_momentum")

    assert response.status_code == 200
    config = store.settings()
    assert config["strategy_preset"] == "conservative_momentum"
    assert {key: config[key] for key in STRATEGY_PRESETS["conservative_momentum"]} == STRATEGY_PRESETS["conservative_momentum"]
    assert config["paper_trade_size_usd"] == 3.0
    assert config["live_trade_size_usd"] == 3.0
    assert config["max_daily_loss_usd"] == 5.0
    assert config["max_daily_loss_live_usd"] == 5.0
    assert config["paper_balance_usd"] == 9.61


def test_strategy_preset_requires_paused_engine_and_no_positions(tmp_path, monkeypatch):
    store = Store(tmp_path / "strategy-preset-guards.sqlite3")
    store.set_settings({"strategy_preset": "fast_momentum"})
    monkeypatch.setattr(app_module, "store", store)
    monkeypatch.setattr(app_module.engine, "store", store)
    monkeypatch.setattr(app_module.engine, "active", True)

    active_response = _request_preset("conservative_momentum")
    assert active_response.status_code == 409
    assert store.settings()["strategy_preset"] == "fast_momentum"

    monkeypatch.setattr(app_module.engine, "active", False)
    store.save_position({"mint": "test-mint", "mode": "paper", "symbol": "TEST"})
    position_response = _request_preset("conservative_momentum")
    assert position_response.status_code == 409
    assert store.settings()["strategy_preset"] == "fast_momentum"


def test_conservative_preset_requires_positive_local_trend_and_stronger_flow():
    token = {
        "price_usd": 1.0,
        "liquidity_usd": 12_000,
        "volume_5m_usd": 3_000,
        "buys_5m": 7,
        "sells_5m": 10,
        "change_5m_pct": 2,
        "change_15m_pct": 1,
        "pair_created_at": time.time() - 90,
        "mint_authority": False,
        "freeze_authority": False,
    }
    config = {**DEFAULTS, **STRATEGY_PRESETS["conservative_momentum"]}

    weak_flow = score_candidate(token, config)
    assert not weak_flow["eligible"]
    assert "buy flow is too weak" in weak_flow["reasons"]

    token["buys_5m"] = 10
    assert score_candidate(token, config)["eligible"]

    token["change_15m_pct"] = -0.01
    falling_trend = score_candidate(token, config)
    assert not falling_trend["eligible"]
    assert "15m trend is below the selected preset" in falling_trend["reasons"]

    token.pop("change_15m_pct")
    missing_trend = score_candidate(token, config)
    assert not missing_trend["eligible"]
    assert "waiting for 15m trend confirmation" in missing_trend["reasons"]


def test_conservative_preset_skips_parabolic_five_minute_moves():
    config = {**DEFAULTS, **STRATEGY_PRESETS["conservative_momentum"]}
    config["strategy_preset"] = "conservative_momentum"
    token = {
        "price_usd": 1.0,
        "liquidity_usd": 12_000,
        "volume_5m_usd": 3_000,
        "buys_5m": 20,
        "sells_5m": 10,
        "change_15m_pct": 3,
        "pair_created_at": time.time() - 90,
        "mint_authority": False,
        "freeze_authority": False,
        "candle_features": {
            "bars_available": 16,
            "candle_age_seconds": 30,
            "return_1m_pct": 1,
            "return_5m_pct": 2,
            "return_15m_pct": 3,
            "volume_5m_ratio": 1.5,
            "trend_aligned": True,
        },
    }

    at_limit = score_candidate({**token, "change_5m_pct": 25}, config)
    over_limit = score_candidate({**token, "change_5m_pct": 25.01}, config)

    assert at_limit["eligible"]
    assert not over_limit["eligible"]
    assert "5m move exceeds the Conservative Momentum chase limit" in over_limit["reasons"]
