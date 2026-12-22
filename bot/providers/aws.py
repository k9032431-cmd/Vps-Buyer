"""Amazon Web Services (EC2) — Query API 2016-11-15 over HTTPS, requests signed with Signature Version 4
(an IAM user's access key: key id + secret). Responses are XML.

Subnets: AWS publishes every range (ip-ranges.json); service "EC2" + region = addresses EC2 hands out there.
Fast mode: an Elastic IP is allocated on its own (AllocateAddress), its address is known at once; a VM is
launched without a public IP and the Elastic IP is associated with it once it runs. Wrong addresses are
released right away. Default limit: 5 Elastic IPs per region.

Network: the region's default VPC (created if missing) and its default subnets (one per availability zone),
a security group "vps-buyer" that lets all traffic in. Images: Canonical's latest Ubuntu AMIs."""
import asyncio
import base64
import datetime as dt
import hashlib
import hmac
import ipaddress
import json as jsonlib
import logging
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import quote, urlencode, urlsplit

import aiohttp

from .base import (Flavor, Image, IpPool, ProviderError, RegionStatus, Server, merge_scripts,
                   open_access_script, ssh_key_script)
from .hostvds import make_password, password_script

log = logging.getLogger(__name__)
EC2_URL = "https://ec2.{region}.amazonaws.com"
STS_URL = "https://sts.amazonaws.com"
RANGES_URL = "https://ip-ranges.amazonaws.com/ip-ranges.json"
EC2_VERSION = "2016-11-15"
HOME = "us-east-1"
NAME = "vps-buyer"
CANONICAL = "099720109477"
RANGES_TTL = 24 * 3600
_RANGES: dict[str, tuple[float, dict[str, list[str]]]] = {}

REGIONS = {
    "us-east-1": ("US", "Вирджиния"), "us-east-2": ("US", "Огайо"), "us-west-1": ("US", "Калифорния"),
    "us-west-2": ("US", "Орегон"), "ca-central-1": ("CA", "Монреаль"), "ca-west-1": ("CA", "Калгари"),
    "eu-central-1": ("DE", "Франкфурт"), "eu-central-2": ("CH", "Цюрих"), "eu-west-1": ("IE", "Ирландия"),
    "eu-west-2": ("GB", "Лондон"), "eu-west-3": ("FR", "Париж"), "eu-north-1": ("SE", "Стокгольм"),
    "eu-south-1": ("IT", "Милан"), "eu-south-2": ("ES", "Испания"), "il-central-1": ("IL", "Тель-Авив"),
    "me-central-1": ("AE", "ОАЭ"), "me-south-1": ("BH", "Бахрейн"), "af-south-1": ("ZA", "Кейптаун"),
    "ap-east-1": ("HK", "Гонконг"), "ap-south-1": ("IN", "Мумбаи"), "ap-south-2": ("IN", "Хайдарабад"),
    "ap-northeast-1": ("JP", "Токио"), "ap-northeast-2": ("KR", "Сеул"), "ap-northeast-3": ("JP", "Осака"),
    "ap-southeast-1": ("SG", "Сингапур"), "ap-southeast-2": ("AU", "Сидней"), "ap-southeast-3": ("ID", "Джакарта"),
    "ap-southeast-4": ("AU", "Мельбурн"), "ap-southeast-5": ("MY", "Малайзия"), "ap-southeast-7": ("TH", "Таиланд"),
    "mx-central-1": ("MX", "Мексика"), "sa-east-1": ("BR", "Сан-Паулу"),
}
# Instance types worth offering: (vCPU, RAM GB, ARM?, approx. on-demand $/hour in the cheapest regions)
TYPES = {
    "t4g.micro": (2, 1, True, 0.0084), "t3a.micro": (2, 1, False, 0.0094), "t3.micro": (2, 1, False, 0.0104),
    "t2.micro": (1, 1, False, 0.0116), "t4g.small": (2, 2, True, 0.0168), "t3a.small": (2, 2, False, 0.0188),
    "t3.small": (2, 2, False, 0.0208), "t3.medium": (2, 4, False, 0.0416),
}
IP_PRICE = 0.005           # $ per hour for every public IPv4 (in use or not)
DISK_GB, DISK_PRICE = 10, 0.08 / 730   # gp3, $ per GB-hour
UBUNTU = [("24.04", "noble-24.04"), ("22.04", "jammy-22.04")]
INSTANCE_LIMIT_CODES = {"VcpuLimitExceeded", "InstanceLimitExceeded", "MaxSpotInstanceCountExceeded"}
CAPACITY_CODES = {"InsufficientInstanceCapacity", "Unsupported", "InsufficientCapacity"}


# ---------- credentials ----------
def parse_credentials(text: str) -> dict:
    """{"key", "secret"} from "AKIA… secret", the IAM CSV file, or our stored JSON."""
    try:
        data = jsonlib.loads(text)
        if isinstance(data, dict) and data.get("key") and data.get("secret"):
            return {"key": data["key"].strip(), "secret": data["secret"].strip()}
    except ValueError:
        pass
    key = re.search(r"\b((?:AKIA|ASIA)[A-Z0-9]{16})\b", text or "")
    secret = [s for s in re.findall(r"(?<![A-Za-z0-9/+=])([A-Za-z0-9/+=]{40})(?![A-Za-z0-9/+=])", text or "")
              if not key or s != key.group(1)]
    if not key or not secret:
        raise ProviderError("AWS: нужны Access key ID (AKIA…) и Secret access key — отправьте их через пробел "
                            "или файл .csv из IAM")
    return {"key": key.group(1), "secret": secret[0]}


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sign_v4(creds: dict, method: str, url: str, body: bytes, region: str, service: str,
            now: dt.datetime | None = None) -> dict:
    """AWS Signature Version 4 headers for a request (host, x-amz-date, content-type signed)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    parts = urlsplit(url)
    ctype = "application/x-www-form-urlencoded; charset=utf-8"
    headers = {"content-type": ctype, "host": parts.netloc, "x-amz-date": amz_date}
    signed = ";".join(sorted(headers))
    query = "&".join(sorted(parts.query.split("&"))) if parts.query else ""
    canonical = "\n".join([method, parts.path or "/", query,
                           "".join(f"{k}:{headers[k]}\n" for k in sorted(headers)), signed,
                           hashlib.sha256(body).hexdigest()])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + creds["secret"]).encode(), day), region), service), "aws4_request")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (f"AWS4-HMAC-SHA256 Credential={creds['key']}/{scope}, SignedHeaders={signed}, "
                                f"Signature={signature}")
    headers.pop("host")  # aiohttp sends the same value
    return headers


def _strip(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def xml_to_py(elem):
    """EC2 XML → dicts / lists ("item" children become a list) / strings."""
    children = list(elem)
    if not children:
        return (elem.text or "").strip()
    if all(_strip(c.tag) == "item" for c in children):
        return [xml_to_py(c) for c in children]
    return {_strip(c.tag): xml_to_py(c) for c in children}


def _items(v) -> list:
    return v if isinstance(v, list) else []


async def ip_ranges(url: str = RANGES_URL) -> dict[str, list[str]]:
    """Region → EC2 public IPv4 ranges (folded); cached for a day."""
    hit = _RANGES.get(url)
    if hit and time.time() - hit[0] < RANGES_TTL:
        return hit[1]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        async with s.get(url) as r:
            r.raise_for_status()
            data = await r.json(content_type=None)
    by_region: dict[str, list] = {}
    for p in data.get("prefixes", []):
        if p.get("service") == "EC2":
            by_region.setdefault(p.get("region", ""), []).append(ipaddress.ip_network(p["ip_prefix"]))
    result = {r: [str(n) for n in ipaddress.collapse_addresses(nets)] for r, nets in by_region.items()}
    _RANGES[url] = (time.time(), result)
    return result


class AWSClient:
    supports_ports = True     # "ports" here are Elastic IPs
    reserves_ips = True
    max_held_ports = 0
    reserve_parallel = 2

    def __init__(self, secret: str, ec2_url: str = EC2_URL, sts_url: str = STS_URL, ranges_url: str = RANGES_URL):
        self.creds = parse_credentials(secret)
        self.ec2_url, self.sts_url, self.ranges_url = ec2_url, sts_url, ranges_url
        self._session: aiohttp.ClientSession | None = None
        self._regions: list[str] | None = None
        self._net: dict[str, tuple[list[tuple[str, str]], str]] = {}   # region → ([(az, subnet)], sg)
        self._ips: dict[str, str] = {}   # allocation id → IP

    async def __aenter__(self):
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        return self

    async def __aexit__(self, *exc):
        if self._session:
            await self._session.close()

    # ---------- requests ----------
    async def _call(self, action: str, params: dict | None = None, region: str = HOME, service: str = "ec2"):
        url = (self.sts_url if service == "sts" else self.ec2_url.format(region=region)).rstrip("/") + "/"
        version = "2011-06-15" if service == "sts" else EC2_VERSION
        form = {"Action": action, "Version": version, **{k: str(v) for k, v in (params or {}).items()
                                                          if v is not None}}
        body = urlencode(form, quote_via=quote).encode()
        sign_region = HOME if service == "sts" else region
        for attempt in range(4):
            headers = sign_v4(self.creds, "POST", url, body, sign_region, service)
            async with self._session.post(url, data=body, headers=headers) as r:
                text = await r.text()
                status = r.status
            try:
                root = ET.fromstring(text) if text.strip() else None
            except ET.ParseError:
                root = None
            if status < 400 and root is not None:
                return xml_to_py(root)
            code, msg = "", text[:200]
            if root is not None:
                err = next((e for e in root.iter() if _strip(e.tag) == "Error"), None)
                if err is not None:
                    d = xml_to_py(err)
                    code, msg = d.get("Code", ""), d.get("Message", "")
            if (status in (500, 503) or code in ("RequestLimitExceeded", "Throttling")) and attempt < 3:
                await asyncio.sleep(3 * (attempt + 1))
                continue
            raise self._error(action, status, code, msg)

    @staticmethod
    def _error(action: str, status: int, code: str, msg: str) -> ProviderError:
        text = f"AWS {action} → {status} {code}: {msg}"
        if code in ("AuthFailure", "InvalidClientTokenId", "SignatureDoesNotMatch", "UnrecognizedClientException"):
            return ProviderError(text + " — неверный ключ доступа", 401)
        if code in ("UnauthorizedOperation", "AccessDenied"):
            return ProviderError(text + " — у IAM-пользователя нет прав на EC2 (нужна AmazonEC2FullAccess)", 403)
        if code in ("OptInRequired", "PendingVerification", "Blocked"):
            return ProviderError(text + " — аккаунт ещё не активирован для EC2 в этом регионе", 403)
        if code == "AddressLimitExceeded":
            return ProviderError(text + " (limit)", 400)
        if code in INSTANCE_LIMIT_CODES:  # our own deletions free it up: wait
            return ProviderError(text, 429)
        if code in CAPACITY_CODES:
            return ProviderError(text, 503)
        if "NotFound" in code:
            return ProviderError(text, 404)
        return ProviderError(text, status if status >= 400 else 400)

    # ---------- account / regions ----------
    async def check(self) -> str:
        who = await self._call("GetCallerIdentity", service="sts")
        account = ((who.get("GetCallerIdentityResult") or {}).get("Account") or "")
        regions = await self._enabled()
        return f"AWS {account[:4]}…{account[-4:]}" + f", регионов: {len(regions)}"

    async def _enabled(self) -> list[str]:
        if self._regions is None:
            data = await self._call("DescribeRegions")
            self._regions = sorted(r["regionName"] for r in _items(data.get("regionInfo")))
        return self._regions

    async def region_statuses(self) -> list[RegionStatus]:
        result = []
        for name in await self._enabled():
            country, city = REGIONS.get(name, ("", name))
            result.append(RegionStatus(name, True, "", None, [], country, city))
        return result

    async def ip_pools(self, region: str) -> list[IpPool]:
        nets = (await ip_ranges(self.ranges_url)).get(region, [])
        return [IpPool(c, None, [c]) for c in nets]

    # ---------- instance types / images ----------
    async def list_flavors(self, region: str) -> list[Flavor]:
        params = {"LocationType": "region"}
        for i, name in enumerate(TYPES, 1):
            params[f"Filter.1.Value.{i}"] = name
        params["Filter.1.Name"] = "instance-type"
        data = await self._call("DescribeInstanceTypeOfferings", params, region)
        offered = {o.get("instanceType") for o in _items(data.get("instanceTypeOfferingSet"))}
        flavors = []
        for name, (cpu, gb, arm, price) in TYPES.items():
            if name not in offered:
                continue
            hourly = price + IP_PRICE + DISK_GB * DISK_PRICE
            flavors.append(Flavor(name, name, cpu, gb * 1024, DISK_GB,
                                  f"≈${hourly * 730:.1f}/мес · ${hourly:.4f}/час (с IP){' · ARM' if arm else ''}"))
        return sorted(flavors, key=lambda f: TYPES[f.id][3])

    async def cheapest_plan(self, region: str) -> tuple[Flavor, float]:
        flavors = await self.list_flavors(region)
        if not flavors:
            raise ProviderError("В этом регионе нет подходящих типов серверов")
        return flavors[0], TYPES[flavors[0].id][3] + IP_PRICE

    async def list_images(self, region: str, flavor: Flavor | None = None) -> list[Image]:
        arch = "arm64" if flavor and TYPES.get(flavor.id, (0, 0, False))[2] else "amd64"
        result = []
        for version, name in UBUNTU:
            data = await self._call("DescribeImages", {
                "Owner.1": CANONICAL, "Filter.1.Name": "name",
                "Filter.1.Value.1": f"ubuntu/images/hvm-ssd*/ubuntu-{name}-{arch}-server-*",
                "Filter.2.Name": "state", "Filter.2.Value.1": "available"}, region)
            images = sorted(_items(data.get("imagesSet")), key=lambda i: i.get("creationDate", ""), reverse=True)
            if images:
                result.append(Image(images[0]["imageId"], f"Ubuntu {version}"))
        return result

    # ---------- network ----------
    async def _network(self, region: str) -> tuple[list[tuple[str, str]], str]:
        if region in self._net:
            return self._net[region]
        vpcs = _items((await self._call("DescribeVpcs", {"Filter.1.Name": "is-default", "Filter.1.Value.1": "true"},
                                        region)).get("vpcSet"))
        if not vpcs:
            vpc = (await self._call("CreateDefaultVpc", {}, region)).get("vpc") or {}
            vpc_id = vpc.get("vpcId")
        else:
            vpc_id = vpcs[0]["vpcId"]
        subnets = []
        for _ in range(30):  # a fresh default VPC gets its subnets within seconds
            data = await self._call("DescribeSubnets", {"Filter.1.Name": "vpc-id", "Filter.1.Value.1": vpc_id,
                                                        "Filter.2.Name": "default-for-az", "Filter.2.Value.1": "true"},
                                    region)
            subnets = [(s.get("availabilityZone", ""), s["subnetId"]) for s in _items(data.get("subnetSet"))]
            if subnets:
                break
            await asyncio.sleep(2)
        if not subnets:
            raise ProviderError("AWS: в регионе нет подсетей VPC по умолчанию", 400)
        groups = _items((await self._call("DescribeSecurityGroups", {
            "Filter.1.Name": "vpc-id", "Filter.1.Value.1": vpc_id,
            "Filter.2.Name": "group-name", "Filter.2.Value.1": NAME}, region)).get("securityGroupInfo"))
        if groups:
            sg = groups[0]["groupId"]
            open_all = any(p.get("ipProtocol") == "-1" and any(r.get("cidrIp") == "0.0.0.0/0"
                                                              for r in _items(p.get("ipRanges")))
                           for p in _items(groups[0].get("ipPermissions")))
        else:
            sg = (await self._call("CreateSecurityGroup", {
                "GroupName": NAME, "GroupDescription": "VPS Buyer: all ports open", "VpcId": vpc_id},
                region)).get("groupId")
            open_all = False
        if not open_all:
            try:
                await self._call("AuthorizeSecurityGroupIngress", {
                    "GroupId": sg, "IpPermissions.1.IpProtocol": "-1",
                    "IpPermissions.1.IpRanges.1.CidrIp": "0.0.0.0/0"}, region)
            except ProviderError as e:
                if "Duplicate" not in str(e):
                    raise
        self._net[region] = (sorted(subnets), sg)
        return self._net[region]

    # ---------- Elastic IPs (fast mode) ----------
    async def create_port(self, region: str, network_id: str | None, subnet_id: str | None) -> tuple[str, str]:
        data = await self._call("AllocateAddress", {
            "Domain": "vpc", "TagSpecification.1.ResourceType": "elastic-ip",
            "TagSpecification.1.Tag.1.Key": NAME, "TagSpecification.1.Tag.1.Value": "1"}, region)
        self._ips[data["allocationId"]] = data.get("publicIp", "")
        return data["allocationId"], data.get("publicIp")

    async def delete_port(self, region: str, port_id: str) -> None:
        try:
            addrs = _items((await self._call("DescribeAddresses", {"AllocationId.1": port_id}, region))
                           .get("addressesSet"))
            assoc = (addrs[0] if addrs else {}).get("associationId")
            if assoc:
                await self._call("DisassociateAddress", {"AssociationId": assoc}, region)
            await self._call("ReleaseAddress", {"AllocationId": port_id}, region)
        except ProviderError as e:
            if e.status != 404 and "NotFound" not in str(e):
                raise

    # ---------- servers ----------
    @staticmethod
    def _tags(inst: dict) -> dict:
        return {t.get("key"): t.get("value") for t in _items(inst.get("tagSet"))}

    def _server(self, inst: dict, region: str) -> Server:
        state = (inst.get("instanceState") or {}).get("name", "")
        status = {"running": "ACTIVE", "terminated": "ERROR", "shutting-down": "ERROR", "stopped": "ERROR",
                  "stopping": "ERROR"}.get(state, "BUILD")
        ip = inst.get("ipAddress")
        return Server(inst["instanceId"], self._tags(inst).get("Name", ""), status, [ip] if ip else [],
                      region=region)

    async def _instance(self, region: str, server_id: str) -> dict:
        data = await self._call("DescribeInstances", {"InstanceId.1": server_id}, region)
        for res in _items(data.get("reservationSet")):
            for inst in _items(res.get("instancesSet")):
                return inst
        raise ProviderError(f"AWS: сервер {server_id} не найден", 404)

    async def create_server(self, region: str, name: str, flavor: Flavor, image_id: str,
                            network_id: str | None, boot_volume_gb: int, port_id: str | None = None,
                            metadata: dict | None = None, ssh_key: str | None = None,
                            extra_keys: list[str] | None = None) -> Server:
        subnets, sg = await self._network(region)
        password = None if ssh_key else make_password()
        keys = ([ssh_key] if ssh_key else []) + list(extra_keys or [])
        script = merge_scripts(password_script(password) if password else open_access_script(False),
                               ssh_key_script(keys) if keys else None)
        params = {
            "ImageId": image_id, "InstanceType": flavor.id, "MinCount": 1, "MaxCount": 1,
            "UserData": base64.b64encode(script.encode()).decode(),
            "NetworkInterface.1.DeviceIndex": 0, "NetworkInterface.1.AssociatePublicIpAddress":
                "false" if port_id else "true",
            "NetworkInterface.1.SecurityGroupId.1": sg,
            "BlockDeviceMapping.1.DeviceName": "/dev/sda1", "BlockDeviceMapping.1.Ebs.VolumeSize":
                max(DISK_GB, boot_volume_gb or 0),
            "BlockDeviceMapping.1.Ebs.VolumeType": "gp3", "BlockDeviceMapping.1.Ebs.DeleteOnTermination": "true",
            "TagSpecification.1.ResourceType": "instance",
            "TagSpecification.1.Tag.1.Key": "Name", "TagSpecification.1.Tag.1.Value": name,
            "TagSpecification.1.Tag.2.Key": NAME, "TagSpecification.1.Tag.2.Value": "1",
        }
        if port_id:
            params.update({"TagSpecification.1.Tag.3.Key": "vpsb-ip", "TagSpecification.1.Tag.3.Value": port_id})
        last: ProviderError | None = None
        for az, subnet in subnets:  # out of capacity / type not sold in this zone: try the next one
            try:
                data = await self._call("RunInstances", {**params, "NetworkInterface.1.SubnetId": subnet}, region)
                inst = _items(data.get("instancesSet"))[0]
                return Server(inst["instanceId"], name, "BUILD", [], password, region=region)
            except ProviderError as e:
                if e.status != 503:
                    raise
                last = e
        raise ProviderError(f"{last or 'AWS: нет мест'} — нет свободных мощностей, попробуйте позже", 429)

    async def get_server(self, region: str, server_id: str) -> Server:
        return self._server(await self._instance(region, server_id), region)

    async def list_servers(self) -> list[Server]:
        async def one(region: str) -> list[Server]:
            try:
                data = await self._call("DescribeInstances", {
                    "Filter.1.Name": "instance-state-name", "Filter.1.Value.1": "pending",
                    "Filter.1.Value.2": "running", "Filter.1.Value.3": "stopping", "Filter.1.Value.4": "stopped"},
                    region)
            except ProviderError as e:
                log.warning("AWS %s: %s", region, e)
                return []
            return [self._server(i, region) for res in _items(data.get("reservationSet"))
                    for i in _items(res.get("instancesSet"))]
        lists = await asyncio.gather(*(one(r) for r in await self._enabled()))
        return [s for lst in lists for s in lst]

    async def delete_server(self, region: str, server_id: str) -> None:
        try:
            inst = await self._instance(region, server_id)
        except ProviderError as e:
            if e.status == 404 or "NotFound" in str(e):
                return
            raise
        ip_id = self._tags(inst).get("vpsb-ip")
        if ip_id:  # an Elastic IP outlives its VM (and is billed): release ours with it
            await self.delete_port(region, ip_id)
        if (inst.get("instanceState") or {}).get("name") in ("terminated", "shutting-down"):
            return
        await self._call("TerminateInstances", {"InstanceId.1": server_id}, region)

    async def wait_ip(self, region: str, server_id: str, timeout: int) -> Server:
        return await self._wait(region, server_id, timeout, need_active=False)

    async def wait_active(self, region: str, server_id: str, timeout: int) -> Server:
        return await self._wait(region, server_id, timeout, need_active=True)

    async def _wait(self, region: str, server_id: str, timeout: int, need_active: bool) -> Server:
        deadline = time.time() + timeout
        while True:
            inst = await self._instance(region, server_id)
            s = self._server(inst, region)
            ip_id = self._tags(inst).get("vpsb-ip")
            if ip_id and s.status == "ACTIVE" and not s.ipv4:
                try:  # give the running VM its Elastic IP
                    await self._call("AssociateAddress", {"AllocationId": ip_id, "InstanceId": server_id}, region)
                except ProviderError as e:
                    log.warning("AWS: associating Elastic IP failed: %s", e)
            elif s.ipv4 and (s.status == "ACTIVE" or not need_active):
                return s
            if s.status == "ERROR" or time.time() > deadline:
                s.status = s.status if s.status == "ERROR" else "TIMEOUT"
                return s
            await asyncio.sleep(3)
