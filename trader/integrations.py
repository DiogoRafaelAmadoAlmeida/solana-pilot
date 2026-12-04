from __future__ import annotations

import asyncio
import base64
import re
import time
from collections import deque
from typing import Any
from urllib.parse import quote

import httpx
from solders.keypair import Keypair
from solders.message import to_bytes_versioned
from solders.transaction import VersionedTransaction

from .market_analysis import candle_features


SOL_MINT = "So11111111111111111111111111111111111111112"
DEX_BASE = "https://api.dexscreener.com"
GECKO_BASE = "https://api.geckoterminal.com/api/v2"
JUP_BASE = "https://api.jup.ag/swap/v2"
PUBLIC_RPC = "https://api.mainnet-beta.solana.com"
CANDLE_REFRESH_SECONDS = 60.0
CANDLE_REQUEST_SPACING_SECONDS = 7.1  # GeckoTerminal's public API allows about 10 calls/minute.
TOKEN_PROGRAMS = {
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
}


def _as_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("pairs", "tokens", "data"):
            if isinstance(payload.get(key), list):
                return [item for item in payload[key] if isinstance(item, dict)]
        return [payload]
    return []


class SolanaData:
    def __init__(self, client: httpx.AsyncClient, rpc_url: str = "") -> None:
        self.client = client
        self.rpc_url = rpc_url or PUBLIC_RPC
        self._request_id = 0

    async def rpc(self, method: str, params: list[Any]) -> Any:
        self._request_id += 1
        response = await self.client.post(self.rpc_url, json={
            "jsonrpc": "2.0", "id": self._request_id, "method": method, "params": params,
        }, timeout=20)
        response.raise_for_status()
        body = response.json()
        if body.get("error"):
            raise RuntimeError(str(body["error"].get("message", "RPC error")))
        return body.get("result")

    async def sol_balance_lamports(self, address: str) -> int:
        result = await self.rpc("getBalance", [address, {"commitment": "confirmed"}])
        if not isinstance(result, dict) or "value" not in result:
            raise RuntimeError("Solana RPC returned an invalid getBalance response")
        lamports = result["value"]
        if isinstance(lamports, bool) or not isinstance(lamports, int) or lamports < 0:
            raise RuntimeError("Solana RPC returned an invalid native SOL balance")
        return lamports

    async def sol_balance(self, address: str) -> float:
        return (await self.sol_balance_lamports(address)) / 1_000_000_000

    async def mint_authorities(self, mints: list[str]) -> dict[str, dict[str, bool]]:
        if not mints:
            return {}
        result = await self.rpc("getMultipleAccounts", [mints[:100], {"encoding": "base64", "commitment": "confirmed"}])
        values = result.get("value", []) if isinstance(result, dict) else []
        found: dict[str, dict[str, bool]] = {}
        for mint, account in zip(mints, values):
            if not account:
                continue
            if account.get("owner") not in TOKEN_PROGRAMS:
                continue
            raw = base64.b64decode(account.get("data", [""])[0])
            if len(raw) < 82:
                continue
            found[mint] = {
                "mint_authority": int.from_bytes(raw[0:4], "little") != 0,
                "freeze_authority": int.from_bytes(raw[46:50], "little") != 0,
            }
        return found

    async def token_decimals(self, mint: str) -> int:
        result = await self.rpc("getTokenSupply", [mint, {"commitment": "confirmed"}])
        return int(result["value"]["decimals"])


class Discovery:
    def __init__(self, client: httpx.AsyncClient, chain: SolanaData) -> None:
        self.client = client
        self.chain = chain
        self._last: list[dict[str, Any]] = []
        self._last_at = 0.0
        self._lock = asyncio.Lock()
        self._sol_price_usd = 0.0
        self._sol_price_at = 0.0
        self._sol_price_good_at = 0.0
        self._price_history: dict[str, deque[tuple[float, float, str]]] = {}
        self._candle_refreshed_at: dict[str, float] = {}
        self._candle_request_lock = asyncio.Lock()
        self._last_candle_request = 0.0
        self._candle_rotation = 0

    def _attach_15m_change(self, markets: list[dict[str, Any]], now: float) -> None:
        """Attach an observed ~15m return when a prior local sample is available."""
        cutoff = now - 25 * 60
        for mint, samples in list(self._price_history.items()):
            while samples and samples[0][0] < cutoff:
                samples.popleft()
            if not samples:
                del self._price_history[mint]

        for market in markets:
            mint = str(market.get("mint") or "")
            price = _float(market.get("price_usd"))
            pool = str(market.get("pair_address") or "")
            if not mint or not pool or price <= 0:
                continue
            samples = self._price_history.setdefault(mint, deque())
            samples.append((now, price, pool))
            target_at = now - 15 * 60
            anchors = [sample for sample in samples
                       if sample[2] == pool and abs(sample[0] - target_at) <= 120]
            if not anchors:
                market.pop("change_15m_pct", None)
                continue
            _, anchor_price, _ = min(anchors, key=lambda sample: abs(sample[0] - target_at))
            market["change_15m_pct"] = (price / anchor_price - 1) * 100

    async def _json(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        response = await self.client.get(f"{DEX_BASE}{path}", params=params, timeout=16)
        response.raise_for_status()
        return response.json()

    async def _pairs_for(self, mint: str) -> list[dict[str, Any]]:
        return _as_list(await self._json(f"/token-pairs/v1/solana/{quote(mint, safe='')}"))

    async def _pool_ohlcv(self, pool_address: str) -> list[dict[str, Any]]:
        """Fetch the latest 60 one-minute USD candles for a Solana pool."""
        async with self._candle_request_lock:
            delay = self._last_candle_request + CANDLE_REQUEST_SPACING_SECONDS - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._last_candle_request = time.monotonic()
            response = await self.client.get(
                f"{GECKO_BASE}/networks/solana/pools/{quote(pool_address, safe='')}/ohlcv/minute",
                params={"aggregate": 1, "limit": 60, "currency": "usd", "token": "base"},
                headers={"Accept": "application/json;version=20230203"},
                timeout=16,
            )
        response.raise_for_status()
        payload = response.json()
        raw = (payload.get("data") or {}).get("attributes", {}).get("ohlcv_list", [])
        candles: list[dict[str, Any]] = []
        if not isinstance(raw, list):
            return candles
        for item in raw:
            if not isinstance(item, (list, tuple)) or len(item) < 6:
                continue
            try:
                timestamp, open_price, high, low, close, volume = map(float, item[:6])
            except (TypeError, ValueError, OverflowError):
                continue
            if (timestamp <= 0 or min(open_price, high, low, close) <= 0
                    or high < max(open_price, close) or low > min(open_price, close)):
                continue
            candles.append({
                "opened_at": int(timestamp), "open": open_price, "high": high,
                "low": low, "close": close, "volume_usd": max(0.0, volume),
            })
        return candles

    async def capture_candles(self, markets: list[dict[str, Any]], store: Any, *,
                              max_requests: int = 1) -> dict[str, int]:
        """Persist recent OHLCV for open positions and the strongest scanner candidates.

        Calls are globally paced below the provider's free public rate limit and each
        pool is refreshed once a minute, matching the provider's documented cache.
        Failure to capture market data never blocks trade monitoring or execution.
        """
        if max_requests <= 0:
            return {"requests": 0, "bars": 0, "errors": 0}
        unique: dict[str, dict[str, Any]] = {}
        targets: dict[str, list[dict[str, Any]]] = {}
        for market in markets:
            pool = str(market.get("pair_address") or "")
            if not pool:
                continue
            targets.setdefault(pool, []).append(market)
            score = _float((market.get("signal") or {}).get("score"))
            if pool not in unique or score > _float((unique[pool].get("signal") or {}).get("score")):
                unique[pool] = market
        if not unique:
            return {"requests": 0, "bars": 0, "errors": 0}

        now = time.monotonic()
        def attach_features() -> None:
            observed_at = time.time()
            for pool, pool_targets in targets.items():
                features = candle_features(
                    store.candle_history(pool, timeframe="1m", limit=60), observed_at,
                )
                for market in pool_targets:
                    if features is None:
                        market.pop("candle_features", None)
                        if "mode" in market:
                            market.pop("last_candle_features", None)
                    else:
                        market["candle_features"] = features
                        if "mode" in market:
                            market["last_candle_features"] = features

        due = [pool for pool in unique if now - self._candle_refreshed_at.get(pool, 0.0) >= CANDLE_REFRESH_SECONDS]
        if not due:
            attach_features()
            return {"requests": 0, "bars": 0, "errors": 0}
        # Rotate equal-age candidates so held pools and scanner candidates both get coverage.
        due.sort(key=lambda pool: (self._candle_refreshed_at.get(pool, 0.0),
                                   -_float((unique[pool].get("signal") or {}).get("score"))))
        offset = self._candle_rotation % len(due)
        due = due[offset:] + due[:offset]
        self._candle_rotation += 1
        requests = bars = errors = 0
        for pool in due[:max_requests]:
            try:
                candles = await self._pool_ohlcv(pool)
                stored = store.save_candles(pool, candles, timeframe="1m", source="geckoterminal")
                self._candle_refreshed_at[pool] = time.monotonic()
                requests += 1
                bars += stored
            except Exception:
                # Back off failed pools too, so an outage or 429 does not flood logs/API.
                self._candle_refreshed_at[pool] = time.monotonic()
                errors += 1
        attach_features()
        return {"requests": requests, "bars": bars, "errors": errors}

    @staticmethod
    def _market_from_pair(pair: dict[str, Any], requested_mint: str) -> dict[str, Any] | None:
        if pair.get("chainId") != "solana":
            return None
        base = pair.get("baseToken") or {}
        quote_token = pair.get("quoteToken") or {}
        # A base-token USD quote is needed for consistent sizing and stop calculations.
        if base.get("address") != requested_mint:
            return None
        liquidity = pair.get("liquidity") or {}
        volume = pair.get("volume") or {}
        txns = pair.get("txns") or {}
        m5 = txns.get("m5") or {}
        h1 = txns.get("h1") or {}
        price_change = pair.get("priceChange") or {}
        price = _float(pair.get("priceUsd"))
        if price <= 0:
            return None
        created_ms = _float(pair.get("pairCreatedAt"))
        created = created_ms / 1000 if created_ms > 10**11 else created_ms
        return {
            "mint": requested_mint,
            "pair_address": str(pair.get("pairAddress") or ""),
            "symbol": str(base.get("symbol") or "TOKEN")[:16],
            "name": str(base.get("name") or "Unknown token")[:48],
            "price_usd": price,
            "liquidity_usd": _float(liquidity.get("usd")),
            "volume_5m_usd": _float(volume.get("m5")),
            "volume_1h_usd": _float(volume.get("h1")),
            "buys_5m": _float(m5.get("buys")),
            "sells_5m": _float(m5.get("sells")),
            "buys_1h": _float(h1.get("buys")),
            "sells_1h": _float(h1.get("sells")),
            "change_5m_pct": _float(price_change.get("m5")),
            "change_1h_pct": _float(price_change.get("h1")),
            "pair_created_at": created,
            "dex": str(pair.get("dexId") or "DEX")[:24],
            "pair_url": str(pair.get("url") or ""),
            "quote_symbol": str(quote_token.get("symbol") or ""),
        }

    async def scan(self, *, force: bool = False, cap: int = 20) -> list[dict[str, Any]]:
        async with self._lock:
            if not force and self._last and time.time() - self._last_at < 25:
                return self._last
            profiles, boosted = await asyncio.gather(
                self._json("/token-profiles/latest/v1"),
                self._json("/token-boosts/latest/v1"),
                return_exceptions=True,
            )
            candidates: list[dict[str, Any]] = []
            seen: set[str] = set()
            for result in (profiles, boosted):
                if isinstance(result, Exception):
                    continue
                for item in _as_list(result):
                    mint = item.get("tokenAddress")
                    if item.get("chainId") == "solana" and isinstance(mint, str) and mint not in seen:
                        candidates.append(item)
                        seen.add(mint)
            candidates = candidates[:cap]
            semaphore = asyncio.Semaphore(6)

            async def fetch(item: dict[str, Any]) -> dict[str, Any] | None:
                mint = str(item.get("tokenAddress", ""))
                async with semaphore:
                    try:
                        pairs = await self._pairs_for(mint)
                        markets = [self._market_from_pair(pair, mint) for pair in pairs]
                        markets = [market for market in markets if market]
                        if not markets:
                            return None
                        markets.sort(key=lambda market: market["liquidity_usd"], reverse=True)
                        chosen = markets[0]
                        chosen["profile_url"] = str(item.get("url") or "")
                        return chosen
                    except (httpx.HTTPError, ValueError, TypeError):
                        return None

            results = await asyncio.gather(*(fetch(item) for item in candidates))
            markets = [item for item in results if item]
            self._attach_15m_change(markets, time.time())
            try:
                authorities = await self.chain.mint_authorities([item["mint"] for item in markets])
                for item in markets:
                    if item["mint"] in authorities:
                        item.update(authorities[item["mint"]])
                    else:
                        item["mint_authority"] = False
                        item["freeze_authority"] = False
                        item["authority_check_unavailable"] = True
            except (httpx.HTTPError, RuntimeError, ValueError, KeyError, TypeError):
                for item in markets:
                    item.setdefault("mint_authority", False)
                    item.setdefault("freeze_authority", False)
                    item["authority_check_unavailable"] = True
            self._last, self._last_at = markets, time.time()
            return markets

    async def prices(self, mints: list[str]) -> dict[str, float]:
        if not mints:
            return {}
        # Keep position marks consistent with scanner selection: both use the
        # deepest reported pool, rather than a potentially tiny pool with a
        # stale or anomalous higher price.
        selected: dict[str, tuple[float, float]] = {}
        for offset in range(0, len(mints), 30):
            block = mints[offset:offset + 30]
            path = "/tokens/v1/solana/" + ",".join(quote(mint, safe="") for mint in block)
            try:
                for pair in _as_list(await self._json(path)):
                    base = pair.get("baseToken") or {}
                    price = _float(pair.get("priceUsd"))
                    mint = base.get("address")
                    liquidity = _float((pair.get("liquidity") or {}).get("usd"))
                    if mint in block and price > 0 and (
                        mint not in selected or liquidity > selected[mint][0]
                    ):
                        selected[mint] = (liquidity, price)
            except (httpx.HTTPError, ValueError, TypeError):
                continue
        return {mint: price for mint, (_liquidity, price) in selected.items()}

    async def sol_price_usd(self, *, force: bool = False) -> float:
        """Return a cached USD spot estimate for wrapped SOL from DEX Screener."""
        now = time.time()
        if not force and now - self._sol_price_at < 20:
            return self._sol_price_usd if now - self._sol_price_good_at < 60 else 0.0
        price = 0.0
        try:
            pairs = _as_list(await self._json(f"/tokens/v1/solana/{SOL_MINT}"))
            pools = [pair for pair in pairs
                     if (pair.get("baseToken") or {}).get("address") == SOL_MINT
                     and _float(pair.get("priceUsd")) > 0]
            pools.sort(key=lambda pair: _float((pair.get("liquidity") or {}).get("usd")), reverse=True)
            if pools:
                price = _float(pools[0].get("priceUsd"))
        except (httpx.HTTPError, ValueError, TypeError):
            pass
        self._sol_price_at = time.time()
        if price > 0:
            self._sol_price_usd = price
            self._sol_price_good_at = self._sol_price_at
        return price or (self._sol_price_usd if time.time() - self._sol_price_good_at < 60 else 0.0)


class Jupiter:
    def __init__(self, client: httpx.AsyncClient, api_key: str = "") -> None:
        self.client = client
        self.api_key = api_key
        self._last_order = 0.0
        self._lock = asyncio.Lock()

    def set_api_key(self, api_key: str) -> None:
        self.api_key = api_key

    async def _pace_order(self) -> None:
        async with self._lock:
            spacing = 1.05 if self.api_key else 2.05
            delay = self._last_order + spacing - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._last_order = time.monotonic()

    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self.api_key} if self.api_key else {}

    @staticmethod
    def _safe_remote_text(value: str) -> str:
        text = " ".join(value.split())
        # Redact transaction-like base64 and long base58 key/signature strings if
        # an upstream error happens to echo request data into its message.
        text = re.sub(r"(?<![1-9A-HJ-NP-Za-km-z])[1-9A-HJ-NP-Za-km-z]{80,100}(?![1-9A-HJ-NP-Za-km-z])",
                      "[redacted key or signature]", text)
        text = re.sub(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/=_-]{96,}(?![A-Za-z0-9+/=_-])",
                      "[redacted payload]", text)
        return text[:320]

    @classmethod
    def _error_detail(cls, response: httpx.Response) -> str:
        """Extract only safe, human-readable error fields; never log request payloads."""
        try:
            body = response.json()
        except (ValueError, TypeError):
            body = None
        if not isinstance(body, dict):
            return ""

        parts: list[str] = []
        for key in ("errorMessage", "error", "message"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(cls._safe_remote_text(value))
                break
        code = body.get("errorCode", body.get("code"))
        if isinstance(code, (int, float, str)) and not isinstance(code, bool):
            parts.append(f"code={str(code)[:40]}")

        detail = body.get("detail")
        if isinstance(detail, str) and detail.strip():
            parts.append(cls._safe_remote_text(detail))
        elif isinstance(detail, list):
            for item in detail[:4]:
                if not isinstance(item, dict):
                    continue
                location = item.get("loc")
                message = item.get("msg")
                if isinstance(location, list):
                    location_text = ".".join(str(part)[:40] for part in location[:5])
                elif isinstance(location, str):
                    location_text = location[:120]
                else:
                    location_text = ""
                if isinstance(message, str) and message.strip():
                    safe_message = cls._safe_remote_text(message)
                    parts.append(f"{location_text}: {safe_message}" if location_text else safe_message)

        # Bound remote text before it is written to the local activity log.
        cleaned = " · ".join(" ".join(part.split()) for part in parts if part.strip())
        return cleaned[:500]

    @classmethod
    def _raise_http_error(
        cls,
        response: httpx.Response,
        stage: str,
        *,
        preserve_server_error: bool = False,
    ) -> None:
        if preserve_server_error and response.status_code >= 500:
            response.raise_for_status()
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = cls._error_detail(response)
            message = f"Jupiter {stage} rejected the request (HTTP {response.status_code})"
            if detail:
                message += f": {detail}"
            raise RuntimeError(message) from exc

    async def swap(self, keypair: Keypair, input_mint: str, output_mint: str,
                   amount_atomic: int, *, slippage_bps: int = 0,
                   minimum_output_atomic: int | None = None,
                   verify_reverse_route: bool = False) -> dict[str, Any]:
        if not self.api_key:
            raise RuntimeError(
                "Jupiter API key is required for live swaps. Add a free key in the dashboard's Jupiter API key section."
            )
        await self._pace_order()
        params: dict[str, Any] = {
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": str(amount_atomic),
            "taker": str(keypair.pubkey()),
        }
        if slippage_bps:
            params["slippageBps"] = slippage_bps
        response = await self.client.get(f"{JUP_BASE}/order", params=params, headers=self._headers(), timeout=25)
        self._raise_http_error(response, "/order")
        order = response.json()
        if verify_reverse_route:
            try:
                expected_output = int(order.get("outAmount") or 0)
            except (AttributeError, TypeError, ValueError):
                expected_output = 0
            if expected_output <= 0:
                raise RuntimeError(
                    "Jupiter's buy order did not include a usable token amount; the buy was not submitted."
                )
            reverse_params = {
                "inputMint": output_mint,
                "outputMint": input_mint,
                "amount": str(expected_output),
            }
            if slippage_bps:
                reverse_params["slippageBps"] = slippage_bps
            await self._pace_order()
            reverse_response = await self.client.get(
                f"{JUP_BASE}/order", params=reverse_params,
                headers=self._headers(), timeout=25,
            )
            self._raise_http_error(reverse_response, "/order sell-route preflight")
            reverse_order = reverse_response.json()
            try:
                reverse_output = int(reverse_order.get("outAmount") or 0)
            except (AttributeError, TypeError, ValueError):
                reverse_output = 0
            if reverse_output <= 0:
                raise RuntimeError(
                    "Jupiter could not quote a reverse sell route; the live buy was not submitted."
                )
        if minimum_output_atomic is not None:
            try:
                quoted_output = int(order.get("outAmount") or 0)
            except (TypeError, ValueError):
                quoted_output = 0
            if quoted_output < minimum_output_atomic:
                raise RuntimeError(
                    "Jupiter's quoted output is below the take-profit floor; the sale was not submitted."
                )
        encoded = order.get("transaction")
        if not encoded or not order.get("requestId"):
            raise RuntimeError(order.get("errorMessage") or "Jupiter did not return a signable order.")
        try:
            transaction = VersionedTransaction.from_bytes(base64.b64decode(encoded, validate=True))
            signed = sign_versioned_transaction(transaction, keypair)
        except Exception as exc:
            if isinstance(exc, RuntimeError):
                raise
            raise RuntimeError("Jupiter returned a transaction that could not be safely decoded or signed.") from exc
        signed_b64 = base64.b64encode(bytes(signed)).decode("ascii")
        wallet_signature = transaction_wallet_signature(signed, keypair)
        payload = {"signedTransaction": signed_b64, "requestId": order["requestId"]}
        # Forward the expiry value when /order provides one. Jupiter documents
        # it as optional, and it is absent on some RFQ orders.
        last_valid_block_height = order.get("lastValidBlockHeight")
        if last_valid_block_height is not None:
            payload["lastValidBlockHeight"] = str(last_valid_block_height)
        for attempt in range(3):
            try:
                response = await self.client.post(
                    f"{JUP_BASE}/execute", json=payload,
                    headers=self._headers(), timeout=45,
                )
                self._raise_http_error(response, "/execute", preserve_server_error=True)
                break
            except httpx.HTTPError as exc:
                retryable = isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)) or (
                    isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500
                )
                if not retryable:
                    raise
                if attempt == 2:
                    raise ExecutionUncertain(wallet_signature) from exc
                await asyncio.sleep(0.5 * (attempt + 1))
        executed = response.json()
        if str(executed.get("status", "")).lower() != "success":
            code = executed.get("code")
            reason = executed.get("errorMessage") or executed.get("error") or "Swap execution was not confirmed."
            code_text = f" (code {code})" if code is not None else ""
            safe_reason = self._safe_remote_text(str(reason))
            raise RuntimeError(f"Jupiter /execute reported failure{code_text}: {safe_reason}")
        executed["_order"] = {key: order.get(key) for key in ("inAmount", "outAmount", "router", "feeBps", "feeMint")}
        return executed


def _float(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if result == result and abs(result) != float("inf") else default
    except (TypeError, ValueError):
        return default


def sign_versioned_transaction(transaction: VersionedTransaction, keypair: Keypair) -> VersionedTransaction:
    """Sign only this wallet's slot, preserving any Jupiter or market-maker signatures."""
    required = int(transaction.message.header.num_required_signatures)
    signers = transaction.message.account_keys[:required]
    signer_index = next((index for index, signer in enumerate(signers)
                         if str(signer) == str(keypair.pubkey())), None)
    if signer_index is None:
        raise RuntimeError("Jupiter order does not require a signature from the active wallet.")
    signatures = list(transaction.signatures)
    if len(signatures) != required:
        raise RuntimeError("Jupiter returned an invalid signature list.")
    # Versioned Solana messages include a version prefix in their canonical
    # signing bytes. bytes(message) omits that prefix for MessageV0, producing
    # a locally well-formed but Jupiter-invalid transaction signature.
    signatures[signer_index] = keypair.sign_message(to_bytes_versioned(transaction.message))
    return VersionedTransaction.populate(transaction.message, signatures)


def transaction_wallet_signature(transaction: VersionedTransaction, keypair: Keypair) -> str:
    required = int(transaction.message.header.num_required_signatures)
    signers = transaction.message.account_keys[:required]
    signer_index = next((index for index, signer in enumerate(signers)
                         if str(signer) == str(keypair.pubkey())), None)
    if signer_index is None:
        raise RuntimeError("Signed transaction is missing the active wallet signature.")
    return str(transaction.signatures[signer_index])


class ExecutionUncertain(RuntimeError):
    def __init__(self, signature: str) -> None:
        self.signature = signature
        super().__init__(
            f"Jupiter's execution response was unavailable. Check signature {signature} on Solscan "
            "before retrying this trade."
        )
