"""Cherry Servers against a fake API: team/project, locations with stock, subnets from the location's ASN
(RIPEstat, nested prefixes folded), hourly VPS bought until the IP is in the chosen subnets, wrong servers
deleted (also when Cherry refuses while it deploys), first-boot script with password, keys and open ports."""
import asyncio
import base64
import itertools
import tempfile

from aiohttp import web
from aiohttp.test_utils import TestServer

from bot import buyer, db
from bot.buyer import PurchaseJob, run_purchase
from bot.config import config
from bot.providers import PROVIDERS, RESERVE_PROVIDERS, SUBNET_PROVIDERS, cherry, make_client

ORIG_SLEEP = asyncio.sleep
BOT = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBotBotBotBotBotBotBotBotBotBotBotBotBot vps-buyer-bot"
REGIONS = [{"id": 2, "name": "Amsterdam, NL", "slug": "NL-Amsterdam", "region_iso_2": "NL", "bgp": {"asn": 59642}},
           {"id": 3, "name": "Chicago, US", "slug": "US-Chicago", "region_iso_2": "US", "bgp": {"asn": 204770}}]


def plan(slug, title, cpus, gb, disk, hourly, monthly, stock):
    return {"id": 1, "slug": slug, "title": title, "type": "vps", "specs": {
        "cpus": {"count": cpus}, "memory": {"total": gb}, "storage": [{"size": disk}]},
        "pricing": [{"unit": "Monthly", "price": monthly}, {"unit": "Hourly", "price": hourly}],
        "available_regions": [{"slug": s, "stock_qty": q} for s, q in stock.items()]}


PLANS = [plan("B2-2-2gb-40s-shared", "Cloud VPS 2 (Gen 2)", 2, 2, 40, 0.03, 6, {"NL-Amsterdam": 4}),
         plan("B2-1-1gb-20s-shared", "Cloud VPS 1 (Gen 2)", 1, 1, 20, 0.015, 3, {"NL-Amsterdam": 2, "US-Chicago": 0}),
         {**plan("E5-1620v4", "E5-1620v4", 4, 32, 500, 0.2, 100, {"NL-Amsterdam": 3}), "type": "baremetal"}]


def fake_cherry(ips):
    ips = iter(ips)
    n = itertools.count(100)
    st = {"servers": {}, "deleted": [], "refuse_delete": set(), "projects": [], "bodies": []}
    a = web.Application()

    @web.middleware
    async def auth(req, handler):
        if req.path.startswith("/ripe"):
            return await handler(req)
        if req.headers.get("Authorization") != "Bearer tok":
            return web.json_response({"code": 401, "message": "Auth failed"}, status=401)
        return await handler(req)
    a.middlewares.append(auth)
    J = web.json_response

    async def ripe(r):
        assert r.query["resource"] == "AS59642"
        return J({"data": {"prefixes": [{"prefix": "84.32.184.0/22"}, {"prefix": "84.32.184.0/24"},
                                        {"prefix": "195.189.96.0/22"}, {"prefix": "2a06:d380::/32"}]}})
    a.router.add_get("/ripe", ripe)
    a.router.add_get("/v1/teams", lambda r: J([{"id": 7, "name": "myteam", "credit": {
        "account": {"remaining": 20.5, "currency": "EUR"}}}]))
    a.router.add_get("/v1/teams/7/projects", lambda r: J(st["projects"]))

    async def project_new(r):
        p = {"id": 55, "name": (await r.json())["name"]}
        st["projects"].append(p)
        return J(p, status=201)
    a.router.add_post("/v1/teams/7/projects", project_new)
    a.router.add_get("/v1/regions", lambda r: J(REGIONS))
    a.router.add_get("/v1/teams/7/plans", lambda r: J(PLANS))
    a.router.add_get("/v1/plans/{slug}/images", lambda r: J([
        {"name": "Ubuntu 24.04 64bit", "slug": "ubuntu_24_04_64bit"}, {"name": "Debian 12 64bit", "slug": "debian_12_64bit"},
        {"name": "Windows Server 2022", "slug": "windows_2022"}]))

    def srv_json(s):
        return {k: v for k, v in s.items() if k not in ("polls", "body")}

    async def create(r):
        b = await r.json()
        st["bodies"].append(b)
        sid = next(n)
        s = {"id": sid, "hostname": b["hostname"], "state": "pending", "status": "deploying",
             "region": {"slug": b["region"]}, "ip_addresses": [
                 {"address": "2a06::1", "address_family": 6, "type": "primary-ip"},
                 {"address": next(ips), "address_family": 4, "type": "primary-ip"}], "polls": 0}
        st["servers"][sid] = s
        st["refuse_delete"].add(sid)  # the first delete comes while it deploys
        return J(srv_json(s), status=201)
    a.router.add_post("/v1/projects/55/servers", create)

    async def get(r):
        s = st["servers"].get(int(r.match_info["id"]))
        if not s or s["id"] in st["deleted"]:
            return J({"code": 404, "message": "Server not found"}, status=404)
        s["polls"] += 1
        if s["polls"] > 1:
            s["state"], s["status"] = "active", "deployed"
        return J(srv_json(s))
    a.router.add_get("/v1/servers/{id}", get)

    async def delete(r):
        sid = int(r.match_info["id"])
        if sid in st["refuse_delete"]:
            st["refuse_delete"].discard(sid)
            return J({"code": 403, "message": "Server is being deployed"}, status=403)
        if sid in st["deleted"]:
            return J({"code": 404, "message": "Server not found"}, status=404)
        st["deleted"].append(sid)
        return web.Response(status=204)
    a.router.add_delete("/v1/servers/{id}", delete)
    a.router.add_get("/v1/projects/55/servers", lambda r: J([
        srv_json(s) for s in st["servers"].values() if s["id"] not in st["deleted"]]))
    return a, st


async def scenario():
    assert "cherry" in PROVIDERS and "cherry" in SUBNET_PROVIDERS and "cherry" not in RESERVE_PROVIDERS
    app, st = fake_cherry(["46.166.161.2", "84.32.185.7"])
    srv = TestServer(app)
    await srv.start_server()
    api, ripe = str(srv.make_url("/v1")), str(srv.make_url("/ripe")) + "?resource=AS{asn}"
    assert type(make_client("cherry", "", "tok", "")).__name__ == "CherryClient"
    try:
        async with cherry.CherryClient("bad", api, ripe) as c:
            try:
                await c.check()
                raise AssertionError("bad key accepted")
            except cherry.ProviderError as e:
                assert e.status == 401
        async with cherry.CherryClient("tok", api, ripe) as c:
            assert await c.check() == "myteam, баланс €20.50"
            assert st["projects"] == [{"id": 55, "name": "vps-buyer"}]  # made for the bot when there was none
            regs = {r.region: r for r in await c.region_statuses()}
            assert regs["NL-Amsterdam"].available and regs["NL-Amsterdam"].city == "Амстердам"
            assert not regs["US-Chicago"].available and regs["US-Chicago"].country == "US"
            pools = await c.ip_pools("NL-Amsterdam")
            assert [p.prefix for p in pools] == ["84.32.184.0/22", "195.189.96.0/22"], pools
            flavors = await c.list_flavors("NL-Amsterdam")
            assert [f.id for f in flavors] == ["B2-1-1gb-20s-shared", "B2-2-2gb-40s-shared"]  # no bare metal
            assert flavors[0].ram_mb == 1024 and flavors[0].disk_gb == 20 and "€3/мес" in flavors[0].price
            assert "в наличии 2" in flavors[0].price
            assert (await c.cheapest_plan("NL-Amsterdam"))[1] == 0.015
            assert await c.list_flavors("US-Chicago") == []
            images = await c.list_images("NL-Amsterdam", flavors[0])
            assert [i.id for i in images] == ["ubuntu_24_04_64bit", "debian_12_64bit"]

            job = PurchaseJob("NL-Amsterdam", flavors[0], images[0].id, None, ["84.32.184.0/22"], 1, max_attempts=0,
                              parallel=1, active_timeout=30, boot_volume_gb=20, bot_key=("k", BOT))
            await run_purchase(c, job, lambda j: ORIG_SLEEP(0))
            assert [k.ipv4[0] for k in job.kept] == ["84.32.185.7"], job.log
            assert job.kept[0].admin_pass
            await cherry.wait_pending(10)
            assert st["deleted"] == [100], st  # the wrong one, deleted once it let us
            body = st["bodies"][0]
            assert body["cycle"] == "hourly" and body["plan"] == "B2-1-1gb-20s-shared" and body["region"] == "NL-Amsterdam"
            script = base64.b64decode(body["user_data"]).decode()
            assert "chpasswd" in script and "nft flush ruleset" in script and BOT in script

            live = await c.list_servers()
            assert [(s.id, s.ipv4, s.region) for s in live] == [("101", ["84.32.185.7"], "NL-Amsterdam")]
            await c.delete_server("NL-Amsterdam", "101")
            await cherry.wait_pending(10)
            assert 101 in st["deleted"]
            await c.delete_server("", "101")  # already gone: fine
    finally:
        await srv.close()


def test_cherry():
    object.__setattr__(config, "db_path", tempfile.mkdtemp() + "/t.db")
    orig = buyer.asyncio.sleep
    cherry.asyncio.sleep = buyer.asyncio.sleep = lambda s: ORIG_SLEEP(0)
    try:
        asyncio.run(db.init_db())
        asyncio.run(scenario())
    finally:
        cherry.asyncio.sleep = buyer.asyncio.sleep = orig


if __name__ == "__main__":
    test_cherry()
    print("OK")
