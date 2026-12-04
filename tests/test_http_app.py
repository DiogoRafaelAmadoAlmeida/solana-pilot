import asyncio

import httpx

from trader.app import app, store


def test_local_dashboard_routes_and_live_mode_gate():
    initial_mode = store.settings()["mode"]

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            page = await client.get("/")
            health = await client.get("/api/health")
            css = await client.get("/assets/app.css")
            state = await client.get("/api/state")
            live_mode = await client.post("/api/mode", json={"mode": "live"})
            cross_site = await client.post(
                "/api/bot/start", json={}, headers={"origin": "https://attacker.example"}
            )
        assert page.status_code == 200 and "Fresh opportunities" in page.text
        assert 'id="paper-reset"' in page.text
        assert 'id="strategy-preset"' in page.text
        assert health.status_code == 200 and health.json()["ok"] is True
        assert css.status_code == 200 and "--mint" in css.text
        assert state.status_code == 200 and state.json()["mode"] == initial_mode
        assert live_mode.status_code == 400
        assert cross_site.status_code == 403

    asyncio.run(run())
