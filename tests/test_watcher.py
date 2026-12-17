import asyncio
import time

import pytest
from helpers import running

pytestmark = pytest.mark.anyio


async def eventually(check, timeout=10.0):
    """Attend (sans dormir bêtement) qu'une condition asynchrone devienne vraie."""
    deadline = time.monotonic() + timeout
    while not await check():
        assert time.monotonic() < deadline, "condition non atteinte dans le délai"
        await asyncio.sleep(0.1)


async def test_real_file_watcher_applies_additions_edits_and_removals(env, upstream):
    upstream.get("https://up.test/v1").respond(json={"v": 1})
    upstream.get("https://up.test/v2").respond(json={"v": 2})
    async with running(env, watch=True, reload_debounce_ms=100) as gw:
        assert (await gw.client.get("/live")).status_code == 401  # n'existe pas encore

        path = env.route("live", path="/live", upstream="https://up.test/v1")

        async def serves(version):
            response = await gw.client.get("/live")
            return response.status_code == 200 and response.json() == {"v": version}

        await eventually(lambda: serves(1))

        env.route("live", path="/live", upstream="https://up.test/v2")
        await eventually(lambda: serves(2))

        path.unlink()

        async def gone():
            return (await gw.client.get("/live")).status_code == 401

        await eventually(gone)
