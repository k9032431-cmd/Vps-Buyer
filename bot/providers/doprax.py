"""Doprax — https://www.doprax.com/docs/api/ , header "X-API-Key: <key>" (one key per account).

Doprax resells VMs of several clouds from one balance: ProVM (its own hardware), OVH, Vultr, DigitalOcean,
Scaleway, Gcore (+ Hetzner and Google Cloud, which the bot leaves out: Hetzner there lets in only TCP 80/443
and 19000-19100, Google Cloud charges every outgoing GB).
    plans:   GET  /api/v3/catalogue/plans/?service_type=vm[&provider=…]  → plan, provider_code, cpu, ram_gb,
                                                                          disk_gb, monthly_price, locations[]
    create:  POST /api/v3/services/ {"service_type": "vm", "provider", "plan", "location", "os", "name",
                                     "idempotency_key"} → service_id (no IP, no password yet)
    state:   GET  /api/v2/services/instances/{id}/   → service.status ("running"), access.public_ipv4,
                                                       service.metadata.vm_code
    login:   GET  /api/v2/vms/{vm_code}/actions/access/ → tempPass
    delete:  POST /api/v2/services/instances/{id}/operations/ {"action": "delete", "idempotency_key"}
Billing: hourly, monthly price / 720, from create to delete. 10 VMs per account by default.
No first-boot script: once the server is kept, the bot logs in with the password and opens every port."""
import asyncio
import logging
import re
import secrets
import time

import aiohttp

from .base import OPEN_PORTS, Flavor, Image, IpPool, ProviderError, RegionStatus, Server, real_ip

API_URL = "https://www.doprax.com"
log = logging.getLogger(__name__)

# shown in the bot, in this order (the location list must stay under Telegram's ~100 buttons)
SUB_PROVIDERS = {"provm": "ProVM", "ovh": "OVH", "vultr": "Vultr", "digitalocean": "DigitalOcean",
                 "scaleway": "Scaleway", "gcore": "Gcore"}
SKIPPED = {"hetzner", "gcp", "google", "googlecloud", "google_cloud"}
MAX_REGIONS = 95
IMAGES = [Image("ubuntu_24_04", "Ubuntu 24.04"), Image("ubuntu_22_04", "Ubuntu 22.04"),
          Image("debian_12", "Debian 12")]
ACTIVE = {"running", "active"}
DEAD = {"failed", "error", "deleted", "terminated", "frozen", "cancelled", "canceled"}

COUNTRIES = {
    "australia": "AU", "canada": "CA", "germany": "DE", "india": "IN", "netherlands": "NL", "singapore": "SG",
    "uk": "GB", "united kingdom": "GB", "usa": "US", "united states": "US", "france": "FR", "poland": "PL",
    "italy": "IT", "thailand": "TH", "taiwan": "TW", "saudi arabia": "SA", "qatar": "QA", "finland": "FI",
    "hong kong": "HK", "indonesia": "ID", "south africa": "ZA", "spain": "ES", "japan": "JP", "mexico": "MX",
    "chile": "CL", "south korea": "KR", "belgium": "BE", "sweden": "SE", "brazil": "BR", "israel": "IL",
    "switzerland": "CH", "kazakhstan": "KZ", "azerbaijan": "AZ", "turkey": "TR", "uae": "AE",
    "luxembourg": "LU", "portugal": "PT", "uzbekistan": "UZ", "korea": "KR",
}
CITIES = {  # Gcore lists bare city names
    "almaty": "KZ", "amsterdam": "NL", "baku": "AZ", "chester": "GB", "chicago": "US", "dubai": "AE",
    "frankfurt": "DE", "helsinki": "FI", "hong kong": "HK", "incheon": "KR", "istanbul": "TR",
    "johannesburg": "ZA", "london": "GB", "luxembourg": "LU", "manassas": "US", "mumbai": "IN", "paris": "FR",
    "santa clara": "US", "sao paulo": "BR", "sines": "PT", "singapore": "SG", "sydney": "AU",
    "tashkent": "UZ", "tokyo": "JP", "warsaw": "PL",
}


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40]


def country_of(name: str) -> str:
    """ISO code from Doprax location names: "Poland", "AU, Sydney", "Germany, Frankfurt", "Bangkok, Thailand",
    "Falkenstein, DE", "Frankfurt-2"."""
    parts = [p.strip() for p in name.split(",")]
    for p in parts:
        if len(p) == 2 and p.isalpha() and p.isupper():
            return "GB" if p == "UK" else p
    for p in parts:
        if p.lower() in COUNTRIES:
            return COUNTRIES[p.lower()]
    city = re.sub(r"[-\s]*\d+$", "", parts[0]).lower()
    return CITIES.get(city, "")


class DopraxClient:
    def __init__(self, api_key: str, api_url: str = API_URL):
        self.api_key = api_key.strip()
        self.api_url = api_url.rstrip("/")
        self._session: aiohttp.ClientSession | None = None
        self._plans: list[dict] | None = None
        self._vm_codes: dict[str, str] = {}
        self._passwords: dict[str, str] = {}

    async def __aenter__(self):
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40))
        return self

    async def __aexit__(self, *exc):
        if self._session:
            await self._session.close()

    async def _request(self, method: str, path: str, json: dict | None = None, params: dict | None = None):
        headers = {"X-API-Key": self.api_key, "Accept": "application/json"}
        for attempt in range(4):
            async with self._session.request(method, self.api_url + path, json=json, params=params,
                                             headers=headers) as r:
                if r.status == 429 and attempt < 3:
                    await asyncio.sleep(min(int(r.headers.get("Retry-After") or 10), 90))
                    continue
                body = await r.json(content_type=None) if r.status != 204 else None
                if r.status >= 400 or (isinstance(body, dict) and body.get("success") is False):
                    raise ProviderError(f"Doprax {method} {path} → {r.status}: {self._error_text(body, r)}",
                                        r.status if r.status >= 400 else 400)
                return body

    @staticmethod
    def _error_text(body, r) -> str:
        if not isinstance(body, dict):
            return r.reason or "ошибка"
        err = body.get("error")
        text = err.get("message") if isinstance(err, dict) else err
        if r.status == 403:
            return f"неверный API-ключ ({text or 'forbidden'})"
        extra = body.get("available_locations") or body.get("available_os") or body.get("matches")
        msg = (body.get("msg") or {}).get("msg_text") if isinstance(body.get("msg"), dict) else None
        out = str(text or msg or r.reason or "ошибка")
        if extra:
            out += f" (варианты: {', '.join(str(x.get('name') or x.get('code') or x) if isinstance(x, dict) else str(x) for x in extra[:8])})"
        return out

    @staticmethod
    def _data(body):
        return body.get("data", body) if isinstance(body, dict) else body

    # ---------- account ----------
    async def check(self) -> str:
        data = self._data(await self._request("GET", "/api/v2/finance/available-balance/"))
        cents = (data or {}).get("available_balance_cents")
        return f"баланс ${int(cents) / 100:.2f}" if cents is not None else "ключ API принят"

    async def free_slots(self) -> tuple[int, int]:
        """(free, limit) of the account's VM quota (10 by default)."""
        limit = 10
        try:
            info = self._data(await self._request("GET", "/api/v1/account/info/")) or {}
            for k in ("numVmLimit", "num_vm_limit", "vm_limit"):
                if isinstance(info, dict) and str(info.get(k, "")).isdigit():
                    limit = int(info[k])
                    break
        except ProviderError:
            pass
        body = await self._request("GET", "/api/v2/services/instances/list/",
                                   params={"service_type": "vm", "page": 1, "page_size": 1})
        meta = body.get("meta") or {} if isinstance(body, dict) else {}
        used = meta.get("active_total", meta.get("total"))
        if used is None:
            used = len(await self.list_servers())
        return limit - int(used), limit

    # ---------- catalog ----------
    async def _catalog(self) -> list[dict]:
        """Every VM plan of the providers the bot uses, each with its locations."""
        if self._plans is None:
            plans: list[dict] = []
            try:
                plans = self._data(await self._request("GET", "/api/v3/catalogue/plans/",
                                                       params={"service_type": "vm"})) or []
            except ProviderError as e:
                if e.status == 403:
                    raise
            if not any(isinstance(p, dict) and p.get("provider_code") for p in plans):
                plans = []
                for code in SUB_PROVIDERS:
                    try:
                        plans += self._data(await self._request(
                            "GET", "/api/v3/catalogue/plans/", params={"service_type": "vm", "provider": code})) or []
                    except ProviderError as e:
                        if e.status == 403:
                            raise
                        log.info("doprax plans of %s: %s", code, e)
            self._plans = [p for p in plans if isinstance(p, dict) and p.get("plan")
                           and str(p.get("provider_code", "")).lower() in SUB_PROVIDERS
                           and str(p.get("provider_code", "")).lower() not in SKIPPED]
        return self._plans

    @staticmethod
    def region_id(provider_code: str, location_name: str) -> str:
        return f"{provider_code.lower()}/{slug(location_name)}"

    async def _locations(self) -> dict[str, tuple[str, str, str]]:
        """region id → (provider code, location name, location code), in the bot's provider order."""
        found: dict[str, tuple[str, str, str]] = {}
        for p in await self._catalog():
            code = p["provider_code"].lower()
            for loc in p.get("locations") or []:
                name = loc.get("name") or loc.get("code") or ""
                if name:
                    found.setdefault(self.region_id(code, name), (code, name, loc.get("code") or name))
        order = list(SUB_PROVIDERS)
        ranked = sorted(found.items(), key=lambda kv: (order.index(kv[1][0]), kv[1][1]))
        return dict(ranked[:MAX_REGIONS])

    async def _where(self, region: str) -> tuple[str, str, str]:
        loc = (await self._locations()).get(region)
        if not loc:
            raise ProviderError(f"Doprax: локация {region} больше не продаётся", 400)
        return loc

    async def region_statuses(self) -> list[RegionStatus]:
        result = []
        for region, (code, name, _c) in (await self._locations()).items():
            result.append(RegionStatus(region, True, "", None, [], country_of(name),
                                       f"{SUB_PROVIDERS[code]} · {name}"))
        return result

    async def ip_pools(self, region: str) -> list[IpPool]:
        return []  # no subnet list: blocks are learned from bought servers and scouting

    def _plan_flavor(self, p: dict) -> Flavor:
        month = float(p.get("monthly_price") or 0)
        return Flavor(str(p["plan"]), str(p["plan"]), int(float(p.get("cpu") or 0)),
                      int(float(p.get("ram_gb") or 0) * 1024), int(float(p.get("disk_gb") or 0)),
                      f"${month:.2f}/мес · ${month / 720:.4f}/час")

    async def list_flavors(self, region: str) -> list[Flavor]:
        code, name, loc_code = await self._where(region)
        plans = [p for p in await self._catalog() if p["provider_code"].lower() == code
                 and any((l.get("name") or l.get("code")) == name for l in p.get("locations") or [])]
        plans.sort(key=lambda p: (float(p.get("monthly_price") or 0), float(p.get("ram_gb") or 0)))
        return [self._plan_flavor(p) for p in plans[:30]]

    async def cheapest_plan(self, region: str) -> tuple[Flavor, float]:
        flavors = await self.list_flavors(region)
        if not flavors:
            raise ProviderError("В этой локации нет доступных тарифов")
        month = float(flavors[0].price.split("$")[1].split("/")[0])
        return flavors[0], month / 720

    async def list_images(self, region: str, flavor: Flavor | None = None) -> list[Image]:
        return list(IMAGES)

    # ---------- servers ----------
    def _server(self, body) -> Server:
        data = self._data(body) or {}
        svc = data.get("service", data) if isinstance(data, dict) else {}
        access = data.get("access") or svc.get("access") or {}
        sid = str(svc.get("service_id") or svc.get("id") or "")
        vm_code = (svc.get("metadata") or {}).get("vm_code") or svc.get("vm_code")
        if vm_code and sid:
            self._vm_codes[sid] = vm_code
        status = str(svc.get("status") or "").lower()
        mapped = "ACTIVE" if status in ACTIVE else "ERROR" if status in DEAD else (status.upper() or "BUILD")
        ip = next((c for c in (access.get("public_ipv4"), svc.get("public_ipv4"), svc.get("ipv4")) if real_ip(c)), None)
        srv = Server(sid, svc.get("name") or "", mapped, [ip] if ip else [], self._passwords.get(sid))
        loc = svc.get("location")
        srv.region = (loc.get("name") if isinstance(loc, dict) else loc) or ""
        return srv

    async def create_server(self, region: str, name: str, flavor: Flavor, image_id: str,
                            network_id: str | None, boot_volume_gb: int, port_id: str | None = None,
                            metadata: dict | None = None, ssh_key: str | None = None,
                            extra_keys: list[str] | None = None) -> Server:
        code, _name, loc_code = await self._where(region)
        body = {"service_type": "vm", "provider": code, "plan": flavor.id, "location": loc_code,
                "name": name, "idempotency_key": f"{name}-{secrets.token_hex(6)}"}
        if image_id:
            body["os"] = image_id
        try:
            res = await self._request("POST", "/api/v3/services/", body)
        except ProviderError as e:
            if "os_not_allowed" not in str(e) and "os_ambiguous" not in str(e):
                raise
            body.pop("os")  # this plan has no such system: Doprax's default is Ubuntu
            body["idempotency_key"] = f"{name}-{secrets.token_hex(6)}"
            res = await self._request("POST", "/api/v3/services/", body)
        data = self._data(res) or {}
        sid = str(data.get("service_id") or res.get("service_id") or "")
        if not sid:
            raise ProviderError(f"Doprax: сервер не создан ({str(res)[:200]})")
        return Server(sid, name, "BUILD", [])

    async def get_server(self, region: str, server_id: str) -> Server:
        try:
            body = await self._request("GET", f"/api/v2/services/instances/{server_id}/")
        except ProviderError as e:
            if e.status != 404:
                raise
            body = await self._request("GET", f"/api/v2/services/instances/{server_id}/detail/")
        srv = self._server(body)
        srv.id = srv.id or server_id
        if srv.status == "ACTIVE" and not srv.admin_pass:
            srv.admin_pass = await self._password(server_id)
        return srv

    async def _password(self, server_id: str) -> str | None:
        vm_code = self._vm_codes.get(server_id)
        if not vm_code:
            return None
        try:
            data = self._data(await self._request("GET", f"/api/v2/vms/{vm_code}/actions/access/")) or {}
        except ProviderError as e:
            log.info("doprax access for %s: %s", server_id, e)
            return None
        pw = data.get("tempPass") or data.get("password")
        if pw:
            self._passwords[server_id] = pw
        return pw

    async def list_servers(self) -> list[Server]:
        result, page = [], 1
        while page <= 20:
            body = await self._request("GET", "/api/v2/services/instances/list/",
                                       params={"service_type": "vm", "page": page, "page_size": 100})
            data = self._data(body)
            items = (data.get("results") or data.get("items") or data.get("services") or []) if isinstance(
                data, dict) else (data if isinstance(data, list) else [])
            for item in items:
                if not isinstance(item, dict):
                    continue
                if str(item.get("service_type", "vm")) != "vm":
                    continue
                if str(item.get("status", "")).lower() in {"deleted", "terminated"}:
                    continue
                result.append(self._server({"service": item, "access": item.get("access") or {}}))
            meta = body.get("meta") or {} if isinstance(body, dict) else {}
            if not items or not meta.get("has_next"):
                break
            page += 1
        return result

    async def delete_server(self, region: str, server_id: str) -> None:
        for attempt in range(12):
            try:
                await self._request("POST", f"/api/v2/services/instances/{server_id}/operations/",
                                    {"action": "delete", "idempotency_key": f"del-{server_id}-{attempt}"})
                return
            except ProviderError as e:
                if e.status == 404:
                    return
                if e.status in (409, 429) and attempt < 11:  # still being created
                    await asyncio.sleep(10)
                    continue
                raise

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
            if s.status == "ERROR":
                return s
            if time.time() > deadline:
                s.status = "TIMEOUT"
                return s
            await asyncio.sleep(8)

    async def finalize(self, region: str, server_id: str) -> str | None:
        """For every kept server: Doprax runs no first-boot script, so log in and open every port."""
        srv = await self.get_server(region, server_id)
        if srv.ipv4 and srv.admin_pass:
            await open_ports_over_ssh(srv.ipv4[0], srv.admin_pass)
        return srv.admin_pass


async def open_ports_over_ssh(ip: str, password: str, tries: int = 12) -> bool:
    """Switch off the server's own firewall (ufw / firewalld / iptables / nftables) over SSH."""
    import asyncssh
    from .. import checker
    host, port = checker.target(ip)
    for _ in range(tries):
        try:
            async with asyncssh.connect(host, port=port, username="root", password=password, known_hosts=None,
                                        connect_timeout=15, login_timeout=20) as conn:
                await asyncio.wait_for(conn.run("bash -c " + _quote("; ".join(OPEN_PORTS)), check=False), 60)
                return True
        except (OSError, asyncssh.Error, asyncio.TimeoutError) as e:
            log.info("doprax open ports on %s: %s", ip, e)
            await asyncio.sleep(10)
    return False


def _quote(s: str) -> str:
    import shlex
    return shlex.quote(s)
