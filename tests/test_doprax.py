"""Doprax against a fake API: locations of the sub-clouds (Hetzner left out), plans, a purchase that hunts
for the chosen subnet (wrong IP deleted), the password read from the access endpoint, every port opened over
SSH on the kept server, the VM quota, and the server list."""
import asyncio
import itertools

from aiohttp import web
from aiohttp.test_utils import TestServer

from bot.buyer import PurchaseJob, run_purchase
from bot.providers import PROVIDERS, SCOUT_PROVIDERS, SSH_KEY_PROVIDERS, doprax
from bot.providers.doprax import DopraxClient, country_of

ORIG_SLEEP = asyncio.sleep
KEY = "dk-1"

PLANS = [
    {"plan": "P1", "provider_code": "provm", "cpu": 1.0, "ram_gb": 1.0, "disk_gb": 20.0, "monthly_price": 7.95,
     "locations": [{"name": "Poland", "code": "provm_019b"}, {"name": "UK", "code": "provm_019a"}]},
    {"plan": "P2", "provider_code": "provm", "cpu": 1.0, "ram_gb": 2.0, "disk_gb": 30.0, "monthly_price": 12.95,
     "locations": [{"name": "Poland", "code": "provm_019b"}]},
    {"plan": "vc2-1c-1gb", "provider_code": "vultr", "cpu": 1, "ram_gb": 1, "disk_gb": 25, "monthly_price": 5.95,
     "locations": [{"name": "NL, Amsterdam", "code": "vultr_ams"}]},
    {"plan": "cx22", "provider_code": "hetzner", "cpu": 2, "ram_gb": 4, "disk_gb": 40, "monthly_price": 11.93,
     "locations": [{"name": "Helsinki, FI", "code": "hz_hel"}]},
]


def ok(data, status=200):
    return web.json_response({"success": True, "data": data, "error": None, "meta": {"pagination": {}}}, status=status)


def make_app(ips):
    ips = itertools.cycle(ips)
    st = {"created": [], "deleted": [], "vms": {}, "polls": {}}
    a = web.Application()

    @web.middleware
    async def auth(req, handler):
        if req.headers.get("X-API-Key") != KEY:
            return web.json_response({"success": False, "data": {}, "error": {
                "code": "request_failed", "message": "Authentication credentials were not provided"}}, status=403)
        return await handler(req)
    a.middlewares.append(auth)
    a.router.add_get("/api/v2/finance/available-balance/", lambda r: ok({"available_balance_cents": 2500}))
    a.router.add_get("/api/v1/account/info/", lambda r: ok({"numVmLimit": 10}))
    a.router.add_get("/api/v3/catalogue/plans/", lambda r: ok(
        [p for p in PLANS if not r.query.get("provider") or p["provider_code"] == r.query["provider"]]))

    async def create(req):
        b = await req.json()
        st["created"].append(b)
        n = len(st["created"]) - 1
        sid = f"svc-{n}"
        st["vms"][sid] = {"ip": next(ips), "vm": f"vm-{n}", "name": b["name"]}
        return web.json_response({"operation_id": "op", "service_id": sid, "status": "pending", "success": True,
                                  "resolved": {"plan": b["plan"], "location": b["location"]}})
    a.router.add_post("/api/v3/services/", create)

    async def one(req):
        sid = req.match_info["sid"]
        vm = st["vms"].get(sid)
        if not vm:
            return web.json_response({"success": False, "error": {"message": "not found"}}, status=404)
        st["polls"][sid] = st["polls"].get(sid, 0) + 1
        running = st["polls"][sid] > 1
        return ok({"service": {"service_id": sid, "name": vm["name"], "status": "running" if running else "provisioning",
                               "metadata": {"vm_code": vm["vm"]}},
                   "access": {"username": "root", "public_ipv4": vm["ip"] if running else "0.0.0.0"}})
    a.router.add_get("/api/v2/services/instances/{sid}/", one)

    async def ops(req):
        b = await req.json()
        assert b["action"] == "delete" and b["idempotency_key"]
        st["deleted"].append(req.match_info["sid"])
        st["vms"].pop(req.match_info["sid"], None)
        return ok({"status": "pending", "action": "delete"})
    a.router.add_post("/api/v2/services/instances/{sid}/operations/", ops)
    a.router.add_get("/api/v2/vms/{vm}/actions/access/", lambda r: ok(
        {"tempPass": f"pw-{r.match_info['vm']}", "vmUsername": "root", "accessMethod": "password"}))

    async def lst(req):
        items = [{"service_id": k, "name": v["name"], "status": "running", "service_type": "vm",
                  "metadata": {"vm_code": v["vm"]}} for k, v in st["vms"].items()]
        return web.json_response({"success": True, "data": items, "meta": {"active_total": len(items),
                                                                            "has_next": False}})
    a.router.add_get("/api/v2/services/instances/list/", lst)
    return a, st


async def scenario():
    assert "doprax" in PROVIDERS and "doprax" in SCOUT_PROVIDERS and "doprax" not in SSH_KEY_PROVIDERS
    assert (country_of("AU, Sydney"), country_of("Germany, Frankfurt"), country_of("Bangkok, Thailand"),
            country_of("Poland"), country_of("UK"), country_of("Frankfurt-2"), country_of("Helsinki, FI")) == \
        ("AU", "DE", "TH", "PL", "GB", "DE", "FI")
    app, st = make_app(["8.8.8.8", "57.128.4.4"])
    srv = TestServer(app)
    await srv.start_server()
    opened = []

    async def fake_open(ip, password, tries=12):
        opened.append((ip, password))
        return True
    doprax.open_ports_over_ssh = fake_open
    doprax.asyncio.sleep = lambda s: ORIG_SLEEP(0)
    try:
        async with DopraxClient("bad", str(srv.make_url(""))) as c:
            try:
                await c.check()
                raise AssertionError("a bad key must fail")
            except Exception as e:
                assert "неверный API-ключ" in str(e)
        async with DopraxClient(KEY, str(srv.make_url(""))) as c:
            assert await c.check() == "баланс $25.00"
            regs = {r.region: r for r in await c.region_statuses()}
            assert list(regs) == ["provm/poland", "provm/uk", "vultr/nl-amsterdam"], "Hetzner left out (ports)"
            assert (regs["provm/poland"].country, regs["provm/poland"].city) == ("PL", "ProVM · Poland")
            fl = await c.list_flavors("provm/poland")
            assert [f.id for f in fl] == ["P1", "P2"] and fl[0].ram_mb == 1024 and fl[0].price.startswith("$7.95/мес")
            flavor, hour = await c.cheapest_plan("provm/poland")
            assert flavor.id == "P1" and abs(hour - 7.95 / 720) < 1e-9
            assert await c.free_slots() == (10, 10)
            job = PurchaseJob("provm/poland", fl[0], "ubuntu_24_04", None, ["57.128.0.0/16"], 1, max_attempts=0,
                              parallel=1, active_timeout=30, boot_volume_gb=10)
            await run_purchase(c, job, lambda j: ORIG_SLEEP(0))
            print("\n".join(job.log))
            assert [k.ipv4 for k in job.kept] == [["57.128.4.4"]], job.log
            assert job.kept[0].admin_pass == "pw-vm-1", "password from the access endpoint"
            assert st["deleted"] == ["svc-0"], "the wrong IP's server is deleted"
            b = st["created"][0]
            assert (b["service_type"], b["provider"], b["plan"], b["location"], b["os"]) == \
                ("vm", "provm", "P1", "provm_019b", "ubuntu_24_04") and b["idempotency_key"]
            assert opened == [("57.128.4.4", "pw-vm-1")], "every port opened on the kept server"
            assert [s.id for s in await c.list_servers()] == ["svc-1"]
            assert await c.free_slots() == (9, 10)
    finally:
        doprax.asyncio.sleep = ORIG_SLEEP
        await srv.close()


def test_doprax():
    orig = doprax.open_ports_over_ssh
    try:
        asyncio.run(scenario())
    finally:
        doprax.open_ports_over_ssh = orig


if __name__ == "__main__":
    test_doprax()
    print("OK")
