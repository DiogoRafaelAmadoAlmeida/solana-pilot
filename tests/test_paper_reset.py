import asyncio

import httpx
import pytest

import trader.app as app_module
from trader.store import Store


def test_paper_reset_restores_balance_and_preserves_history(tmp_path, monkeypatch):
    store = Store(tmp_path / "paper-reset.sqlite3")
    store.set_settings({"mode": "paper", "paper_balance_usd": 9.61, "paper_start_balance_usd": 15.0})
    store.add_trade(mode="paper", side="SELL", symbol="TEST", mint="mint",
                    amount_usd=2.8, price_usd=0.9, pnl_usd=-0.2, status="filled",
                    note="stop loss", quote_currency="USD")
    monkeypatch.setattr(app_module, "store", store)
    monkeypatch.setattr(app_module.engine, "store", store)
    monkeypatch.setattr(app_module.engine, "active", False)

    async def run():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            return await client.post("/api/paper/reset", json={})

    response = asyncio.run(run())
    assert response.status_code == 200
    assert response.json() == {"balance_usd": 15.0, "session_pnl_usd": 0.0, "history_preserved": True}
    assert store.settings()["paper_balance_usd"] == 15.0
    assert len(store.trades()) == 1
    assert store.daily_realized("paper") == pytest.approx(-0.2)
    assert store.paper_session_realized() == pytest.approx(0.0)
    state = app_module.engine.state()
    reset_at = state["paper_performance_reset_at"]
    assert reset_at > store.trades()[0]["created_at"]
    assert state["session_realized_paper"] == pytest.approx(0.0)
    assert len(state["trades"]) == 1  # The reset baseline hides old performance stats, not history.

    store.add_trade(mode="paper", side="SELL", symbol="TEST", mint="mint",
                    amount_usd=3.5, price_usd=1.0, pnl_usd=0.5, status="filled",
                    note="take profit", quote_currency="USD")
    assert store.daily_realized("paper") == pytest.approx(0.3)
    assert store.paper_session_realized() == pytest.approx(0.5)


def test_paper_reset_requires_paused_paper_mode_and_no_open_positions(tmp_path, monkeypatch):
    store = Store(tmp_path / "paper-reset-guards.sqlite3")
    store.set_settings({"mode": "paper", "paper_balance_usd": 9.61})
    monkeypatch.setattr(app_module, "store", store)
    monkeypatch.setattr(app_module.engine, "store", store)
    monkeypatch.setattr(app_module.engine, "active", False)

    async def request_reset():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            return await client.post("/api/paper/reset", json={})

    app_module.engine.active = True
    active_response = asyncio.run(request_reset())
    assert active_response.status_code == 409
    app_module.engine.active = False

    store.save_position({"mint": "mint", "mode": "paper", "symbol": "TEST"})
    position_response = asyncio.run(request_reset())
    assert position_response.status_code == 409
    assert store.settings()["paper_balance_usd"] == 9.61

    store.delete_position("mint")
    store.set_settings({"mode": "live"})
    live_response = asyncio.run(request_reset())
    assert live_response.status_code == 409
    assert store.settings()["paper_balance_usd"] == 9.61
