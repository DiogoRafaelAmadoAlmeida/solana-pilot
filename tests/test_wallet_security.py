from solders.keypair import Keypair
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.message import MessageV0, to_bytes_versioned
from solders.pubkey import Pubkey
from solders.signature import Signature
from solders.transaction import VersionedTransaction

from trader.integrations import sign_versioned_transaction
from trader.security import decrypt_keypair, encrypt_keypair, parse_wallet_secret


def test_encrypted_wallet_round_trip_and_password_check():
    original = Keypair()
    salt, nonce, ciphertext = encrypt_keypair(original, "correct horse battery")
    record = {"pubkey": str(original.pubkey()), "salt": salt, "nonce": nonce, "ciphertext": ciphertext}
    restored = decrypt_keypair(record, "correct horse battery")
    assert str(restored.pubkey()) == str(original.pubkey())
    try:
        decrypt_keypair(record, "wrong password")
    except Exception:
        pass
    else:
        raise AssertionError("A wrong vault password must not decrypt the wallet.")


def test_private_key_json_byte_array_import():
    original = Keypair()
    imported = parse_wallet_secret(str(list(bytes(original))), "private_key")
    assert str(imported.pubkey()) == str(original.pubkey())


def test_mnemonic_import_supports_phantom_and_legacy_bip44_paths():
    phrase = "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about"
    phantom = parse_wallet_secret(phrase, "mnemonic", derivation="bip44_change")
    legacy = parse_wallet_secret(phrase, "mnemonic", derivation="bip44")
    next_account = parse_wallet_secret(phrase, "mnemonic", account_index=1, derivation="bip44_change")

    assert str(phantom.pubkey()) != str(legacy.pubkey())
    assert str(phantom.pubkey()) != str(next_account.pubkey())


def test_partial_signing_preserves_other_signature_slots():
    wallet = Keypair()
    other = Keypair()
    program = Pubkey.new_unique()
    instruction = Instruction(program, b"payload", [
        AccountMeta(wallet.pubkey(), True, True),
        AccountMeta(other.pubkey(), True, False),
    ])
    message = MessageV0.try_compile(wallet.pubkey(), [instruction], [], Hash.new_unique())
    complete = VersionedTransaction(message, [wallet, other])
    signatures = list(complete.signatures)
    original_other_signature = signatures[1]
    signatures[0] = Signature.default()
    partial = VersionedTransaction.populate(message, signatures)

    signed = sign_versioned_transaction(partial, wallet)

    assert signed.signatures[1] == original_other_signature
    canonical_message = to_bytes_versioned(message)
    assert signed.signatures[0].verify(wallet.pubkey(), canonical_message)
    assert not signed.signatures[0].verify(wallet.pubkey(), bytes(message))


def test_partial_signing_finds_wallet_at_nonzero_signer_index():
    wallet = Keypair()
    payer = Keypair()
    instruction = Instruction(Pubkey.new_unique(), b"payload", [
        AccountMeta(payer.pubkey(), True, True),
        AccountMeta(wallet.pubkey(), True, False),
    ])
    message = MessageV0.try_compile(payer.pubkey(), [instruction], [], Hash.new_unique())
    complete = VersionedTransaction(message, [payer, wallet])
    signatures = list(complete.signatures)
    payer_signature = signatures[0]
    signatures[1] = Signature.default()
    partial = VersionedTransaction.populate(message, signatures)

    signed = sign_versioned_transaction(partial, wallet)

    assert signed.signatures[0] == payer_signature
    assert signed.signatures[1].verify(wallet.pubkey(), to_bytes_versioned(message))
