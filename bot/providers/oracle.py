"""Oracle Cloud Infrastructure (OCI) — Core Services API 20160918, requests signed with the user's API key
(HTTP Signatures, rsa-sha256: keyId "tenancy/user/fingerprint").

Credentials: the "Configuration file preview" Oracle shows after adding an API key (user, fingerprint,
tenancy, region) plus the private key (.pem). Everything is created in the root compartment (the tenancy).

Subnets: Oracle publishes every public range by region (public_ip_ranges.json, tag "OCI" = compute).
Fast mode: a Reserved Public IP is created on its own, its address is known at once; a VM is launched
without a public IP and the reserved one is assigned to its primary private IP once it runs. Wrong
addresses are released right away.

Network: one VCN "vps-buyer" per region with an internet gateway, a public subnet and a security list that
lets all traffic in; the first-boot script also clears the image's own iptables rules."""
import asyncio
import base64
import email.utils
import hashlib
import ipaddress
import json as jsonlib
import logging
import re
import secrets
import time
from urllib.parse import quote, urlencode, urlsplit

import aiohttp
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from yarl import URL

from .base import (OPEN_PORTS, Flavor, Image, IpPool, ProviderError, RegionStatus, Server, merge_scripts, open_access_script,
                   ssh_key_script)
from .hostvds import make_password, password_script

log = logging.getLogger(__name__)
IAAS_URL = "https://iaas.{region}.oraclecloud.com"
IDENTITY_URL = "https://identity.{region}.oraclecloud.com"
LIMITS_URL = "https://limits.{region}.oci.oraclecloud.com"
RANGES_URL = "https://docs.oracle.com/en-us/iaas/tools/public_ip_ranges.json"
API = "/20160918"
LIMITS_API = "/20190729"
# compute limit (OCPUs, or instances for Micro) that each offered shape counts against
SHAPE_LIMITS = {"VM.Standard.E2.1.Micro": re.compile(r"micro.*count$"),
                "VM.Standard.A1.Flex": re.compile(r"^standard-a1-core-count$"),
                "VM.Standard.E4.Flex": re.compile(r"^standard-e4-core-count$"),
                "VM.Standard.E5.Flex": re.compile(r"^standard-e5-core-count$"),
                "VM.Standard3.Flex": re.compile(r"^standard3-core-count$")}
LIMIT_HELP = ("Oracle Console → Governance → Limits, Quotas and Usage (сервис Compute) → "
              "Request a service limit increase")
NAME = "vps-buyer"
VCN_CIDR, SUBNET_CIDR = "10.77.0.0/16", "10.77.0.0/24"
RANGES_TTL = 24 * 3600
_RANGES: dict[str, tuple[float, dict[str, list[str]]]] = {}

REGIONS = {
    "us-ashburn-1": ("US", "Эшберн"), "us-phoenix-1": ("US", "Финикс"), "us-sanjose-1": ("US", "Сан-Хосе"),
    "us-chicago-1": ("US", "Чикаго"), "ca-toronto-1": ("CA", "Торонто"), "ca-montreal-1": ("CA", "Монреаль"),
    "eu-frankfurt-1": ("DE", "Франкфурт"), "eu-amsterdam-1": ("NL", "Амстердам"), "uk-london-1": ("GB", "Лондон"),
    "uk-cardiff-1": ("GB", "Кардифф"), "eu-zurich-1": ("CH", "Цюрих"), "eu-milan-1": ("IT", "Милан"),
    "eu-paris-1": ("FR", "Париж"), "eu-marseille-1": ("FR", "Марсель"), "eu-stockholm-1": ("SE", "Стокгольм"),
    "eu-madrid-1": ("ES", "Мадрид"), "eu-madrid-3": ("ES", "Мадрид-3"), "eu-dublin-3": ("IE", "Дублин"),
    "eu-jovanovac-1": ("RS", "Йовановац"), "il-jerusalem-1": ("IL", "Иерусалим"),
    "me-jeddah-1": ("SA", "Джидда"), "me-riyadh-1": ("SA", "Эр-Рияд"), "me-dubai-1": ("AE", "Дубай"),
    "me-abudhabi-1": ("AE", "Абу-Даби"), "af-johannesburg-1": ("ZA", "Йоханнесбург"),
    "af-casablanca-1": ("MA", "Касабланка"), "ap-tokyo-1": ("JP", "Токио"), "ap-osaka-1": ("JP", "Осака"),
    "ap-seoul-1": ("KR", "Сеул"), "ap-chuncheon-1": ("KR", "Чхунчхон"), "ap-mumbai-1": ("IN", "Мумбаи"),
    "ap-hyderabad-1": ("IN", "Хайдарабад"), "ap-delhi-1": ("IN", "Дели"), "ap-singapore-1": ("SG", "Сингапур"),
    "ap-singapore-2": ("SG", "Сингапур-2"), "ap-batam-1": ("ID", "Батам"), "ap-kulai-1": ("MY", "Кулай"),
    "ap-sydney-1": ("AU", "Сидней"), "ap-melbourne-1": ("AU", "Мельбурн"), "sa-saopaulo-1": ("BR", "Сан-Паулу"),
    "sa-vinhedo-1": ("BR", "Виньеду"), "sa-riodejaneiro-2": ("BR", "Рио-де-Жанейро"),
    "sa-santiago-1": ("CL", "Сантьяго"), "sa-valparaiso-1": ("CL", "Вальпараисо"), "sa-bogota-1": ("CO", "Богота"),
    "mx-queretaro-1": ("MX", "Керетаро"), "mx-monterrey-1": ("MX", "Монтеррей"),
}
# Shapes worth offering: (price per OCPU-hour, per GB-hour, vCPUs per OCPU, [(ocpus, GB)]), approximate list
# prices in $. A fixed shape has no shapeConfig.
SHAPES = {
    "VM.Standard.E2.1.Micro": (0.0, 0.0, 2, [(1, 1)]),                  # Always Free
    "VM.Standard.A1.Flex": (0.01, 0.0015, 1, [(1, 6), (2, 12), (4, 24)]),  # Ampere ARM
    "VM.Standard.E4.Flex": (0.025, 0.0015, 2, [(1, 2), (1, 4), (1, 8), (2, 16)]),
    "VM.Standard.E5.Flex": (0.03, 0.002, 2, [(1, 4), (1, 8), (2, 16)]),
    "VM.Standard3.Flex": (0.04, 0.0015, 2, [(1, 4), (2, 16)]),
}
FIXED = {"VM.Standard.E2.1.Micro"}
BOOT_GB = 50
BOOT_PRICE = 0.0255 / 730   # $ per GB-hour of block volume
OS_IMAGES = [("Canonical Ubuntu", "24.04"), ("Canonical Ubuntu", "22.04")]
CONFIG_KEYS = ("user", "fingerprint", "tenancy", "region")


# ---------- credentials ----------
def parse_config(text: str) -> dict:
    """Fields found in a piece of the Oracle config preview and/or a PEM private key."""
    found = {}
    for key in CONFIG_KEYS:
        m = re.search(rf"(?m)^\s*{key}\s*=\s*(\S+)\s*$", text or "")
        if m:
            found[key] = m.group(1)
    m = re.search(r"-----BEGIN (?:RSA )?PRIVATE KEY-----.+?-----END (?:RSA )?PRIVATE KEY-----", text or "", re.S)
    if m:
        found["key"] = m.group(0).strip()
    return found


def missing(creds: dict) -> list[str]:
    return [k for k in (*CONFIG_KEYS, "key") if not creds.get(k)]


def load_credentials(secret: str) -> dict:
    try:
        creds = jsonlib.loads(secret)
        if not isinstance(creds, dict):
            raise ValueError
    except ValueError:
        creds = parse_config(secret)
    if missing(creds):
        raise ProviderError("Oracle: нужны user, fingerprint, tenancy, region и закрытый ключ (.pem) — "
                            f"не хватает: {', '.join(missing(creds))}")
    try:
        serialization.load_pem_private_key(creds["key"].encode(), password=None)
    except (ValueError, TypeError) as e:
        raise ProviderError(f"Oracle: закрытый ключ не читается ({e}). Нужен ключ без пароля.") from None
    return creds


def sign_headers(creds: dict, private_key, method: str, url: str, body: bytes | None, now: float | None = None) -> dict:
    """OCI request signature (draft-cavage HTTP Signatures, rsa-sha256)."""
    parts = urlsplit(url)
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    headers = {"date": email.utils.formatdate(now, usegmt=True), "host": parts.netloc}
    names = ["date", "(request-target)", "host"]
    if method in ("POST", "PUT", "PATCH"):
        body = body or b""
        headers["content-type"] = "application/json"
        headers["content-length"] = str(len(body))
        headers["x-content-sha256"] = base64.b64encode(hashlib.sha256(body).digest()).decode()
        names += ["content-length", "content-type", "x-content-sha256"]
    lines = [f"(request-target): {method.lower()} {target}" if n == "(request-target)" else f"{n}: {headers[n]}"
             for n in names]
    signature = base64.b64encode(private_key.sign("\n".join(lines).encode(), padding.PKCS1v15(),
                                                  hashes.SHA256())).decode()
    key_id = f"{creds['tenancy']}/{creds['user']}/{creds['fingerprint']}"
    headers["authorization"] = (f'Signature version="1",keyId="{key_id}",algorithm="rsa-sha256",'
                                f'headers="{" ".join(names)}",signature="{signature}"')
    headers.pop("host")  # aiohttp sets the same value itself
    return headers


async def ip_ranges(url: str = RANGES_URL) -> dict[str, list[str]]:
    """Region → compute ("OCI") public CIDRs; cached for a day."""
    hit = _RANGES.get(url)
    if hit and time.time() - hit[0] < RANGES_TTL:
        return hit[1]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
        async with s.get(url) as r:
            r.raise_for_status()
            data = await r.json(content_type=None)
    result = {reg["region"]: [c["cidr"] for c in reg.get("cidrs", []) if "OCI" in c.get("tags", [])]
              for reg in data.get("regions", [])}
    _RANGES[url] = (time.time(), result)
    return result


CONFLICT_RETRIES = 6
# Oracle's Ubuntu images ship iptables-persistent with Oracle's own REJECT rules instead of ufw. Install ufw
# like on any other Ubuntu (apt removes iptables-persistent and its rules with it), leave it switched off, and
# clear the rules again afterwards. The working check waits for this to finish (see base.SETUP_MARK).
UFW_SETUP = [
    "command -v ufw >/dev/null 2>&1 || { export DEBIAN_FRONTEND=noninteractive; "
    "apt-get -o DPkg::Lock::Timeout=300 -qq update; apt-get -o DPkg::Lock::Timeout=300 -y -qq install ufw; "
    "} >/var/log/vps-buyer-ufw.log 2>&1",
    *OPEN_PORTS,
]


def _usage_conflict(status: int, code: str, msg: str) -> bool:
    """409 "Conflict while inserting the new tenancyUsageAggregatesEntity…": a race inside Oracle."""
    low = (msg or "").lower()
    return (status == 409 or code == "Conflict") and ("usageaggregate" in low or "conflict while inserting" in low)


def _flavor_id(shape: str, ocpus: int, gb: int) -> str:
    return f"{shape}|{ocpus}|{gb}"


class OracleClient:
    supports_ports = True     # "ports" here are Reserved Public IPs
    reserves_ips = True
    max_held_ports = 0
    reserve_parallel = 1      # parallel creates race in Oracle's usage counter (409 Conflict)

    def __init__(self, secret: str, iaas_url: str = IAAS_URL, identity_url: str = IDENTITY_URL,
                 ranges_url: str = RANGES_URL, limits_url: str = LIMITS_URL):
        self.creds = load_credentials(secret)
        self.tenancy = self.creds["tenancy"]
        self.home = self.creds["region"]
        self._key = serialization.load_pem_private_key(self.creds["key"].encode(), password=None)
        self.iaas_url, self.identity_url, self.ranges_url = iaas_url, identity_url, ranges_url
        self.limits_url = limits_url
        self._session: aiohttp.ClientSession | None = None
        self._net: dict[str, str] = {}           # region → subnet id
        self._ads: dict[str, list[str]] = {}
        self._regions: list[str] | None = None
        self._limits: dict[str, list[dict]] = {}

    async def __aenter__(self):
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        return self

    async def __aexit__(self, *exc):
        if self._session:
            await self._session.close()

    # ---------- requests ----------
    def _base(self, service: str, region: str | None) -> str:
        tpl = {"iaas": self.iaas_url, "limits": self.limits_url}.get(service, self.identity_url)
        return tpl.format(region=region or self.home).rstrip("/") + (LIMITS_API if service == "limits" else API)

    async def _request(self, method: str, path: str, json: dict | None = None, params: dict | None = None,
                       region: str | None = None, service: str = "iaas", full: bool = False):
        url = self._base(service, region) + path
        if params:
            url += "?" + urlencode({k: v for k, v in params.items() if v is not None}, quote_via=quote)
        body = jsonlib.dumps(json).encode() if json is not None else (b"" if method in ("POST", "PUT") else None)
        for attempt in range(CONFLICT_RETRIES):
            headers = sign_headers(self.creds, self._key, method, url, body)
            async with self._session.request(method, URL(url, encoded=True), data=body, headers=headers) as r:
                text = await r.text()
                nxt = r.headers.get("opc-next-page")
            data = None
            if text:
                try:
                    data = jsonlib.loads(text)
                except ValueError:
                    data = None
            if r.status < 400:
                return (data, nxt) if full else data
            code = (data or {}).get("code", "") if isinstance(data, dict) else ""
            msg = (data or {}).get("message", "") if isinstance(data, dict) else text[:200]
            if (r.status == 429 or code == "TooManyRequests") and attempt < 3:
                await asyncio.sleep(3 * (attempt + 1))
                continue
            if _usage_conflict(r.status, code, msg) and attempt < CONFLICT_RETRIES - 1:
                # Oracle's limits service lost a race updating the tenancy's usage counter: a short-lived
                # error, the same request goes through a few seconds later
                await asyncio.sleep(4 * (attempt + 1))
                continue
            raise self._error(method, path, r.status, code, msg)

    @staticmethod
    def _error(method: str, path: str, status: int, code: str, msg: str) -> ProviderError:
        text = f"Oracle {method} {path.split('?')[0]} → {status} {code}: {msg}"
        low = msg.lower()
        if _usage_conflict(status, code, msg):  # still busy after retries: try again later, not a limit
            return ProviderError(text + " (usageaggregates: Oracle занят, повторю позже)", 429)
        if status == 401 or code == "NotAuthenticated":
            return ProviderError(text + " — проверьте ключ, fingerprint и OCID", 401)
        if code in ("LimitExceeded", "QuotaExceeded") or "limit" in low and "exceed" in low:
            if method == "POST" and path == "/instances":
                # the shape's limit (often 0 on a trial account): waiting won't help — stop and say so
                return ProviderError(text, 412)
            return ProviderError(text if "limit" in low else text + " (limit)", 400)
        if "out of host capacity" in low or code == "InsufficientServiceCapacity":
            return ProviderError(text, 503)
        if code == "NotAuthorizedOrNotFound" and status == 404:
            return ProviderError(text, 404)
        return ProviderError(text, status)

    async def _all(self, path: str, params: dict, region: str | None = None, service: str = "iaas") -> list:
        items, page = [], None
        while True:
            data, page = await self._request("GET", path, params={**params, "limit": 100, "page": page},
                                             region=region, service=service, full=True)
            items += data or []
            if not page:
                return items

    async def _wait_state(self, path: str, region: str, states=("AVAILABLE",), timeout: int = 120) -> dict:
        deadline = time.time() + timeout
        while True:
            obj = await self._request("GET", path, region=region)
            if obj.get("lifecycleState") in states or time.time() > deadline:
                return obj
            await asyncio.sleep(2)

    # ---------- account / regions ----------
    async def check(self) -> str:
        t = await self._request("GET", f"/tenancies/{self.tenancy}", service="identity")
        return f"{t.get('name') or 'tenancy'}, домашний регион {self.home}"

    async def _subscribed(self) -> list[str]:
        if self._regions is None:
            subs = await self._request("GET", f"/tenancies/{self.tenancy}/regionSubscriptions", service="identity")
            ready = [s for s in subs or [] if s.get("status", "READY") == "READY"]
            ready.sort(key=lambda s: (not s.get("isHomeRegion"), s.get("regionName", "")))
            self._regions = [s["regionName"] for s in ready] or [self.home]
        return self._regions

    async def region_statuses(self) -> list[RegionStatus]:
        result = []
        for name in await self._subscribed():
            country, city = REGIONS.get(name, ("", name))
            result.append(RegionStatus(name, True, "", None, [], country, city))
        return result

    async def ip_pools(self, region: str) -> list[IpPool]:
        """Every compute public range of this region from Oracle's published list (prefix = CIDR)."""
        cidrs = (await ip_ranges(self.ranges_url)).get(region, [])
        return [IpPool(c, None, [c]) for c in sorted(set(cidrs), key=lambda c: ipaddress.ip_network(c))]

    async def _availability_domains(self, region: str) -> list[str]:
        if region not in self._ads:
            ads = await self._request("GET", "/availabilityDomains", params={"compartmentId": self.tenancy},
                                      region=region, service="identity")
            self._ads[region] = [a["name"] for a in ads or []]
        return self._ads[region]

    # ---------- shapes / images ----------
    async def _limit_values(self, region: str) -> list[dict]:
        """The account's compute limits in this region; [] when the limits API can't be read."""
        if region not in self._limits:
            try:
                self._limits[region] = await self._all(
                    "/limitValues", {"compartmentId": self.tenancy, "serviceName": "compute"}, region,
                    service="limits")
            except Exception as e:
                log.warning("Oracle limits unavailable: %s", e)
                return []
        return self._limits[region]

    async def _shape_limits(self, region: str, shape: str) -> tuple[str, dict[str, int]]:
        """(limit name, {availability domain suffix like "AD-1" or "" for the region: value}) for a shape."""
        pattern = SHAPE_LIMITS.get(shape)
        found: dict[str, int] = {}
        name = ""
        for v in await self._limit_values(region) if pattern else []:
            if pattern.search(v.get("name", "")):
                name = v["name"]
                ad = (v.get("availabilityDomain") or "").rsplit("-", 2)
                key = "-".join(ad[-2:]) if v.get("scopeType") == "AD" and len(ad) >= 2 else ""
                found[key] = max(found.get(key, 0), int(v.get("value") or 0))
        return name, found

    async def _shape_room(self, region: str) -> dict[str, int]:
        """Shape → the account's limit for it (max over availability domains); shapes whose limit is unknown
        are left out. Never fails: without the limits API every shape is offered."""
        room: dict[str, int] = {}
        for shape in SHAPE_LIMITS:
            _, found = await self._shape_limits(region, shape)
            if found:
                room[shape] = max(found.values())
        return room

    async def list_flavors(self, region: str) -> list[Flavor]:
        shapes = {s["shape"] for s in await self._all("/shapes", {"compartmentId": self.tenancy}, region)}
        room = await self._shape_room(region)
        flavors, blocked = [], []
        for shape, (p_cpu, p_gb, per_ocpu, sizes) in SHAPES.items():
            if shape not in shapes:
                continue
            for ocpus, gb in sizes:
                if shape in room and room[shape] < (1 if shape in FIXED else ocpus):
                    blocked.append(shape)
                    continue  # the account's limit for this shape is too small (0 on many trial accounts)
                hourly = ocpus * p_cpu + gb * p_gb + BOOT_GB * BOOT_PRICE
                note = " · Always Free" if shape in FIXED else " · ARM" if ".A1." in shape else ""
                flavors.append(Flavor(_flavor_id(shape, ocpus, gb), shape.replace("VM.Standard.", "").replace(
                    "VM.", ""), ocpus * per_ocpu, gb * 1024, BOOT_GB,
                    f"≈${hourly * 730:.1f}/мес · ${hourly:.4f}/час{note}"))
        if not flavors and blocked:
            raise ProviderError("Oracle: у аккаунта лимит 0 на все подходящие шейпы в этом регионе "
                                f"({', '.join(sorted(set(blocked)))}). Попросите поднять лимит: {LIMIT_HELP}", 403)
        return sorted(flavors, key=lambda f: self._hourly(f))

    @staticmethod
    def _hourly(f: Flavor) -> float:
        shape, ocpus, gb = f.id.split("|")
        p_cpu, p_gb, _, _ = SHAPES.get(shape, (0.05, 0.002, 2, []))
        return int(ocpus) * p_cpu + int(gb) * p_gb + BOOT_GB * BOOT_PRICE

    async def cheapest_plan(self, region: str) -> tuple[Flavor, float]:
        flavors = [f for f in await self.list_flavors(region) if not f.id.startswith("VM.Standard.E2.1.Micro")]
        flavors = flavors or await self.list_flavors(region)
        if not flavors:
            raise ProviderError("В этой локации нет подходящих шейпов")
        return flavors[0], self._hourly(flavors[0])

    async def list_images(self, region: str, flavor: Flavor | None = None) -> list[Image]:
        shape = flavor.id.split("|")[0] if flavor else None
        result = []
        for os_name, version in OS_IMAGES:
            params = {"compartmentId": self.tenancy, "operatingSystem": os_name, "operatingSystemVersion": version,
                      "lifecycleState": "AVAILABLE", "sortBy": "TIMECREATED", "sortOrder": "DESC", "shape": shape}
            data = await self._request("GET", "/images", params={**params, "limit": 50}, region=region)
            data = [i for i in data or [] if "Minimal" not in i.get("displayName", "")] or data or []
            if data:
                result.append(Image(data[0]["id"], f"Ubuntu {version}"))
        return result

    # ---------- network ----------
    async def _subnet(self, region: str) -> str:
        if region in self._net:
            return self._net[region]
        c = self.tenancy
        vcns = [v for v in await self._all("/vcns", {"compartmentId": c, "displayName": NAME}, region)
                if v.get("lifecycleState") in ("AVAILABLE", "PROVISIONING")]
        if vcns:
            vcn = vcns[0]
        else:
            vcn = await self._request("POST", "/vcns", {"compartmentId": c, "cidrBlocks": [VCN_CIDR],
                                                        "displayName": NAME, "dnsLabel": "vpsbuyer"}, region=region)
        vcn = await self._wait_state(f"/vcns/{vcn['id']}", region)
        igws = [g for g in await self._all("/internetGateways", {"compartmentId": c, "vcnId": vcn["id"]}, region)
                if g.get("lifecycleState") in ("AVAILABLE", "PROVISIONING")]
        igw = igws[0] if igws else await self._request("POST", "/internetGateways", {
            "compartmentId": c, "vcnId": vcn["id"], "isEnabled": True, "displayName": NAME}, region=region)
        if not igw.get("isEnabled", True):
            await self._request("PUT", f"/internetGateways/{igw['id']}", {"isEnabled": True}, region=region)
        rt = await self._request("GET", f"/routeTables/{vcn['defaultRouteTableId']}", region=region)
        if not any(r.get("destination") == "0.0.0.0/0" and r.get("networkEntityId") == igw["id"]
                   for r in rt.get("routeRules", [])):
            rules = [r for r in rt.get("routeRules", []) if r.get("destination") != "0.0.0.0/0"]
            rules.append({"destination": "0.0.0.0/0", "destinationType": "CIDR_BLOCK", "networkEntityId": igw["id"]})
            await self._request("PUT", f"/routeTables/{rt['id']}", {"routeRules": rules}, region=region)
        sl_id = vcn["defaultSecurityListId"]
        sl = await self._request("GET", f"/securityLists/{sl_id}", region=region)
        open_in = {"protocol": "all", "source": "0.0.0.0/0", "sourceType": "CIDR_BLOCK", "isStateless": False}
        open_out = {"protocol": "all", "destination": "0.0.0.0/0", "destinationType": "CIDR_BLOCK",
                    "isStateless": False}
        if not (any(r.get("protocol") == "all" and r.get("source") == "0.0.0.0/0"
                    for r in sl.get("ingressSecurityRules", []))
                and any(r.get("protocol") == "all" and r.get("destination") == "0.0.0.0/0"
                        for r in sl.get("egressSecurityRules", []))):
            await self._request("PUT", f"/securityLists/{sl_id}", {
                "ingressSecurityRules": [open_in], "egressSecurityRules": [open_out]}, region=region)
        subnets = [s for s in await self._all("/subnets", {"compartmentId": c, "vcnId": vcn["id"]}, region)
                   if s.get("lifecycleState") in ("AVAILABLE", "PROVISIONING")
                   and not s.get("prohibitPublicIpOnVnic")]
        subnet = subnets[0] if subnets else await self._request("POST", "/subnets", {
            "compartmentId": c, "vcnId": vcn["id"], "cidrBlock": SUBNET_CIDR, "displayName": NAME,
            "dnsLabel": "pub", "prohibitPublicIpOnVnic": False, "routeTableId": rt["id"],
            "securityListIds": [sl_id]}, region=region)
        await self._wait_state(f"/subnets/{subnet['id']}", region)
        self._net[region] = subnet["id"]
        return subnet["id"]

    # ---------- reserved IPs (fast mode) ----------
    async def create_port(self, region: str, network_id: str | None, subnet_id: str | None) -> tuple[str, str]:
        ip = await self._request("POST", "/publicIps", {
            "compartmentId": self.tenancy, "lifetime": "RESERVED",
            "displayName": f"vpsb-ip-{secrets.token_hex(4)}"}, region=region)
        if not ip.get("ipAddress"):
            ip = await self._wait_state(f"/publicIps/{ip['id']}", region, ("AVAILABLE", "ASSIGNED"), 60)
        return ip["id"], ip.get("ipAddress")

    async def delete_port(self, region: str, port_id: str) -> None:
        try:
            await self._request("DELETE", f"/publicIps/{port_id}", region=region)
        except ProviderError as e:
            if e.status not in (404, 409):
                raise

    # ---------- servers ----------
    async def create_server(self, region: str, name: str, flavor: Flavor, image_id: str,
                            network_id: str | None, boot_volume_gb: int, port_id: str | None = None,
                            metadata: dict | None = None, ssh_key: str | None = None,
                            extra_keys: list[str] | None = None) -> Server:
        subnet = await self._subnet(region)
        shape, ocpus, gb = flavor.id.split("|")
        password = None if ssh_key else make_password()
        keys = ([ssh_key] if ssh_key else []) + list(extra_keys or [])
        script = merge_scripts(password_script(password, extra=UFW_SETUP) if password
                               else open_access_script(False, UFW_SETUP),
                               ssh_key_script(keys) if keys else None)
        body = {
            "compartmentId": self.tenancy, "displayName": name, "shape": shape,
            "sourceDetails": {"sourceType": "image", "imageId": image_id,
                              "bootVolumeSizeInGBs": max(BOOT_GB, boot_volume_gb or 0)},
            "createVnicDetails": {"subnetId": subnet, "assignPublicIp": not port_id},
            "metadata": {"user_data": base64.b64encode(script.encode()).decode(),
                         **({"ssh_authorized_keys": "\n".join(keys)} if keys else {})},
            "freeformTags": {"vps-buyer": "1", **({"vpsb-ip": port_id} if port_id else {})},
        }
        if shape not in FIXED:
            body["shapeConfig"] = {"ocpus": float(ocpus), "memoryInGBs": float(gb)}
        # limits are per availability domain (a trial account may have room in only one): try those first
        need = 1 if shape in FIXED else int(ocpus)
        limit_name, per_ad = await self._shape_limits(region, shape)

        def room(ad: str) -> int | None:
            key = "-".join(ad.rsplit("-", 2)[-2:])
            return per_ad.get(key, per_ad.get(""))
        ads = await self._availability_domains(region)
        known_short = [ad for ad in ads if room(ad) is not None and room(ad) < need]
        ads = sorted((ad for ad in ads if ad not in known_short), key=lambda ad: -(room(ad) or 0))
        summary = (f"лимит {limit_name}: " + ", ".join(f"{'-'.join(ad.rsplit('-', 2)[-2:])}={room(ad)}"
                                                       for ad in await self._availability_domains(region))
                   if limit_name else "лимит шейпа в API не найден")
        last: ProviderError | None = None
        limited: ProviderError | None = None
        for ad in ads:
            try:
                inst = await self._request("POST", "/instances", {**body, "availabilityDomain": ad}, region=region)
                return Server(inst["id"], name, "BUILD", [], password, region=region)
            except ProviderError as e:
                low = str(e).lower()
                if e.status == 412:  # the shape's limit in this availability domain: try the next one
                    limited = e
                    continue
                if e.status != 503 and "availability domain" not in low and not (
                        e.status in (400, 404) and "shape" in low):  # e.g. Micro only lives in one AD
                    raise
                last = e  # out of capacity in this availability domain: try the next one
        if limited or not ads:
            raise ProviderError(f"Oracle POST /instances → 400 LimitExceeded: лимит на {shape} исчерпан во всех "
                                f"зонах ({summary}; нужно {need}). Выберите другой тариф или попросите поднять "
                                "лимит: Governance → Limits, Quotas and Usage", 412)
        raise ProviderError(f"{last or 'Oracle: нет мест'} — нет свободных мощностей, попробуйте позже", 429)

    async def _vnic(self, region: str, instance_id: str, compartment: str | None = None) -> dict | None:
        atts = await self._request("GET", "/vnicAttachments", params={
            "compartmentId": compartment or self.tenancy, "instanceId": instance_id}, region=region)
        att = next((a for a in atts or [] if a.get("lifecycleState") == "ATTACHED"), None)
        if not att:
            return None
        return await self._request("GET", f"/vnics/{att['vnicId']}", region=region)

    @staticmethod
    def _state(inst: dict) -> str:
        return {"RUNNING": "ACTIVE", "TERMINATED": "ERROR", "TERMINATING": "ERROR",
                "STOPPED": "ERROR", "STOPPING": "ERROR"}.get(inst.get("lifecycleState"), "BUILD")

    async def get_server(self, region: str, server_id: str) -> Server:
        region = region or self.home
        inst = await self._request("GET", f"/instances/{server_id}", region=region)
        ips = []
        if inst.get("lifecycleState") == "RUNNING":
            vnic = await self._vnic(region, server_id, inst.get("compartmentId"))
            if vnic and vnic.get("publicIp"):
                ips = [vnic["publicIp"]]
        return Server(inst["id"], inst.get("displayName", ""), self._state(inst), ips, region=region)

    async def _attach_reserved(self, region: str, server_id: str, public_ip_id: str) -> None:
        """Give a running VM its reserved IP (on the primary private IP of its VNIC)."""
        pub = await self._request("GET", f"/publicIps/{public_ip_id}", region=region)
        if pub.get("lifecycleState") in ("ASSIGNED", "ASSIGNING"):
            return
        vnic = await self._vnic(region, server_id)
        if not vnic:
            return
        privs = await self._request("GET", "/privateIps", params={"vnicId": vnic["id"]}, region=region)
        primary = next((p for p in privs or [] if p.get("isPrimary")), (privs or [None])[0])
        if primary:
            await self._request("PUT", f"/publicIps/{public_ip_id}", {"privateIpId": primary["id"]}, region=region)

    async def list_servers(self) -> list[Server]:
        result = []
        for region in await self._subscribed():
            insts = [i for i in await self._all("/instances", {"compartmentId": self.tenancy}, region)
                     if i.get("lifecycleState") not in ("TERMINATED", "TERMINATING")]
            if not insts:
                continue
            atts = {a["instanceId"]: a["vnicId"]
                    for a in await self._all("/vnicAttachments", {"compartmentId": self.tenancy}, region)
                    if a.get("lifecycleState") == "ATTACHED"}
            for i in insts:
                ips = []
                if i["id"] in atts:
                    try:
                        vnic = await self._request("GET", f"/vnics/{atts[i['id']]}", region=region)
                        ips = [vnic["publicIp"]] if vnic.get("publicIp") else []
                    except ProviderError:
                        pass
                result.append(Server(i["id"], i.get("displayName", ""), self._state(i), ips, region=region))
        return result

    async def delete_server(self, region: str, server_id: str) -> None:
        region = region or self.home
        try:
            inst = await self._request("GET", f"/instances/{server_id}", region=region)
        except ProviderError as e:
            if e.status == 404:
                return
            raise
        ip_id = (inst.get("freeformTags") or {}).get("vpsb-ip")
        if ip_id:  # a reserved IP outlives its VM: release ours with it
            await self.delete_port(region, ip_id)
        if inst.get("lifecycleState") in ("TERMINATED", "TERMINATING"):
            return
        try:
            await self._request("DELETE", f"/instances/{server_id}", params={"preserveBootVolume": "false"},
                                region=region)
        except ProviderError as e:
            if e.status != 404:
                raise

    async def wait_ip(self, region: str, server_id: str, timeout: int) -> Server:
        return await self._wait(region, server_id, timeout, need_active=False)

    async def wait_active(self, region: str, server_id: str, timeout: int) -> Server:
        return await self._wait(region, server_id, timeout, need_active=True)

    async def _wait(self, region: str, server_id: str, timeout: int, need_active: bool) -> Server:
        deadline = time.time() + timeout
        ip_id = None
        tags_read = False
        while True:
            if not tags_read:
                inst = await self._request("GET", f"/instances/{server_id}", region=region)
                ip_id = (inst.get("freeformTags") or {}).get("vpsb-ip")
                tags_read = True
            s = await self.get_server(region, server_id)
            if ip_id and s.status == "ACTIVE" and not s.ipv4:
                try:
                    await self._attach_reserved(region, server_id, ip_id)
                except ProviderError as e:
                    log.warning("Oracle: assigning reserved IP failed: %s", e)
            elif s.ipv4 and (s.status == "ACTIVE" or not need_active):
                return s
            if s.status == "ERROR" or time.time() > deadline:
                s.status = s.status if s.status == "ERROR" else "TIMEOUT"
                return s
            await asyncio.sleep(3)
