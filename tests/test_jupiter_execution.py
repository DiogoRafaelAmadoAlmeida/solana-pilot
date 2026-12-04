import asyncio
import base64

import httpx
import pytest
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.message import MessageV0, to_bytes_versioned
from solders.signature import Signature
from solders.transaction import VersionedTransaction
from solders.keypair import Keypair

from trader.integrations import JUP_BASE, Jupiter


class MockResponse:
    def __init__(self, body, status_code=200, method="GET", url=f"{JUP_BASE}/order"):
        self.body = body
        self.status_code = status_code
        self.request = httpx.Request(method, url)

    def json(self):
        return self.body

    def raise_for_status(self):
        httpx.Response(
            self.status_code,
            json=self.body,
            request=self.request,
        ).raise_for_status()


class MockJupiterClient:
    def __init__(self, order_response, execute_response):
        self.order_responses = order_response if isinstance(order_response, list) else [order_response]
        self.execute_response = execute_response
        self.get_calls = []
        self.post_calls = []

    async def get(self, url, *, params, headers, timeout):
        self.get_calls.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
        return self.order_responses.pop(0)

    async def post(self, url, *, json, headers, timeout):
        self.post_calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return self.execute_response


def _unsigned_order_transaction(wallet):
    instruction = Instruction(
        Keypair().pubkey(),
        b"mock-only instruction; never submitted to Solana",
        [AccountMeta(wallet.pubkey(), True, True)],
    )
    message = MessageV0.try_compile(wallet.pubkey(), [instruction], [], Hash.new_unique())
    return VersionedTransaction.populate(message, [Signature.default()])


def _order_response(wallet):
    transaction = _unsigned_order_transaction(wallet)
    return {
        "transaction": base64.b64encode(bytes(transaction)).decode("ascii"),
        "requestId": "mock-request-id",
        "inAmount": "30000000",
        "outAmount": "123456",
        "router": "metis",
        "lastValidBlockHeight": "345678",
        "feeBps": 10,
        "feeMint": "So11111111111111111111111111111111111111112",
    }


def test_jupiter_execute_uses_documented_payload_and_signed_transaction():
    wallet = Keypair()
    client = MockJupiterClient(
        MockResponse(_order_response(wallet)),
        MockResponse({
            "status": "Success",
            "signature": "mock-signature",
            "totalInputAmount": "30000000",
            "totalOutputAmount": "123456",
        }, method="POST", url=f"{JUP_BASE}/execute"),
    )
    jupiter = Jupiter(client, "mock-api-key")

    result = asyncio.run(jupiter.swap(
        wallet,
        "So11111111111111111111111111111111111111112",
        "MockTokenMint11111111111111111111111111111",
        30_000_000,
    ))

    assert result["status"] == "Success"
    assert client.get_calls[0]["url"] == f"{JUP_BASE}/order"
    assert client.get_calls[0]["params"]["amount"] == "30000000"
    assert client.get_calls[0]["params"]["taker"] == str(wallet.pubkey())
    assert client.get_calls[0]["headers"] == {"x-api-key": "mock-api-key"}
    execute_call = client.post_calls[0]
    assert execute_call["url"] == f"{JUP_BASE}/execute"
    assert execute_call["headers"] == {"x-api-key": "mock-api-key"}
    assert execute_call["json"]["requestId"] == "mock-request-id"
    assert set(execute_call["json"]) == {"signedTransaction", "requestId", "lastValidBlockHeight"}
    assert execute_call["json"]["lastValidBlockHeight"] == "345678"
    signed = VersionedTransaction.from_bytes(
        base64.b64decode(execute_call["json"]["signedTransaction"], validate=True)
    )
    canonical_message = to_bytes_versioned(signed.message)
    assert signed.signatures[0].verify(wallet.pubkey(), canonical_message)
    assert not signed.signatures[0].verify(wallet.pubkey(), bytes(signed.message))


def test_live_buy_checks_reverse_route_before_submitting_transaction():
    wallet = Keypair()
    client = MockJupiterClient(
        [
            MockResponse(_order_response(wallet)),
            MockResponse({"outAmount": "28000000", "router": "metis"}),
        ],
        MockResponse({
            "status": "Success", "signature": "mock-signature",
            "totalInputAmount": "30000000", "totalOutputAmount": "123456",
        }, method="POST", url=f"{JUP_BASE}/execute"),
    )
    jupiter = Jupiter(client, "mock-api-key")

    async def no_pacing_delay():
        return None

    jupiter._pace_order = no_pacing_delay
    result = asyncio.run(jupiter.swap(
        wallet,
        "So11111111111111111111111111111111111111112",
        "MockTokenMint11111111111111111111111",
        30_000_000,
        verify_reverse_route=True,
    ))

    assert result["status"] == "Success"
    assert len(client.get_calls) == 2
    reverse = client.get_calls[1]["params"]
    assert reverse["inputMint"] == "MockTokenMint11111111111111111111111"
    assert reverse["outputMint"] == "So11111111111111111111111111111111111111112"
    assert reverse["amount"] == "123456"
    assert "taker" not in reverse  # quote-only avoids checking a token balance not acquired yet
    assert len(client.post_calls) == 1


def test_live_buy_with_missing_reverse_route_never_submits_transaction():
    wallet = Keypair()
    client = MockJupiterClient(
        [
            MockResponse(_order_response(wallet)),
            MockResponse({"error": "No route found", "code": "NO_ROUTE"}, status_code=400),
        ],
        MockResponse({"status": "Success"}, method="POST", url=f"{JUP_BASE}/execute"),
    )
    jupiter = Jupiter(client, "mock-api-key")

    async def no_pacing_delay():
        return None

    jupiter._pace_order = no_pacing_delay
    with pytest.raises(RuntimeError, match="sell-route preflight.*No route found"):
        asyncio.run(jupiter.swap(
            wallet,
            "So11111111111111111111111111111111111111112",
            "MockTokenMint11111111111111111111111",
            30_000_000,
            verify_reverse_route=True,
        ))

    assert len(client.get_calls) == 2
    assert client.post_calls == []


def test_jupiter_execute_422_reports_allowlisted_error_fields_without_payload():
    wallet = Keypair()
    client = MockJupiterClient(
        MockResponse(_order_response(wallet)),
        MockResponse({
            "error": "Invalid signed transaction",
            "code": "INVALID_TRANSACTION",
            "detail": [{
                "loc": ["body", "signedTransaction"],
                "msg": "transaction signature verification failed",
                "input": "DO_NOT_LOG_SIGNED_TRANSACTION",
            }],
            "signedTransaction": "DO_NOT_LOG_SIGNED_TRANSACTION",
        }, status_code=422, method="POST", url=f"{JUP_BASE}/execute"),
    )
    jupiter = Jupiter(client, "mock-api-key")

    with pytest.raises(RuntimeError) as error:
        asyncio.run(jupiter.swap(
            wallet,
            "So11111111111111111111111111111111111111112",
            "MockTokenMint11111111111111111111111111111",
            30_000_000,
        ))

    message = str(error.value)
    assert "Jupiter /execute rejected the request (HTTP 422)" in message
    assert "Invalid signed transaction" in message
    assert "INVALID_TRANSACTION" in message
    assert "transaction signature verification failed" in message
    assert "DO_NOT_LOG_SIGNED_TRANSACTION" not in message
    assert len(client.post_calls) == 1


def test_jupiter_execute_failure_result_includes_error_code():
    wallet = Keypair()
    client = MockJupiterClient(
        MockResponse(_order_response(wallet)),
        MockResponse({
            "status": "Failed",
            "signature": "mock-signature",
            "code": -1003,
            "error": "Transaction not fully signed",
        }, method="POST", url=f"{JUP_BASE}/execute"),
    )
    jupiter = Jupiter(client, "mock-api-key")

    with pytest.raises(RuntimeError, match="code -1003.*not fully signed"):
        asyncio.run(jupiter.swap(
            wallet,
            "So11111111111111111111111111111111111111112",
            "MockTokenMint11111111111111111111111111111",
            30_000_000,
        ))


def test_take_profit_quote_floor_prevents_execution_below_target():
    wallet = Keypair()
    client = MockJupiterClient(
        MockResponse(_order_response(wallet)),
        MockResponse({"status": "Success", "signature": "mock-signature"},
                     method="POST", url=f"{JUP_BASE}/execute"),
    )
    jupiter = Jupiter(client, "mock-api-key")

    with pytest.raises(RuntimeError, match="below the take-profit floor"):
        asyncio.run(jupiter.swap(
            wallet,
            "MockTokenMint11111111111111111111111",
            "So11111111111111111111111111111111111111112",
            123_456,
            minimum_output_atomic=123_457,
        ))

    assert client.get_calls[0]["params"]["amount"] == "123456"
    assert client.post_calls == []


def test_jupiter_error_logging_redacts_long_transaction_like_values():
    base64_payload = "A" * 120
    base58_secret_like = ("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz" * 2)[:88]

    safe = Jupiter._safe_remote_text(
        f"rejected payload={base64_payload} key={base58_secret_like}"
    )

    assert base64_payload not in safe
    assert base58_secret_like not in safe
    assert "[redacted payload]" in safe
    assert "[redacted key or signature]" in safe


def test_jupiter_refuses_keyless_swap_before_network_request():
    wallet = Keypair()
    client = MockJupiterClient(MockResponse({}), MockResponse({}))
    jupiter = Jupiter(client)

    with pytest.raises(RuntimeError, match="API key is required"):
        asyncio.run(jupiter.swap(
            wallet,
            "So11111111111111111111111111111111111111112",
            "MockTokenMint11111111111111111111111111111",
            30_000_000,
        ))

    assert client.get_calls == []
    assert client.post_calls == []
