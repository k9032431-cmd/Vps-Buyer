"""Cherry Servers — https://api.cherryservers.com/v1, "Authorization: Bearer <API key>"
(https://api.cherryservers.com/doc/).

Cloud VPS plans (type "vps"), billed hourly. A server's primary IPv4 is only known once it is created —
Cherry's floating IPs are extra addresses routed to a server, not its own — so IPs are hunted with servers.

Subnets: every location announces its own ASN (regions[].bgp.asn); the prefixes it announces are read from
RIPEstat (announced-prefixes) and shown before buying. Stock per location comes with the plans."""
import asyncio
import base64
import ipaddress
import json as jsonlib
import logging
import time

import aiohttp

from .base import Flavor, Image, IpPool, ProviderError, RegionStatus, Server, merge_scripts, open_access_script, ssh_key_script
from .hostvds import make_password, password_script

log = logging.getLogger(__name__)
API_URL = "https://api.cherryservers.com/v1"
PREFIXES_URL = "https://stat.ripe.net/data/announced-prefixes/data.json?resource=AS{asn}"
PREFIXES_TTL = 24 * 3600
_PREFIXES: dict[str, tuple[float, list[str]]] = {}
DELETE_TIMEOUT = 900   # a server still deploying may refuse deletion for a while: retried in the background
RETRY_EVERY = 15
_PENDING: set[asyncio.Task] = set()
PROJECT = "vps-buyer"
CITIES = {"LT-Siauliai": "Шяуляй", "NL-Amsterdam": "Амстердам", "US-Chicago": "Чикаго", "SG-Singapore": "Сингапур",
          "SE-Stockholm": "Стокгольм", "DE-Frankfurt": "Франкфурт", "JP-Tokyo": "Токио"}
OS_PREFIXES = ("ubuntu_", "debian_")


async def wait_pending(timeout: float | None = None) -> None:
    if _PENDING:
        await asyncio.wait(set(_PENDING), timeout=timeout)


async def announced(asn: int, url: str = PREFIXES_URL) -> list[str]:
    """IPv4 prefixes an ASN announces (RIPEstat), nested ones folded into their parents; cached for a day."""
    key = url.format(asn=asn)
    hit = _PREFIXES.get(key)
    if hit and time.time() - hit[0] < PREFIXES_TTL:
        return hit[1]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
        async with s.get(key) as r:
            r.raise_for_status()
            data = await r.json(content_type=None)
    nets = []
    for p in ((data or {}).get("data") or {}).get("prefixes") or []:
        try:
            net = ipaddress.ip_network(p.get("prefix", ""), strict=False)
        except ValueError:
            continue
        if net.version == 4:
            nets.append(net)
    result = [str(n) for n in ipaddress.collapse_addresses(nets)]
    _PREFIXES[key] = (time.time(), result)
    return result


def _price(plan: dict, unit: str) -> float | None:
    for p in plan.get("pricing") or []:
        if (p.get("unit") or "").lower() == unit:
            return float(p.get("price") or 0)
    return None


class CherryClient:
    def __init__(self, token: str, api_url: str = API_URL, prefixes_url: str = PREFIXES_URL):
        self.token = token.strip()
        self.api_url = api_url.rstrip("/")
        self.prefixes_url = prefixes_url
        self._session: aiohttp.ClientSession | None = None
        self._team: dict | None = None
        self._project: int | None = None
        self._regions: dict[str, dict] | None = None
        self._plans: list[dict] | None = None

    async def __aenter__(self):
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        return self

    async def __aexit__(self, *exc):
        if self._session:
            await self._session.close()

    async def _request(self, method: str, path: str, json: dict | None = None, params: dict | None = None):
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        for attempt in range(4):
            async with self._session.request(method, self.api_url + path, json=json, params=params,
                                             headers=headers) as r:
                text = await r.text()
                status = r.status
            try:
                body = jsonlib.loads(text) if text else None
            except ValueError:
                body = None
            if status in (429, 502, 503) and attempt < 3:
                await asyncio.sleep(5 * (attempt + 1))
                continue
            if status >= 400:
                msg = (body or {}).get("message") if isinstance(body, dict) else None
                msg = msg or text[:200] or r.reason
                if status == 401:
                    msg = f"неверный API-ключ ({msg})"
                low = str(msg).lower()
                if method == "POST" and path.endswith("/servers") and (
                        "stock" in low or "not available" in low or "out of" in low):
                    status = 429  # plan sold out here for the moment: wait, don't stop
                raise ProviderError(f"Cherry {method} {path} → {r.status}: {msg}", status)
            return body

    # ---------- account ----------
    async def _team_info(self) -> dict:
        if self._team is None:
            teams = await self._request("GET", "/teams") or []
            if not teams:
                raise ProviderError("Cherry: у ключа нет ни одной команды (team)", 403)
            self._team = teams[0]
        return self._team

    async def _project_id(self) -> int:
        if self._project is None:
            team = await self._team_info()
            projects = await self._request("GET", f"/teams/{team['id']}/projects") or []
            mine = next((p for p in projects if p.get("name") == PROJECT), None) or (projects[0] if projects else None)
            if not mine:
                mine = await self._request("POST", f"/teams/{team['id']}/projects", {"name": PROJECT})
            self._project = int(mine["id"])
        return self._project

    async def check(self) -> str:
        team = await self._team_info()
        await self._project_id()
        credit = (team.get("credit") or {}).get("account") or {}
        bal = credit.get("remaining", credit.get("amount"))
        cur = {"EUR": "€", "USD": "$"}.get(str(credit.get("currency") or "EUR").upper(), "€")
        return f"{team.get('name') or 'команда'}" + (f", баланс {cur}{float(bal):.2f}" if bal is not None else "")

    # ---------- regions / subnets ----------
    async def _regs(self) -> dict[str, dict]:
        if self._regions is None:
            self._regions = {r["slug"]: r for r in await self._request("GET", "/regions") or []}
        return self._regions

    async def _vps_plans(self) -> list[dict]:
        if self._plans is None:
            team = await self._team_info()
            plans = await self._request("GET", f"/teams/{team['id']}/plans") or []
            self._plans = [p for p in plans if p.get("type") == "vps" and not p.get("disabled")
                           and _price(p, "hourly") is not None]
        return self._plans

    @staticmethod
    def _stock(plan: dict, region: str) -> int:
        r = next((r for r in plan.get("available_regions") or [] if r.get("slug") == region), None)
        return int(r.get("stock_qty") or 0) if r else 0

    async def region_statuses(self) -> list[RegionStatus]:
        regs, plans = await asyncio.gather(self._regs(), self._vps_plans())
        result = []
        for slug, r in regs.items():
            stock = sum(self._stock(p, slug) for p in plans)
            result.append(RegionStatus(slug, stock > 0, "" if stock else "нет VPS в наличии", None, [],
                                       (r.get("region_iso_2") or "").upper(), CITIES.get(slug, r.get("name", slug))))
        return result

    async def ip_pools(self, region: str) -> list[IpPool]:
        asn = ((await self._regs()).get(region, {}).get("bgp") or {}).get("asn")
        if not asn:
            return []
        nets = await announced(asn, self.prefixes_url)
        return [IpPool(c, None, [c]) for c in nets]

    # ---------- plans / images ----------
    async def list_flavors(self, region: str) -> list[Flavor]:
        flavors = []
        for p in await self._vps_plans():
            stock = self._stock(p, region)
            if stock <= 0:
                continue
            specs = p.get("specs") or {}
            cpus = int(((specs.get("cpus") or {}).get("count")) or 0)
            ram = int(float(((specs.get("memory") or {}).get("total")) or 0) * 1024)
            disk = sum(int(s.get("size") or 0) for s in specs.get("storage") or [])
            hour, month = _price(p, "hourly"), _price(p, "monthly")
            price = (f"€{month:g}/мес · " if month else "") + f"€{hour:g}/час · в наличии {stock}"
            flavors.append(Flavor(p["slug"], p.get("title") or p.get("name") or p["slug"], cpus, ram, disk, price,
                                  currency="eur"))
        return sorted(flavors, key=lambda f: self._hourly(f.id))

    def _hourly(self, slug: str) -> float:
        plan = next((p for p in self._plans or [] if p["slug"] == slug), {})
        return _price(plan, "hourly") or 0.0

    async def cheapest_plan(self, region: str) -> tuple[Flavor, float]:
        flavors = await self.list_flavors(region)
        if not flavors:
            raise ProviderError("В этой локации нет VPS в наличии", 429)
        return flavors[0], self._hourly(flavors[0].id)

    async def list_images(self, region: str, flavor: Flavor | None = None) -> list[Image]:
        plans = await self._vps_plans()
        slug = flavor.id if flavor else (plans[0]["slug"] if plans else "")
        try:
            images = await self._request("GET", f"/plans/{slug}/images") or []
        except ProviderError:
            plan = next((p for p in plans if p["slug"] == slug), {})
            images = [s.get("image") or {} for s in plan.get("softwares") or []]
        return [Image(i["slug"], i.get("name", i["slug"])) for i in images
                if i.get("slug", "").startswith(OS_PREFIXES)]

    # ---------- servers ----------
    @staticmethod
    def _server(s: dict) -> Server:
        ips = [a["address"] for a in s.get("ip_addresses") or []
               if a.get("type") == "primary-ip" and int(a.get("address_family") or 4) == 4 and a.get("address")]
        state, status = s.get("state"), s.get("status")
        if status == "failed deployment" or state in ("terminating", "suspended"):
            st = "ERROR"
        elif state == "active" and status == "deployed":
            st = "ACTIVE"
        else:
            st = "BUILD"
        return Server(str(s["id"]), s.get("hostname") or s.get("name") or "", st, ips,
                      region=((s.get("region") or {}).get("slug") or ""))

    async def create_server(self, region: str, name: str, flavor: Flavor, image_id: str,
                            network_id: str | None, boot_volume_gb: int, port_id: str | None = None,
                            metadata: dict | None = None, ssh_key: str | None = None,
                            extra_keys: list[str] | None = None) -> Server:
        password = None if ssh_key else make_password()
        keys = ([ssh_key] if ssh_key else []) + list(extra_keys or [])
        script = merge_scripts(password_script(password) if password else open_access_script(False),
                               ssh_key_script(keys) if keys else None)
        body = {"plan": flavor.id, "image": image_id, "region": region, "hostname": name, "cycle": "hourly",
                "user_data": base64.b64encode(script.encode()).decode(), "tags": {"vps-buyer": "1"}}
        s = await self._request("POST", f"/projects/{await self._project_id()}/servers", body)
        srv = self._server(s)
        srv.admin_pass = password
        srv.region = region
        return srv

    async def get_server(self, region: str, server_id: str) -> Server:
        return self._server(await self._request("GET", f"/servers/{server_id}"))

    async def list_servers(self) -> list[Server]:
        result, offset = [], 0
        project = await self._project_id()
        while True:
            page = await self._request("GET", f"/projects/{project}/servers", params={"limit": 100, "offset": offset}) or []
            result += [self._server(s) for s in page]
            if len(page) < 100:
                return [s for s in result if s.status != "ERROR" or s.ipv4]
            offset += 100

    async def delete_server(self, region: str, server_id: str) -> None:
        try:
            await self._request("DELETE", f"/servers/{server_id}")
        except ProviderError as e:
            if e.status == 404:
                return
            if e.status in (400, 403, 409, 422, 429):  # still deploying: keep trying in the background
                task = asyncio.ensure_future(self._delete_later(server_id, str(e)))
                _PENDING.add(task)
                task.add_done_callback(_PENDING.discard)
                return
            raise

    async def _delete_later(self, server_id: str, first_error: str) -> None:
        deadline = time.time() + DELETE_TIMEOUT
        async with CherryClient(self.token, self.api_url, self.prefixes_url) as c:
            while time.time() < deadline:
                await asyncio.sleep(RETRY_EVERY)
                try:
                    await c._request("DELETE", f"/servers/{server_id}")
                    return
                except ProviderError as e:
                    if e.status == 404:
                        return
                    first_error = str(e)
                except Exception as e:
                    first_error = str(e)
        log.error("Cherry server %s was not deleted: %s", server_id, first_error)

    async def wait_ip(self, region: str, server_id: str, timeout: int) -> Server:
        return await self._wait(server_id, timeout, need_active=False)

    async def wait_active(self, region: str, server_id: str, timeout: int) -> Server:
        return await self._wait(server_id, timeout, need_active=True)

    async def _wait(self, server_id: str, timeout: int, need_active: bool) -> Server:
        deadline = time.time() + timeout
        while True:
            s = await self.get_server("", server_id)
            if s.ipv4 and (s.status == "ACTIVE" or not need_active):
                return s
            if s.status == "ERROR" or time.time() > deadline:
                s.status = s.status if s.status == "ERROR" else "TIMEOUT"
                return s
            await asyncio.sleep(5)
