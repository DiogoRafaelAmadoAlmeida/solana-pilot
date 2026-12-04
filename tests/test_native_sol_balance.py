import asyncio

import trader.app as app_module
from solders.keypair import Keypair

from trader.integrations import SolanaData
from trader.security import WalletState


class FakeRpcResponse:
    def __init__(self, lamports):
        self.lamports = lamports

    def raise_for_status(self):
        pass

    def json(self):
        return {"jsonrpc": "2.0", "result": {"context": {"slot": 42}, "value": self.lamports}}


class FakeRpcClient:
    def __init__(self, lamports):
        self.lamports = lamports
        self.request = None

    async def post(self, url, *, json, timeout):
        self.request = {"url": url, "body": json, "timeout": timeout}
        return FakeRpcResponse(self.lamports)


def test_native_balance_uses_getbalance_lamports_and_converts_to_sol():
    client = FakeRpcClient(172_800_000)
    chain = SolanaData(client, "https://api.mainnet-beta.solana.com")

    lamports = asyncio.run(chain.sol_balance_lamports("wallet-public-address"))
    sol = asyncio.run(chain.sol_balance("wallet-public-address"))

    assert client.request["body"]["method"] == "getBalance"
    assert client.request["body"]["params"][0] == "wallet-public-address"
    assert lamports == 172_800_000
    assert sol == 0.1728


def test_wallet_usd_value_is_local_sol_conversion(monkeypatch):
    class FakeEngine:
        def state(self):
            return {"wallet": {}, "sol_price_usd": 100.0}

    class FakeChain:
        rpc_url = "https://api.mainnet-beta.solana.com"

        async def sol_balance_lamports(self, _address):
            return 172_800_000

    keypair = Keypair()
    monkeypatch.setattr(app_module, "engine", FakeEngine())
    monkeypatch.setattr(app_module, "chain", FakeChain())
    monkeypatch.setattr(app_module, "wallet", WalletState(keypair=keypair, pubkey=str(keypair.pubkey())))
    monkeypatch.setattr(app_module, "wallet_balance_cache", {
        "at": 0.0, "lamports": None, "error": None, "address": None,
    })

    body = asyncio.run(app_module.state())

    assert body["wallet"]["balance_lamports"] == 172_800_000
    assert body["wallet"]["balance_sol"] == 0.1728
    assert body["wallet"]["balance_usd"] == 17.28
    assert body["wallet"]["balance_status"] == "ready"


def test_balance_lookup_error_is_not_reported_as_zero(monkeypatch):
    class FakeEngine:
        def state(self):
            return {"wallet": {}, "sol_price_usd": 100.0}

    class FakeChain:
        rpc_url = "https://api.mainnet-beta.solana.com"

        async def sol_balance_lamports(self, _address):
            raise RuntimeError("RPC unavailable")

    keypair = Keypair()
    monkeypatch.setattr(app_module, "engine", FakeEngine())
    monkeypatch.setattr(app_module, "chain", FakeChain())
    monkeypatch.setattr(app_module, "wallet", WalletState(keypair=keypair, pubkey=str(keypair.pubkey())))
    monkeypatch.setattr(app_module, "wallet_balance_cache", {
        "at": 0.0, "lamports": None, "error": None, "address": None,
    })

    body = asyncio.run(app_module.state())

    assert body["wallet"]["balance_sol"] is None
    assert body["wallet"]["balance_usd"] is None
    assert body["wallet"]["balance_status"] == "error"
    assert "SOL balance" in body["wallet"]["balance_error"]
