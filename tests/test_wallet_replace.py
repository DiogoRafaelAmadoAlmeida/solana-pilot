import asyncio
import json

import pytest
from fastapi import HTTPException
from solders.keypair import Keypair

import trader.app as app_module
from trader.security import WalletState, encrypt_keypair
from trader.store import Store


class FakeEngine:
    def __init__(self):
        self.stops = 0

    def stop(self):
        self.stops += 1


def install_temp_wallet_state(monkeypatch, tmp_path):
    store = Store(tmp_path / "wallet.sqlite3")
    engine = FakeEngine()
    wallet = WalletState()
    monkeypatch.setattr(app_module, "store", store)
    monkeypatch.setattr(app_module, "engine", engine)
    monkeypatch.setattr(app_module, "wallet", wallet)
    monkeypatch.setattr(app_module, "wallet_balance_cache", {"at": 0.0, "value": None})
    return store, engine, wallet


def test_import_replaces_existing_wallet_and_pauses_live_mode(monkeypatch, tmp_path):
    store, engine, wallet = install_temp_wallet_state(monkeypatch, tmp_path)
    old_key = Keypair()
    salt, nonce, ciphertext = encrypt_keypair(old_key, "old vault password")
    store.save_wallet(str(old_key.pubkey()), salt, nonce, ciphertext)
    store.set_settings({"mode": "live"})
    new_key = Keypair()
    body = app_module.WalletImport(
        kind="private_key", secret=json.dumps(list(bytes(new_key))), password="new vault password"
    )

    result = asyncio.run(app_module.import_wallet(body))

    assert result["address"] == str(new_key.pubkey())
    assert wallet.pubkey == str(new_key.pubkey())
    assert engine.stops == 1
    assert store.settings()["mode"] == "paper"
    assert store.wallet_record()["pubkey"] == str(new_key.pubkey())


def test_wallet_cannot_be_replaced_with_live_positions(monkeypatch, tmp_path):
    store, engine, _wallet = install_temp_wallet_state(monkeypatch, tmp_path)
    old_key = Keypair()
    salt, nonce, ciphertext = encrypt_keypair(old_key, "old vault password")
    store.save_wallet(str(old_key.pubkey()), salt, nonce, ciphertext)
    store.save_position({"mint": "LiveTokenMint111111111111111111111111111", "mode": "live"})
    new_key = Keypair()
    body = app_module.WalletImport(
        kind="private_key", secret=json.dumps(list(bytes(new_key))), password="new vault password"
    )

    async def run():
        with pytest.raises(HTTPException) as error:
            await app_module.import_wallet(body)
        assert error.value.status_code == 409

    asyncio.run(run())
    assert engine.stops == 0
    assert store.wallet_record()["pubkey"] == str(old_key.pubkey())
