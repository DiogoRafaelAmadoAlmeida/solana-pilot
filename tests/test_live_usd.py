import asyncio

import pytest
from solders.keypair import Keypair

from trader.engine import LAMPORTS, TradingEngine
from trader.security import WalletState
from trader.store import Store


class FakeDiscovery:
    def __init__(self):
        self.price = 100.0

    async def sol_price_usd(self):
        return self.price


class FakeChain:
    def __init__(self, balance_sol=0.15):
        self.balance_sol = balance_sol

    async def token_decimals(self, _mint):
        return 6

    async def sol_balance(self, _address):
        return self.balance_sol


class FakeJupiter:
    def __init__(self):
        self.calls = []
        self.minimum_outputs = []
        self.output = 1_500_000
        self.api_key = ""

    async def swap(self, _keypair, input_mint, output_mint, amount_atomic, *,
                   minimum_output_atomic=None, verify_reverse_route=False):
        self.calls.append((input_mint, output_mint, amount_atomic))
        self.minimum_outputs.append(minimum_output_atomic)
        if input_mint == "So11111111111111111111111111111111111111112":
            assert verify_reverse_route is True
        return {
            "totalInputAmount": str(amount_atomic),
            "totalOutputAmount": str(self.output),
            "signature": "signature",
        }


def test_live_order_size_and_accounting_are_usd_with_sol_equivalents(tmp_path):
    store = Store(tmp_path / "live-usd.sqlite3")
    wallet = WalletState(keypair=Keypair(), pubkey=None)
    discovery = FakeDiscovery()
    jupiter = FakeJupiter()
    engine = TradingEngine(store, FakeChain(), discovery, jupiter, wallet)
    mint = "ExampleTokenAddress11111111111111111111111"
    engine.markets = [{
        "mint": mint, "symbol": "TEST", "name": "Test Token", "price_usd": 2.0,
        "freeze_authority": False, "authority_check_unavailable": False,
    }]
    engine.set_mode("live")

    async def run():
        bought = await engine.buy(mint, size_usd=3.0)
        position = store.positions()[0]
        assert jupiter.calls[0][2] == int(0.03 * LAMPORTS)
        assert position["invested_usd"] == 3.0
        assert position["invested_sol"] == 0.03
        assert position["amount_tokens"] == 1.5
        assert position["entry_price_usd"] == 2.0
        assert position["entry_price_basis_source"] == "Jupiter executed amounts"
        position["current_price_usd"] = 2.2
        store.save_position(position)
        marked = engine.state(sol_price_usd=100.0)["positions"][0]
        assert round(marked["pnl_usd"], 2) == 0.3
        discovery.price = 110.0
        jupiter.output = 32_000_000
        sold = await engine.sell(mint, reason="take profit")
        return bought, sold

    bought, sold = asyncio.run(run())
    assert bought["position"]["invested_usd"] == 3.0
    assert sold["proceeds_usd"] == pytest.approx(3.52)
    assert sold["pnl_usd"] == pytest.approx(0.52)
    assert sold["pnl_sol"] == pytest.approx(0.002)
    assert jupiter.minimum_outputs[1] == 29_454_546
    trade = store.trades(1)[0]
    assert trade["quote_currency"] == "USD"
    assert trade["sol_price_usd"] == 110.0
    assert store.daily_realized("live", 110.0) == pytest.approx(0.52)


def test_live_order_refuses_missing_sol_usd_price(tmp_path):
    store = Store(tmp_path / "no-price.sqlite3")
    wallet = WalletState(keypair=Keypair())
    discovery = FakeDiscovery()
    discovery.price = 0.0
    jupiter = FakeJupiter()
    engine = TradingEngine(store, FakeChain(), discovery, jupiter, wallet)
    mint = "ExampleTokenAddress11111111111111111111111"
    engine.markets = [{
        "mint": mint, "symbol": "TEST", "name": "Test Token", "price_usd": 2.0,
        "freeze_authority": False, "authority_check_unavailable": False,
    }]
    engine.set_mode("live")

    async def run():
        with pytest.raises(RuntimeError, match="SOL/USD"):
            await engine.buy(mint, size_usd=20.0)

    asyncio.run(run())
    assert jupiter.calls == []


def test_live_order_preserves_the_fee_reserve(tmp_path):
    store = Store(tmp_path / "reserve.sqlite3")
    wallet = WalletState(keypair=Keypair())
    discovery = FakeDiscovery()
    jupiter = FakeJupiter()
    engine = TradingEngine(store, FakeChain(balance_sol=0.04), discovery, jupiter, wallet)
    mint = "ExampleTokenAddress11111111111111111111111"
    engine.markets = [{
        "mint": mint, "symbol": "TEST", "name": "Test Token", "price_usd": 2.0,
        "freeze_authority": False, "authority_check_unavailable": False,
    }]
    engine.set_mode("live")

    async def run():
        with pytest.raises(ValueError, match="fees and account setup"):
            await engine.buy(mint, size_usd=3.0)

    asyncio.run(run())
    assert jupiter.calls == []
