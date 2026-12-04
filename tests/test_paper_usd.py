import asyncio

from trader.engine import TradingEngine
from trader.security import WalletState
from trader.store import Store


def test_paper_ledger_uses_a_fifteen_dollar_bankroll(tmp_path):
    store = Store(tmp_path / "paper.sqlite3")
    engine = TradingEngine(store, data=None, discovery=None, jupiter=None, wallet=WalletState())
    engine.markets = [{
        "mint": "ExampleTokenAddress11111111111111111111111",
        "symbol": "TEST",
        "name": "Test Token",
        "price_usd": 2.0,
        "liquidity_usd": 15_000.0,
        "freeze_authority": False,
    }]

    async def run():
        await engine.buy(engine.markets[0]["mint"], size_usd=3.0)
        balance_after_entry = store.settings()["paper_balance_usd"]
        position = store.positions()[0]
        position["current_price_usd"] = 2.2
        store.save_position(position)
        result = await engine.sell(position["mint"], reason="test")
        balance_after_exit = store.settings()["paper_balance_usd"]
        return result, balance_after_entry, balance_after_exit

    result, balance_after_entry, balance_after_exit = asyncio.run(run())
    assert balance_after_entry == 12.0
    assert round(balance_after_exit, 2) == 15.28
    assert round(result["pnl_usd"], 2) == 0.28
    trade = store.trades(1)[0]
    assert trade["quote_currency"] == "USD"
    assert round(trade["amount_usd"], 2) == 3.28
    assert round(store.daily_realized("paper"), 2) == 0.28
