"""IP-first purchases: a wrong IP given a second time is kept (so the provider has to give others); at the
account's IP limit the purchase stops with a message, and every kept IP is released."""
import asyncio

from bot.buyer import PurchaseJob, run_purchase
from tests.test_reserve import FL, FakeReserve, nothing


def job(count=1):
    return PurchaseJob("hel1", FL, "img", None, ["5.222.10.0/24"], count, max_attempts=0, parallel=2,
                       active_timeout=5, boot_volume_gb=10, port_parallel=3)


async def scenario():
    # the provider keeps giving two wrong IPs; the 6th IP hits the account limit
    c = FakeReserve(["8.8.1.1", "8.8.1.2"], ["1.1.1.1"], quota=5)
    j = job()
    await run_purchase(c, j, nothing)
    assert j.error and "лимит IP" in j.error, j.log
    assert any("выпал снова" in l for l in j.log)
    assert not c.created, "no server on a wrong IP"
    assert sorted(c.released) == sorted(c.ports), "all IPs released at the end"
    assert j.repeat_held == 0

    # a repeat is kept, and the provider then gives the right IP: no error
    c = FakeReserve(["8.8.1.1", "8.8.1.1", "5.222.10.7"], ["1.1.1.1"], quota=50)
    j = job()
    await run_purchase(c, j, nothing)
    assert not j.error and [k.ipv4[0] for k in j.kept] == ["5.222.10.7"], j.log

    # the limit with nothing kept back: as before, go on with servers
    c = FakeReserve(["8.8.1.1", "8.8.1.2", "8.8.1.3"], ["5.222.10.9"], quota=3)
    j = job()
    await run_purchase(c, j, nothing)
    assert not j.error and j.mode == "servers" and [k.ipv4[0] for k in j.kept] == ["5.222.10.9"], j.log


def test_repeat_ips():
    asyncio.run(scenario())


if __name__ == "__main__":
    test_repeat_ips()
    print("OK")
