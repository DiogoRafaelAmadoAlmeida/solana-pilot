from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from solders.keypair import Keypair


AAD = b"solana-pilot-wallet-v1"


def parse_wallet_secret(
    secret: str,
    kind: str,
    mnemonic_passphrase: str = "",
    account_index: int = 0,
    derivation: str = "bip44_change",
) -> Keypair:
    value = secret.strip()
    if kind == "mnemonic":
        from bip_utils import Bip39SeedGenerator, Bip44, Bip44Changes, Bip44Coins

        if not 0 <= account_index <= 20:
            raise ValueError("Solana account index must be between 0 and 20.")
        if derivation not in {"bip44_change", "bip44"}:
            raise ValueError("Choose a supported Solana seed phrase derivation path.")
        seed = Bip39SeedGenerator(value).Generate(mnemonic_passphrase)
        root = Bip44.FromSeed(seed, Bip44Coins.SOLANA)
        account = root.Purpose().Coin().Account(account_index)
        child = account.Change(Bip44Changes.CHAIN_EXT) if derivation == "bip44_change" else account
        return Keypair.from_seed(child.PrivateKey().Raw().ToBytes())
    if kind != "private_key":
        raise ValueError("Choose a seed phrase or a private key.")
    try:
        if value.startswith("["):
            raw = bytes(json.loads(value))
        else:
            try:
                return Keypair.from_base58_string(value)
            except Exception:
                import base58
                raw = base58.b58decode(value)
    except Exception as exc:
        raise ValueError("Private key must be a base58 key or a JSON array of bytes.") from exc
    if len(raw) == 32:
        return Keypair.from_seed(raw)
    if len(raw) == 64:
        return Keypair.from_bytes(raw)
    raise ValueError("Private key must decode to 32 seed bytes or 64 keypair bytes.")


def encrypt_keypair(keypair: Keypair, password: str) -> tuple[bytes, bytes, bytes]:
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    key = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**15, r=8, p=1,
                         maxmem=128 * 1024 * 1024, dklen=32)
    ciphertext = AESGCM(key).encrypt(nonce, bytes(keypair), AAD)
    return salt, nonce, ciphertext


def decrypt_keypair(record: dict, password: str) -> Keypair:
    key = hashlib.scrypt(password.encode("utf-8"), salt=record["salt"], n=2**15, r=8, p=1,
                         maxmem=128 * 1024 * 1024, dklen=32)
    raw = AESGCM(key).decrypt(record["nonce"], record["ciphertext"], AAD)
    keypair = Keypair.from_bytes(raw)
    if str(keypair.pubkey()) != record["pubkey"]:
        raise ValueError("Wallet integrity check failed.")
    return keypair


@dataclass
class WalletState:
    keypair: Keypair | None = None
    pubkey: str | None = None

    @property
    def unlocked(self) -> bool:
        return self.keypair is not None

