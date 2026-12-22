"""Oracle Cloud against a fake OCI API: every request's signature is verified with the API key; subnets from
the published ranges; reserved IP first, VM launched without a public IP and given the reserved one once it
runs; VCN / gateway / route / open security list; out of capacity → next availability domain; cleanup."""
import asyncio
import base64
import io
import itertools
import json
import re
import tempfile
from datetime import datetime

from aiogram.types import Chat, Document, Message, User
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from bot import buyer, db
from bot.buyer import PurchaseJob, _ip_limit, run_purchase
from bot.config import config
from bot.providers import PROVIDERS, RESERVE_PROVIDERS, SUBNET_PROVIDERS, make_client, oracle

ORIG_SLEEP = asyncio.sleep
BOT = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBotBotBotBotBotBotBotBotBotBotBotBotBot vps-buyer-bot"
PRIV = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = PRIV.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                         serialization.NoEncryption()).decode()
TEN = "ocid1.tenancy.oc1..aaaatenancy"
USR = "ocid1.user.oc1..aaaauser"
FP = "12:34:56:78:9a:bc:de:f0:12:34:56:78:9a:bc:de:f0"
PREVIEW = f"[DEFAULT]\nuser={USR}\nfingerprint={FP}\ntenancy={TEN}\nregion=eu-frankfurt-1\nkey_file=<path>\n"
RANGES = {"regions": [{"region": "eu-frankfurt-1", "cidrs": [
    {"cidr": "92.5.0.0/17", "tags": ["OCI"]}, {"cidr": "129.159.0.0/20", "tags": ["OCI"]},
    {"cidr": "134.70.0.0/17", "tags": ["OBJECT_STORAGE"]}]}]}


def fake_oci(public_ips):
    ips = itertools.cycle(public_ips)
    n = itertools.count(1)
    st = {"publicIps": {}, "deleted_ips": [], "instances": {}, "terminated": [], "vcns": {}, "igws": {},
          "subnets": {}, "rt": {"id": "rt1", "routeRules": []},
          "sl": {"id": "sl1", "ingressSecurityRules": [{"protocol": "6", "source": "0.0.0.0/0"}],
                 "egressSecurityRules": []},
          "signed": 0, "ip_limit": None, "launch_ads": [], "conflicts": 2, "launch_limit": False}
    a = web.Application()

    @web.middleware
    async def verify(req, handler):
        if req.path == "/ranges.json":
            return await handler(req)
        auth = req.headers["Authorization"]
        fields = dict(re.findall(r'(\w+)="([^"]*)"', auth))
        assert fields["keyId"] == f"{TEN}/{USR}/{FP}" and fields["algorithm"] == "rsa-sha256"
        names = fields["headers"].split()
        if req.method in ("POST", "PUT"):
            assert {"content-length", "content-type", "x-content-sha256"} <= set(names), names
            body = await req.read()
            import hashlib
            assert req.headers["x-content-sha256"] == base64.b64encode(hashlib.sha256(body).digest()).decode()
        lines = [f"(request-target): {req.method.lower()} {req.raw_path}" if h == "(request-target)"
                 else f"{h}: {req.headers[h]}" for h in names]
        PRIV.public_key().verify(base64.b64decode(fields["signature"]), "\n".join(lines).encode(),
                                 padding.PKCS1v15(), hashes.SHA256())
        st["signed"] += 1
        return await handler(req)
    a.middlewares.append(verify)

    def J(x, status=200, headers=None):
        return web.json_response(x, status=status, headers=headers)

    def err(status, code, msg):
        return J({"code": code, "message": msg}, status)

    a.router.add_get("/ranges.json", lambda r: J(RANGES))
    a.router.add_get("/{region}/limits/20190729/limitValues", lambda r: J([
        {"name": "standard-e4-core-count", "scopeType": "AD", "availabilityDomain": "AD-1", "value": 0},
        {"name": "standard-e4-core-count", "scopeType": "AD", "availabilityDomain": "xx:EU-FRANKFURT-1-AD-2",
         "value": 4},
        {"name": "standard-e4-core-count", "scopeType": "AD", "availabilityDomain": "xx:EU-FRANKFURT-1-AD-3",
         "value": 8},
        {"name": "standard-e4-memory-count", "scopeType": "AD", "value": 64},
        {"name": "standard-a1-core-count", "scopeType": "AD", "value": 0},
        {"name": "vm-standard-e2-1-micro-count", "scopeType": "AD", "value": 2}]
        if r.query["serviceName"] == "compute" and r.query["compartmentId"] == TEN else []))
    ID = "/{region}/id/20160918"
    IA = "/{region}/iaas/20160918"
    a.router.add_get(ID + "/tenancies/" + TEN, lambda r: J({"name": "mytenancy"}))
    a.router.add_get(ID + f"/tenancies/{TEN}/regionSubscriptions", lambda r: J([
        {"regionName": "eu-amsterdam-1", "status": "READY", "isHomeRegion": False},
        {"regionName": "eu-frankfurt-1", "status": "READY", "isHomeRegion": True}]))
    a.router.add_get(ID + "/availabilityDomains", lambda r: J([{"name": "xx:EU-FRANKFURT-1-AD-1"},
                                                                {"name": "xx:EU-FRANKFURT-1-AD-2"},
                                                                {"name": "xx:EU-FRANKFURT-1-AD-3"}]))

    async def shapes(r):
        if not r.query.get("page"):
            return J([{"shape": "VM.Standard.E2.1.Micro"}, {"shape": "VM.Standard.E4.Flex"}],
                     headers={"opc-next-page": "p2"})
        return J([{"shape": "VM.Standard.A1.Flex"}, {"shape": "BM.Standard3.64"}])
    a.router.add_get(IA + "/shapes", shapes)

    async def images(r):
        v = r.query["operatingSystemVersion"]
        assert r.query["shape"] == "VM.Standard.E4.Flex"
        return J([{"id": f"img-{v}-min", "displayName": f"Canonical-Ubuntu-{v}-Minimal-2026"},
                  {"id": f"img-{v}", "displayName": f"Canonical-Ubuntu-{v}-2026"}])
    a.router.add_get(IA + "/images", images)

    # --- network ---
    a.router.add_get(IA + "/vcns", lambda r: J([v for v in st["vcns"].values()
                                                 if v["displayName"] == r.query.get("displayName")]))

    async def vcn_new(r):
        b = await r.json()
        v = {"id": f"vcn{next(n)}", "displayName": b["displayName"], "lifecycleState": "PROVISIONING",
             "defaultRouteTableId": "rt1", "defaultSecurityListId": "sl1"}
        st["vcns"][v["id"]] = v
        return J(v)
    a.router.add_post(IA + "/vcns", vcn_new)

    async def vcn_get(r):
        v = st["vcns"][r.match_info["id"]]
        v["lifecycleState"] = "AVAILABLE"
        return J(v)
    a.router.add_get(IA + "/vcns/{id}", vcn_get)
    a.router.add_get(IA + "/internetGateways", lambda r: J(list(st["igws"].values())))

    async def igw_new(r):
        b = await r.json()
        assert b["isEnabled"] is True
        g = {"id": "igw1", "isEnabled": True, "lifecycleState": "AVAILABLE"}
        st["igws"]["igw1"] = g
        return J(g)
    a.router.add_post(IA + "/internetGateways", igw_new)
    a.router.add_get(IA + "/routeTables/rt1", lambda r: J(st["rt"]))

    async def rt_put(r):
        st["rt"]["routeRules"] = (await r.json())["routeRules"]
        return J(st["rt"])
    a.router.add_put(IA + "/routeTables/rt1", rt_put)
    a.router.add_get(IA + "/securityLists/sl1", lambda r: J(st["sl"]))

    async def sl_put(r):
        st["sl"].update(await r.json())
        return J(st["sl"])
    a.router.add_put(IA + "/securityLists/sl1", sl_put)
    a.router.add_get(IA + "/subnets", lambda r: J(list(st["subnets"].values())))

    async def subnet_new(r):
        b = await r.json()
        assert b["prohibitPublicIpOnVnic"] is False and b["routeTableId"] == "rt1"
        s = {"id": "sub1", "lifecycleState": "AVAILABLE", "prohibitPublicIpOnVnic": False}
        st["subnets"]["sub1"] = s
        return J(s)
    a.router.add_post(IA + "/subnets", subnet_new)
    a.router.add_get(IA + "/subnets/{id}", lambda r: J(st["subnets"][r.match_info["id"]]))

    # --- public IPs ---
    async def ip_new(r):
        b = await r.json()
        assert b["lifetime"] == "RESERVED" and b["compartmentId"] == TEN
        live = [p for p in st["publicIps"].values() if p["id"] not in st["deleted_ips"]]
        if st["ip_limit"] is not None and len(live) >= st["ip_limit"]:
            return err(400, "LimitExceeded", "The following service limits were exceeded: reserved-public-ip-count")
        p = {"id": f"ocid1.publicip.{next(n)}", "ipAddress": next(ips), "lifecycleState": "AVAILABLE"}
        st["publicIps"][p["id"]] = p
        return J(p)
    a.router.add_post(IA + "/publicIps", ip_new)

    async def ip_get(r):
        p = st["publicIps"].get(r.match_info["id"])
        if not p or p["id"] in st["deleted_ips"]:
            return err(404, "NotAuthorizedOrNotFound", "not found")
        return J(p)
    a.router.add_get(IA + "/publicIps/{id}", ip_get)

    async def ip_put(r):
        p = st["publicIps"][r.match_info["id"]]
        p["privateIpId"] = (await r.json())["privateIpId"]
        p["lifecycleState"] = "ASSIGNED"
        return J(p)
    a.router.add_put(IA + "/publicIps/{id}", ip_put)

    async def ip_del(r):
        if r.match_info["id"] in st["deleted_ips"]:
            return err(404, "NotAuthorizedOrNotFound", "not found")
        st["deleted_ips"].append(r.match_info["id"])
        return web.Response(status=204)
    a.router.add_delete(IA + "/publicIps/{id}", ip_del)

    # --- instances ---
    async def launch(r):
        b = await r.json()
        if st["launch_limit"]:
            return err(400, "LimitExceeded", "The limit for this tenancy has been exceeded")
        if st["conflicts"] > 0:  # Oracle's usage counter race: gone after a retry or two
            st["conflicts"] -= 1
            return err(409, "Conflict", "Conflict while inserting the new tenancyUsageAggregatesEntity with "
                                        f"tenancyId: {TEN}, limitName: standard-e4-core-count")
        st["launch_ads"].append(b["availabilityDomain"])
        if b["availabilityDomain"].endswith("AD-3"):
            return err(500, "InternalError", "Out of host capacity.")
        i = {"id": f"ocid1.instance.{next(n)}", "displayName": b["displayName"], "lifecycleState": "PROVISIONING",
             "compartmentId": TEN, "freeformTags": b.get("freeformTags", {}), "body": b, "polls": 0}
        st["instances"][i["id"]] = i
        return J({k: v for k, v in i.items() if k != "body"})
    a.router.add_post(IA + "/instances", launch)

    def inst_json(i):
        return {k: v for k, v in i.items() if k not in ("body", "polls")}

    async def inst_get(r):
        i = st["instances"].get(r.match_info["id"])
        if not i:
            return err(404, "NotAuthorizedOrNotFound", "not found")
        i["polls"] += 1
        if i["polls"] > 1 and i["lifecycleState"] == "PROVISIONING":
            i["lifecycleState"] = "RUNNING"
        return J(inst_json(i))
    a.router.add_get(IA + "/instances/{id}", inst_get)
    a.router.add_get(IA + "/instances", lambda r: J([inst_json(i) for i in st["instances"].values()
                                                      if r.match_info["region"] == "eu-frankfurt-1"]))

    async def inst_del(r):
        i = st["instances"][r.match_info["id"]]
        assert r.query["preserveBootVolume"] == "false"
        i["lifecycleState"] = "TERMINATED"
        st["terminated"].append(i["id"])
        return web.Response(status=204)
    a.router.add_delete(IA + "/instances/{id}", inst_del)

    def att(i):
        return {"instanceId": i["id"], "vnicId": "vnic-" + i["id"], "lifecycleState": "ATTACHED"}

    async def atts(r):
        iid = r.query.get("instanceId")
        return J([att(i) for i in st["instances"].values() if i["lifecycleState"] == "RUNNING"
                  and r.match_info["region"] == "eu-frankfurt-1"
                  and (not iid or i["id"] == iid)])
    a.router.add_get(IA + "/vnicAttachments", atts)

    async def vnic(r):
        iid = r.match_info["id"][len("vnic-"):]
        i = st["instances"][iid]
        pub = None
        if i["body"]["createVnicDetails"]["assignPublicIp"]:
            pub = "129.159.9.9"
        else:
            pid = i["freeformTags"].get("vpsb-ip")
            p = st["publicIps"].get(pid)
            if p and p.get("privateIpId") == "priv-" + iid:
                pub = p["ipAddress"]
        return J({"id": r.match_info["id"], "publicIp": pub, "privateIp": "10.77.0.5"})
    a.router.add_get(IA + "/vnics/{id}", vnic)
    a.router.add_get(IA + "/privateIps", lambda r: J([
        {"id": "priv-" + r.query["vnicId"][len("vnic-"):], "isPrimary": True}]))
    return a, st


async def scenario():
    assert "oracle" in PROVIDERS and "oracle" in RESERVE_PROVIDERS and "oracle" in SUBNET_PROVIDERS
    # credentials: the config preview and the key, in any form
    creds = oracle.parse_config(PREVIEW + "\n" + PEM)
    assert not oracle.missing(creds) and creds["region"] == "eu-frankfurt-1"
    assert oracle.missing(oracle.parse_config(PREVIEW)) == ["key"]
    try:
        oracle.OracleClient(json.dumps({**creds, "key": "-----BEGIN PRIVATE KEY-----\nbad\n-----END PRIVATE KEY-----"}))
        raise AssertionError("broken key accepted")
    except oracle.ProviderError:
        pass

    app, st = fake_oci(["129.159.1.1", "129.159.2.2", "92.5.3.3"])
    srv = TestServer(app)
    await srv.start_server()
    base = str(srv.make_url("/"))
    urls = (base + "{region}/iaas", base + "{region}/id", base + "ranges.json", base + "{region}/limits")
    secret = json.dumps(creds)
    assert type(make_client("oracle", "", secret, "")).__name__ == "OracleClient"
    try:
        async with oracle.OracleClient(secret, *urls) as c:
            assert await c.check() == "mytenancy, домашний регион eu-frankfurt-1"
            regs = await c.region_statuses()
            assert [r.region for r in regs] == ["eu-frankfurt-1", "eu-amsterdam-1"]
            assert regs[0].country == "DE" and regs[0].city == "Франкфурт"
            pools = await c.ip_pools("eu-frankfurt-1")
            assert [p.prefix for p in pools] == ["92.5.0.0/17", "129.159.0.0/20"], pools  # no object storage
            flavors = await c.list_flavors("eu-frankfurt-1")
            ids = [f.id for f in flavors]
            assert ids[0] == "VM.Standard.E2.1.Micro|1|1" and not any("A1" in i for i in ids), ids  # A1 limit is 0
            assert "VM.Standard.E4.Flex|2|16" in ids
            assert not any(i.startswith("BM.") or i.startswith("VM.Standard.E5") for i in ids)
            e4 = next(f for f in flavors if f.id == "VM.Standard.E4.Flex|1|4")
            assert e4.vcpus == 2 and e4.ram_mb == 4096 and "/мес" in e4.price
            flavor, hourly = await c.cheapest_plan("eu-frankfurt-1")
            assert not flavor.id.startswith("VM.Standard.E2.1.Micro") and hourly > 0
            images = await c.list_images("eu-frankfurt-1", e4)
            assert [(i.id, i.name) for i in images] == [("img-24.04", "Ubuntu 24.04"), ("img-22.04", "Ubuntu 22.04")]

            job = PurchaseJob("eu-frankfurt-1", e4, images[0].id, None, ["92.5.0.0/17"], 1, max_attempts=0,
                              parallel=1, active_timeout=30, boot_volume_gb=10, port_parallel=3, bot_key=("k", BOT))
            await run_purchase(c, job, lambda j: ORIG_SLEEP(0))
            assert [k.ipv4[0] for k in job.kept] == ["92.5.3.3"], job.log
            kept = job.kept[0]
            assert kept.admin_pass and len(st["instances"]) == 1
            inst = next(iter(st["instances"].values()))
            body = inst["body"]
            pid = body["freeformTags"]["vpsb-ip"]
            assert st["publicIps"][pid]["ipAddress"] == "92.5.3.3" and st["publicIps"][pid]["privateIpId"]
            assert body["createVnicDetails"] == {"subnetId": "sub1", "assignPublicIp": False}
            assert body["shapeConfig"] == {"ocpus": 1.0, "memoryInGBs": 4.0}
            assert body["sourceDetails"]["bootVolumeSizeInGBs"] == 50
            # AD-1 has a 0 limit for E4: never tried; AD-3 (most room) is full → AD-2
            assert st["launch_ads"][-1].endswith("AD-2") and any(a.endswith("AD-3") for a in st["launch_ads"])
            assert not any(a.endswith("AD-1") for a in st["launch_ads"]), st["launch_ads"]
            script = base64.b64decode(body["metadata"]["user_data"]).decode()
            assert "chpasswd" in script and "nft flush ruleset" in script and BOT in script
            # ufw installed like on a normal Ubuntu (Oracle ships iptables-persistent), check waits for setup
            assert "install ufw" in script and "touch /run/vps-buyer-setup" in script
            assert script.index("install ufw") < script.index("rm -f /run/vps-buyer-setup")
            assert BOT in body["metadata"]["ssh_authorized_keys"]
            # wrong IPs were released; the network lets everything in and routes to the internet
            assert len(st["deleted_ips"]) >= 2 and pid not in st["deleted_ips"]
            assert st["sl"]["ingressSecurityRules"] == [{"protocol": "all", "source": "0.0.0.0/0",
                                                         "sourceType": "CIDR_BLOCK", "isStateless": False}]
            assert st["rt"]["routeRules"][0]["networkEntityId"] == "igw1"
            assert st["signed"] > 10

            live = await c.list_servers()
            assert [(s.id, s.ipv4, s.region) for s in live] == [(kept.id, ["92.5.3.3"], "eu-frankfurt-1")]
            await c.delete_server("eu-frankfurt-1", kept.id)
            assert kept.id in st["terminated"] and pid in st["deleted_ips"]
            await c.delete_server("", kept.id)  # already gone: fine

            assert st["conflicts"] == 0  # the conflicts were retried, not taken for a limit
            from bot.errors import humanize
            e = oracle.OracleClient._error("POST", "/instances", 409, "Conflict",
                                           "Conflict while inserting the new tenancyUsageAggregatesEntity, limit x")
            assert e.status == 429 and "не лимит" in humanize(str(e)), (e.status, humanize(str(e)))
            assert not _ip_limit(e)
            # out of reserved IPs: a limit error the buyer recognises
            # the shape's limit runs out at launch: stop at once with a clear message, release the IP
            st["launch_limit"] = True
            job = PurchaseJob("eu-frankfurt-1", e4, images[0].id, None, ["92.5.0.0/17"], 1, max_attempts=0,
                              parallel=1, active_timeout=30, boot_volume_gb=10, port_parallel=3)
            n_launch = len(st["launch_ads"])
            await asyncio.wait_for(run_purchase(c, job, lambda j: ORIG_SLEEP(0)), 30)
            assert job.error and "во всех зонах" in job.error and not job.kept, job.log
            assert "standard-e4-core-count: AD-1=0, AD-2=4, AD-3=8" in job.error, job.error
            assert len(st["launch_ads"]) == n_launch  # not retried over and over
            live_ips = [p for p in st["publicIps"] if p not in st["deleted_ips"]]
            assert live_ips == [], live_ips
            st["launch_limit"] = False
            st["ip_limit"] = 0
            try:
                await c.create_port("eu-frankfurt-1", None, None)
                raise AssertionError("limit not raised")
            except oracle.ProviderError as e:
                assert _ip_limit(e) and e.status == 400, e
    finally:
        await srv.close()

    # connecting the account: the preview as text and the key as a .pem file, in one go or in parts
    from bot.handlers import accounts
    object.__setattr__(config, "db_path", tempfile.mkdtemp() + "/t.db")
    await db.init_db()
    saved = {}

    async def fake_save(message, state, username, secret_, project):
        saved["secret"] = secret_
    orig_save, accounts._save = accounts._save, fake_save
    try:
        class FakeBot:
            async def download(self, doc):
                return io.BytesIO((PREVIEW + PEM).encode())

        class FakeState:
            async def get_data(self):
                return {"provider": "oracle"}
        user = User(id=1, is_bot=False, first_name="A")
        msg = Message(message_id=1, date=datetime.now(), chat=Chat(id=1, type="private"), from_user=user,
                      document=Document(file_id="f", file_unique_id="u", file_name="oci.txt", file_size=2400))
        await accounts.add_token(msg, FakeState(), FakeBot())
        got = json.loads(saved["secret"])
        assert got["tenancy"] == TEN and got["key"].startswith("-----BEGIN PRIVATE KEY-----")
    finally:
        accounts._save = orig_save


def test_oracle():
    orig = buyer.asyncio.sleep
    oracle.asyncio.sleep = buyer.asyncio.sleep = lambda s: ORIG_SLEEP(0)
    try:
        asyncio.run(scenario())
    finally:
        oracle.asyncio.sleep = buyer.asyncio.sleep = orig


if __name__ == "__main__":
    test_oracle()
    print("OK")
