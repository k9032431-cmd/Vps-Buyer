"""IP-first purchases: a server is bought on a matching IP at once, while the hunt goes on for the rest
(before, the bot waited until IPs for every server were found and nothing was created meanwhile)."""
import asyncio

from bot.buyer import PurchaseJob, run_purchase
from tests.test_reserve import FL, FakeReserve, nothing


async def scenario():
    # one match early, then a long run of wrong IPs, the second match much later
    c = FakeReserve(["45.32.3.3"] + ["8.8.1.1"] * 40 + ["45.32.4.4"] + ["8.8.1.1"] * 1000, ["1.1.1.1"])
    created_at = []
    orig = c.create_server

    async def create(*a, **k):
        created_at.append(len(c.ports))
        return await orig(*a, **k)
    c.create_server = create
    j = PurchaseJob("fsn1", FL, "img", None, ["45.32.0.0/21"], 2, max_attempts=0, parallel=2, active_timeout=5,
                    boot_volume_gb=10, port_parallel=3)
    await run_purchase(c, j, nothing)
    assert sorted(k.ipv4[0] for k in j.kept) == ["45.32.3.3", "45.32.4.4"], j.log
    assert created_at[0] < 10, f"the first server waited for the second IP: {created_at}"
    assert j.mode == "ports" and j.attempts == 2


def test_build_early():
    asyncio.run(scenario())


if __name__ == "__main__":
    test_build_early()
    print("OK")
