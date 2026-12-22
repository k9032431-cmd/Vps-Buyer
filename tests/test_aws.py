"""AWS EC2 against a fake Query API (XML): SigV4 checked on every request; credentials from text or the IAM
CSV; EC2 ranges per region; Elastic IP first, VM launched without a public IP in the default VPC with an
all-open security group, Elastic IP associated once it runs; capacity → next zone; limits; cleanup."""
import asyncio
import base64
import datetime as dt
import itertools
import re
from urllib.parse import parse_qsl
from xml.sax.saxutils import escape

from aiohttp import web
from aiohttp.test_utils import TestServer

from bot import buyer
from bot.buyer import PurchaseJob, _ip_limit, run_purchase
from bot.providers import PROVIDERS, RESERVE_PROVIDERS, SUBNET_PROVIDERS, aws, make_client

ORIG_SLEEP = asyncio.sleep
BOT = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBotBotBotBotBotBotBotBotBotBotBotBotBot vps-buyer-bot"
KEY, SECRET = "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
CSV = f"Access key ID,Secret access key\n{KEY},{SECRET}\n"
RANGES = {"prefixes": [
    {"ip_prefix": "18.192.0.0/15", "region": "eu-central-1", "service": "EC2"},
    {"ip_prefix": "18.192.0.0/15", "region": "eu-central-1", "service": "AMAZON"},
    {"ip_prefix": "3.120.0.0/14", "region": "eu-central-1", "service": "EC2"},
    {"ip_prefix": "3.121.0.0/16", "region": "eu-central-1", "service": "EC2"},
    {"ip_prefix": "52.95.0.0/16", "region": "eu-central-1", "service": "S3"},
    {"ip_prefix": "44.192.0.0/11", "region": "us-east-1", "service": "EC2"}]}


def xml(tag, val) -> str:
    if isinstance(val, dict):
        inner = "".join(xml(k, v) for k, v in val.items())
    elif isinstance(val, list):
        inner = "".join(xml("item", v) for v in val)
    else:
        inner = escape(str(val))
    return f"<{tag}>{inner}</{tag}>"


def fake_ec2(ips):
    ips = itertools.cycle(ips)
    n = itertools.count(1)
    st = {"addrs": {}, "released": [], "instances": {}, "terminated": [], "sg_rules": [], "vpc": None,
          "subnet_polls": 0, "run_subnets": [], "runs": [], "addr_limit": None, "vcpu_limit": False, "signed": 0}
    a = web.Application()
    NS = 'xmlns="http://ec2.amazonaws.com/doc/2016-11-15/"'

    def ok(action, body):
        return web.Response(text=f'<{action}Response {NS}>' + "".join(xml(k, v) for k, v in body.items())
                            + f"</{action}Response>", content_type="text/xml")

    def err(code, msg, status=400):
        return web.Response(text=f"<Response><Errors><Error><Code>{code}</Code><Message>{escape(msg)}</Message>"
                                 f"</Error></Errors><RequestID>x</RequestID></Response>", status=status,
                            content_type="text/xml")

    def inst_xml(i):
        return {"instanceId": i["id"], "instanceState": {"name": i["state"]},
                "tagSet": [{"key": k, "value": v} for k, v in i["tags"].items()],
                **({"ipAddress": i["ip"]} if i.get("ip") else {})}

    async def handle(req):
        body = await req.read()
        m = re.match(r"AWS4-HMAC-SHA256 Credential=([^/]+)/(\d{8})/([^/]+)/([^/]+)/aws4_request, "
                     r"SignedHeaders=([^,]+), Signature=(\w+)", req.headers["Authorization"])
        assert m and m.group(1) == KEY, req.headers["Authorization"]
        now = dt.datetime.strptime(req.headers["x-amz-date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)
        again = aws.sign_v4({"key": KEY, "secret": SECRET}, "POST", str(req.url), body, m.group(3), m.group(4), now)
        if again["authorization"] != req.headers["Authorization"]:
            return err("AuthFailure", "AWS was not able to validate the provided access credentials", 401)
        st["signed"] += 1
        p = dict(parse_qsl(body.decode()))
        action = p["Action"]
        region = req.match_info.get("region", "us-east-1")
        if action == "GetCallerIdentity":
            assert m.group(4) == "sts"
            return ok(action, {"GetCallerIdentityResult": {"Account": "123456789012", "Arn": "arn:aws:iam::x"}})
        if action == "DescribeRegions":
            return ok(action, {"regionInfo": [{"regionName": "eu-central-1"}, {"regionName": "us-east-1"}]})
        if action == "DescribeInstanceTypeOfferings":
            asked = {v for k, v in p.items() if k.startswith("Filter.1.Value.")}
            assert {"t3.micro", "t4g.micro"} <= asked and p["LocationType"] == "region"
            return ok(action, {"instanceTypeOfferingSet": [{"instanceType": t} for t in ("t3.small", "t3.micro",
                                                                                          "t4g.micro")]})
        if action == "DescribeImages":
            assert p["Owner.1"] == aws.CANONICAL
            pat = p["Filter.1.Value.1"]
            ver = "24.04" if "noble" in pat else "22.04"
            arch = "arm64" if "arm64" in pat else "amd64"
            return ok(action, {"imagesSet": [
                {"imageId": f"ami-{ver}-{arch}-old", "creationDate": "2025-01-01T00:00:00.000Z"},
                {"imageId": f"ami-{ver}-{arch}", "creationDate": "2026-12-01T00:00:00.000Z"}]})
        if action == "DescribeVpcs":
            return ok(action, {"vpcSet": [{"vpcId": st["vpc"]}] if st["vpc"] else []})
        if action == "CreateDefaultVpc":
            st["vpc"] = "vpc-1"
            return ok(action, {"vpc": {"vpcId": "vpc-1"}})
        if action == "DescribeSubnets":
            st["subnet_polls"] += 1
            subs = [{"subnetId": "subnet-b", "availabilityZone": "eu-central-1b"},
                    {"subnetId": "subnet-a", "availabilityZone": "eu-central-1a"}]
            return ok(action, {"subnetSet": subs if st["subnet_polls"] > 1 else []})
        if action == "DescribeSecurityGroups":
            return ok(action, {"securityGroupInfo": [{"groupId": "sg-1", "ipPermissions": []}]
                                if st.get("sg") else []})
        if action == "CreateSecurityGroup":
            st["sg"] = True
            return ok(action, {"groupId": "sg-1"})
        if action == "AuthorizeSecurityGroupIngress":
            st["sg_rules"].append(p)
            return ok(action, {"return": "true"})
        if action == "AllocateAddress":
            assert p["Domain"] == "vpc"
            live = [x for x in st["addrs"] if x not in st["released"]]
            if st["addr_limit"] is not None and len(live) >= st["addr_limit"]:
                return err("AddressLimitExceeded", "The maximum number of addresses has been reached.")
            aid = f"eipalloc-{next(n)}"
            st["addrs"][aid] = {"ip": next(ips), "assoc": None}
            return ok(action, {"publicIp": st["addrs"][aid]["ip"], "allocationId": aid, "domain": "vpc"})
        if action == "DescribeAddresses":
            aid = p["AllocationId.1"]
            if aid not in st["addrs"] or aid in st["released"]:
                return err("InvalidAllocationID.NotFound", "not found")
            ad = st["addrs"][aid]
            return ok(action, {"addressesSet": [{"allocationId": aid, "publicIp": ad["ip"],
                                                 **({"associationId": ad["assoc"]} if ad["assoc"] else {})}]})
        if action == "DisassociateAddress":
            for ad in st["addrs"].values():
                if ad["assoc"] == p["AssociationId"]:
                    ad["assoc"] = None
                    for i in st["instances"].values():
                        if i.get("ip") == ad["ip"]:
                            i["ip"] = None
            return ok(action, {"return": "true"})
        if action == "ReleaseAddress":
            if st["addrs"][p["AllocationId"]]["assoc"]:
                return err("InvalidIPAddress.InUse", "Address is in use")
            st["released"].append(p["AllocationId"])
            return ok(action, {"return": "true"})
        if action == "RunInstances":
            st["runs"].append(p)
            st["run_subnets"].append(p["NetworkInterface.1.SubnetId"])
            if st["vcpu_limit"]:
                return err("VcpuLimitExceeded", "You have requested more vCPU capacity than your current vCPU "
                                                "limit of 1 allows")
            if p["NetworkInterface.1.SubnetId"] == "subnet-a":
                return err("InsufficientInstanceCapacity", "We currently do not have sufficient t3.micro capacity")
            iid = f"i-{next(n):04d}"
            tags = {p[f"TagSpecification.1.Tag.{k}.Key"]: p[f"TagSpecification.1.Tag.{k}.Value"]
                    for k in range(1, 4) if f"TagSpecification.1.Tag.{k}.Key" in p}
            ip = None if p["NetworkInterface.1.AssociatePublicIpAddress"] == "false" else "3.3.3.3"
            st["instances"][iid] = {"id": iid, "state": "pending", "tags": tags, "ip": ip, "polls": 0}
            return ok(action, {"reservationId": "r-1", "instancesSet": [inst_xml(st["instances"][iid])]})
        if action == "DescribeInstances":
            if "InstanceId.1" in p:
                i = st["instances"].get(p["InstanceId.1"])
                if not i:
                    return err("InvalidInstanceID.NotFound", "not found")
                i["polls"] += 1
                if i["state"] == "pending" and i["polls"] > 1:
                    i["state"] = "running"
                found = [i]
            else:
                states = {v for k, v in p.items() if k.startswith("Filter.1.Value.")}
                found = [i for i in st["instances"].values() if i["state"] in states and region == "eu-central-1"]
            return ok(action, {"reservationSet": [{"reservationId": "r-1",
                                                   "instancesSet": [inst_xml(i) for i in found]}] if found else []})
        if action == "AssociateAddress":
            i = st["instances"][p["InstanceId"]]
            assert i["state"] == "running"
            ad = st["addrs"][p["AllocationId"]]
            ad["assoc"] = f"eipassoc-{p['AllocationId']}"
            i["ip"] = ad["ip"]
            return ok(action, {"associationId": ad["assoc"]})
        if action == "TerminateInstances":
            st["instances"][p["InstanceId.1"]]["state"] = "shutting-down"
            st["terminated"].append(p["InstanceId.1"])
            return ok(action, {"instancesSet": []})
        raise AssertionError(f"unexpected action {action}")

    a.router.add_post("/sts/", handle)
    a.router.add_post("/{region}/", handle)
    a.router.add_get("/ranges.json", lambda r: web.json_response(RANGES))
    return a, st


async def scenario():
    assert "aws" in PROVIDERS and "aws" in RESERVE_PROVIDERS and "aws" in SUBNET_PROVIDERS
    assert aws.parse_credentials(CSV) == {"key": KEY, "secret": SECRET}
    assert aws.parse_credentials(f"  {KEY}   {SECRET} ") == {"key": KEY, "secret": SECRET}
    try:
        aws.parse_credentials("hello")
        raise AssertionError("garbage accepted")
    except aws.ProviderError:
        pass
    app, st = fake_ec2(["3.120.1.1", "3.120.2.2", "18.192.5.5"])
    srv = TestServer(app)
    await srv.start_server()
    base = str(srv.make_url("/"))
    urls = (base + "{region}", base + "sts", base + "ranges.json")
    assert type(make_client("aws", "", CSV, "")).__name__ == "AWSClient"
    try:
        async with aws.AWSClient(CSV, *urls) as c:
            assert await c.check() == "AWS 1234…9012, регионов: 2"
            regs = await c.region_statuses()
            assert [(r.region, r.country, r.city) for r in regs] == [("eu-central-1", "DE", "Франкфурт"),
                                                                    ("us-east-1", "US", "Вирджиния")]
            pools = await c.ip_pools("eu-central-1")
            assert [p.prefix for p in pools] == ["3.120.0.0/14", "18.192.0.0/15"], pools  # EC2 only, folded
            flavors = await c.list_flavors("eu-central-1")
            assert [f.id for f in flavors] == ["t4g.micro", "t3.micro", "t3.small"], flavors
            t3 = flavors[1]
            assert t3.ram_mb == 1024 and "(с IP)" in t3.price and "ARM" in flavors[0].price
            assert [i.id for i in await c.list_images("eu-central-1", t3)] == ["ami-24.04-amd64", "ami-22.04-amd64"]
            assert (await c.list_images("eu-central-1", flavors[0]))[0].id == "ami-24.04-arm64"

            job = PurchaseJob("eu-central-1", t3, "ami-24.04-amd64", None, ["18.192.0.0/15"], 1, max_attempts=0,
                              parallel=1, active_timeout=30, boot_volume_gb=10, port_parallel=3, bot_key=("k", BOT))
            await run_purchase(c, job, lambda j: ORIG_SLEEP(0))
            assert [k.ipv4[0] for k in job.kept] == ["18.192.5.5"], job.log
            kept = job.kept[0]
            assert kept.admin_pass
            run = st["runs"][-1]
            aid = run["TagSpecification.1.Tag.3.Value"]
            assert st["addrs"][aid]["ip"] == "18.192.5.5" and st["addrs"][aid]["assoc"]
            assert run["NetworkInterface.1.AssociatePublicIpAddress"] == "false"
            assert run["NetworkInterface.1.SecurityGroupId.1"] == "sg-1" and run["InstanceType"] == "t3.micro"
            assert run["BlockDeviceMapping.1.Ebs.VolumeSize"] == "10"
            assert st["run_subnets"][:2] == ["subnet-a", "subnet-b"]  # zone a full → zone b
            script = base64.b64decode(run["UserData"]).decode()
            assert "chpasswd" in script and "nft flush ruleset" in script and BOT in script
            assert st["vpc"] == "vpc-1"  # no default VPC → created
            assert st["sg_rules"][0]["IpPermissions.1.IpProtocol"] == "-1"
            assert st["sg_rules"][0]["IpPermissions.1.IpRanges.1.CidrIp"] == "0.0.0.0/0"
            assert len(st["released"]) >= 2 and aid not in st["released"]  # wrong IPs released at once

            live = await c.list_servers()
            assert [(s.id, s.ipv4, s.region) for s in live] == [(kept.id, ["18.192.5.5"], "eu-central-1")]
            await c.delete_server("eu-central-1", kept.id)
            assert kept.id in st["terminated"] and aid in st["released"]  # disassociated, then released
            await c.delete_server("eu-central-1", "i-9999")  # already gone: fine

            # Elastic IP limit: an error the buyer recognises as a limit
            st["addr_limit"] = 0
            try:
                await c.create_port("eu-central-1", None, None)
                raise AssertionError("limit not raised")
            except aws.ProviderError as e:
                assert _ip_limit(e) and e.status == 400, e
            # vCPU limit at launch: "wait for a free slot", not a hard stop
            st["vcpu_limit"] = True
            try:
                await c.create_server("eu-central-1", "x", t3, "ami-1", None, 10, port_id=None)
                raise AssertionError("vcpu limit not raised")
            except aws.ProviderError as e:
                assert e.status == 429, e
        async with aws.AWSClient(f"{KEY} {'x' * 40}", *urls) as bad:
            try:
                await bad.check()
                raise AssertionError("bad secret accepted")
            except aws.ProviderError as e:
                assert e.status == 401 and "неверный ключ" in str(e), e
    finally:
        await srv.close()


def test_aws():
    orig = buyer.asyncio.sleep
    aws.asyncio.sleep = buyer.asyncio.sleep = lambda s: ORIG_SLEEP(0)
    try:
        asyncio.run(scenario())
    finally:
        aws.asyncio.sleep = buyer.asyncio.sleep = orig


if __name__ == "__main__":
    test_aws()
    print("OK")
