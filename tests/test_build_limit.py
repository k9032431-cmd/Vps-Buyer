"""A matching IP is found but the provider refuses every server on it with an account limit (Hetzner:
403 resource_limit_exceeded). Before, the IP was released, found again, refused again… until the IP limit
stopped the purchase with a misleading message. Now the bot waits a little for a free slot, then stops
with a clear "server limit" error."""
import asyncio

from bot import buyer
from bot.buyer import PurchaseJob, run_purchase
from bot.providers.base import ProviderError
from tests.test_reserve import FL, FakeReserve, nothing

ORIG_SLEEP = asyncio.sleep


async def scenario():
    c = FakeReserve(["45.32.3.3", "8.8.1.1"] * 500, ["1.1.1.1"])
    tries = []

    async def create(*a, **k):
        tries.append(k.get("port_id"))
        raise ProviderError("Hetzner POST /servers → 403: server limit reached (resource_limit_exceeded)", 403)
    c.create_server = create
    j = PurchaseJob("fsn1", FL, "img", None, ["45.32.0.0/21"], 1, max_attempts=0, parallel=1, active_timeout=5,
                    boot_volume_gb=10, port_parallel=3)
    await run_purchase(c, j, nothing)
    assert not j.kept and j.error and "лимит серверов" in j.error, (j.error, j.log[-5:])
    assert len(tries) <= buyer.SERVER_BUSY_RETRIES * 2, f"kept retrying the same refused IP: {len(tries)}"
    assert "лимит IP" not in j.error


def test_build_limit():
    orig = buyer.asyncio.sleep
    buyer.asyncio.sleep = lambda s: ORIG_SLEEP(0)
    try:
        asyncio.run(scenario())
    finally:
        buyer.asyncio.sleep = orig


if __name__ == "__main__":
    test_build_limit()
    print("OK")
