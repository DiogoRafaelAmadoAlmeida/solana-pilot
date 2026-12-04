import asyncio
import base64

import httpx

from trader.integrations import SolanaData, TOKEN_PROGRAMS


def test_mint_authority_flags_require_an_spl_token_program_owner():
    mint = "ExampleMintAddress"
    raw = bytearray(82)
    raw[0:4] = (1).to_bytes(4, "little")
    raw[46:50] = (1).to_bytes(4, "little")
    data = base64.b64encode(raw).decode()

    class FakeChain(SolanaData):
        def __init__(self, owner):
            self.owner = owner

        async def rpc(self, _method, _params):
            return {"value": [{"owner": self.owner, "data": [data, "base64"]}]}

    async def run():
        async with httpx.AsyncClient() as client:
            valid = await FakeChain(next(iter(TOKEN_PROGRAMS))).mint_authorities([mint])
            invalid = await FakeChain("NotATokenProgram").mint_authorities([mint])
        return valid, invalid

    valid, invalid = asyncio.run(run())
    assert valid[mint] == {"mint_authority": True, "freeze_authority": True}
    assert mint not in invalid
