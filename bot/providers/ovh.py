"""OVHcloud Public Cloud — plain OpenStack (Keystone v3 at auth.cloud.ovh.net, Nova, Neutron, Glance),
so the HostVDS client does the work. Differences: no public tariff/price API (Nova flavors, approximate
prices), regions named GRA11, SBG5, DE1, WAW1…, the public network is "Ext-Net", the project is given by id.

Fast mode: a Neutron port on Ext-Net shows its public IP at once and a server is built on it; if OVH
refuses ports there, the bot falls back to buying servers (both are hourly)."""
import asyncio
import logging

from .base import Flavor, IpPool, ProviderError, RegionStatus, Server
from .hostvds import HostVDSClient

log = logging.getLogger(__name__)
AUTH_URL = "https://auth.cloud.ovh.net"
PUBLIC_NET = "Ext-Net"
# region prefix → (country, city)
CITIES = {
    "GRA": ("FR", "Гравлин"), "SBG": ("FR", "Страсбург"), "RBX": ("FR", "Рубе"), "EU-WEST-PAR": ("FR", "Париж"),
    "DE": ("DE", "Франкфурт"), "UK": ("GB", "Лондон"), "WAW": ("PL", "Варшава"), "EU-SOUTH-MIL": ("IT", "Милан"),
    "BHS": ("CA", "Богарнуа"), "CA-EAST-TOR": ("CA", "Торонто"), "SGP": ("SG", "Сингапур"),
    "SYD": ("AU", "Сидней"), "AP-SOUTH-MUM": ("IN", "Мумбаи"), "US-EAST-VA": ("US", "Вирджиния"),
    "US-WEST-OR": ("US", "Орегон"),
}
# Local Zones: regions like EU-WEST-LZ-AMS-A — city code after "-LZ-"
LZ_CITIES = {
    "AMS": ("NL", "Амстердам"), "BRU": ("BE", "Брюссель"), "MAD": ("ES", "Мадрид"), "MRS": ("FR", "Марсель"),
    "PRG": ("CZ", "Прага"), "VIE": ("AT", "Вена"), "ZRH": ("CH", "Цюрих"), "SOF": ("BG", "София"),
    "STO": ("SE", "Стокгольм"), "DUB": ("IE", "Дублин"), "LUX": ("LU", "Люксембург"), "MIL": ("IT", "Милан"),
    "LIS": ("PT", "Лиссабон"), "HEL": ("FI", "Хельсинки"), "CPH": ("DK", "Копенгаген"), "OSL": ("NO", "Осло"),
    "ATH": ("GR", "Афины"), "BUC": ("RO", "Бухарест"), "BER": ("DE", "Берлин"), "MUC": ("DE", "Мюнхен"),
    "WAW": ("PL", "Варшава"), "BUD": ("HU", "Будапешт"), "ZAG": ("HR", "Загреб"), "LJU": ("SI", "Любляна"),
    "BUH": ("RO", "Бухарест"), "AKL": ("NZ", "Окленд"), "SCL": ("CL", "Сантьяго"), "RBA": ("MA", "Рабат"),
    "BKK": ("TH", "Бангкок"), "JKT": ("ID", "Джакарта"), "MNL": ("PH", "Манила"), "KUL": ("MY", "Куала-Лумпур"),
    "SAO": ("BR", "Сан-Паулу"), "BOG": ("CO", "Богота"), "MEX": ("MX", "Мехико"), "LIM": ("PE", "Лима"),
    "TOR": ("CA", "Торонто"), "MTL": ("CA", "Монреаль"), "VAN": ("CA", "Ванкувер"),
    "DAL": ("US", "Даллас"), "MIA": ("US", "Майами"), "ATL": ("US", "Атланта"), "CHI": ("US", "Чикаго"),
    "DEN": ("US", "Денвер"), "LAX": ("US", "Лос-Анджелес"), "NYC": ("US", "Нью-Йорк"), "PHX": ("US", "Финикс"),
    "SEA": ("US", "Сиэтл"), "BOS": ("US", "Бостон"),
}
# Local Zone flavors (OVH catalog, plan codes *.consumption.LZ.EU), € per hour; public IP billed apart
LZ_PRICES = {"b3-8": 0.0512, "b3-16": 0.1023, "b3-32": 0.2046, "b3-64": 0.4092}
LZ_IP_PRICE = 0.0027
# small general-purpose flavors; approximate hourly price in € (OVH has no price API in OpenStack)
PRICES = {"d2-2": 0.0088, "d2-4": 0.0168, "d2-8": 0.0326, "b2-7": 0.0681, "b2-15": 0.1361, "b3-8": 0.0834,
          "b3-16": 0.1668, "c2-7": 0.1012, "c3-4": 0.0473, "c3-8": 0.0945, "s1-2": 0.0083, "s1-4": 0.0149,
          "s1-8": 0.0306}
SKIP = ("win-", "t1-", "t2-", "l4-", "l40s-", "a10-", "a100-", "h100-", "rtx", "i1-", "-flex")


def is_lz(region: str) -> bool:
    return "-LZ-" in region.upper()


def city(region: str) -> tuple[str, str]:
    if is_lz(region):
        code = region.upper().split("-LZ-", 1)[1].split("-")[0]
        country, name = LZ_CITIES.get(code, ("", code))
        return country, f"{name} (Local Zone)"
    for prefix in sorted(CITIES, key=len, reverse=True):
        if region.upper().startswith(prefix):
            return CITIES[prefix]
    return "", region


class OVHClient(HostVDSClient):
    ports_anywhere = True   # ports go on Ext-Net even when no subnet was chosen

    async def check(self) -> str:
        await self.authenticate()
        return "OVH, регионы: " + (", ".join(self.regions()) or "—")

    async def _free_ips(self, region: str) -> dict[str, int]:
        return {}

    async def security_group(self, region: str) -> str:
        """Our allow_all group; if the project can't have one more group (OVH's quota is small), the
        project's "default" group — on OVH it lets all traffic through, and ufw is switched off anyway."""
        try:
            return await super().security_group(region)
        except ProviderError as e:
            groups = (await self._request("GET", "network", region, "/security-groups",
                                          params={"name": "default"}))["security_groups"]
            if not groups:
                raise
            log.info("OVH %s: using the default security group (%s)", region, e)
            self._sg[region] = groups[0]["id"]
            return self._sg[region]

    async def region_statuses(self) -> list[RegionStatus]:
        await self._ensure_token()
        statuses = await asyncio.gather(*(self.region_status(r) for r in self.regions()))
        for st in statuses:
            st.country, st.city = city(st.region)
            if not st.available and "401" in st.reason:  # region switched on after this user was made
                st.reason = ("OVH не пускает этого пользователя в регион (401) — создайте в панели нового "
                             "пользователя OpenStack (Users & Roles) и подключите его заново")
        return sorted(statuses, key=lambda st: not is_lz(st.region))  # Local Zones first

    async def list_flavors(self, region: str) -> list[Flavor]:
        data = await self._request("GET", "compute", region, "/flavors/detail")
        prices = {k: v + LZ_IP_PRICE for k, v in LZ_PRICES.items()} if is_lz(region) else PRICES
        flavors = []
        for f in data.get("flavors", []):
            name = f["name"]
            if any(s in name for s in SKIP) or not f.get("os-flavor-access:is_public", True):
                continue
            price = prices.get(name)
            flavors.append(Flavor(f["id"], name, f["vcpus"], f["ram"], f.get("disk", 0),
                                  f"≈€{price * 730:.0f}/мес · €{price:.4f}/час" if price else ""))
        flavors.sort(key=lambda f: (prices.get(f.name, 99), f.vcpus, f.ram_mb))
        return flavors[:20]

    async def cheapest_plan(self, region: str) -> tuple[Flavor, float]:
        flavors = await self.list_flavors(region)
        if not flavors:
            raise ProviderError("В этой локации нет тарифов")
        prices = LZ_PRICES if is_lz(region) else PRICES
        return flavors[0], prices.get(flavors[0].name, 0.01)  # per hour

    async def _public_net(self, region: str) -> str:
        nets = (await self._request("GET", "network", region, "/networks", params={"name": PUBLIC_NET}))["networks"]
        if not nets:  # a Local Zone may name its public network differently: take the external one
            nets = [n for n in (await self._request("GET", "network", region, "/networks"))["networks"]
                    if n.get("router:external")]
        if not nets:
            raise ProviderError(f"OVH: сеть {PUBLIC_NET} не найдена в {region}")
        return nets[0]["id"]

    async def ip_pools(self, region: str) -> list[IpPool]:
        try:
            return await super().ip_pools(region)  # Ext-Net subnets, when OVH shows them
        except Exception:  # a broken/slow Ext-Net listing must not block the IP picker
            return []

    async def create_port(self, region: str, network_id: str | None, subnet_id: str | None):
        return await super().create_port(region, network_id or await self._public_net(region), subnet_id)

    async def create_server(self, region: str, name: str, flavor: Flavor, image_id: str,
                            network_id: str | None, boot_volume_gb: int, port_id: str | None = None,
                            metadata: dict | None = None, ssh_key: str | None = None,
                            extra_keys: list[str] | None = None) -> Server:
        if not port_id and not network_id:
            network_id = await self._public_net(region)
        return await super().create_server(region, name, flavor, image_id, network_id, boot_volume_gb,
                                           port_id, None, ssh_key, extra_keys)

    async def get_server(self, region: str, server_id: str) -> Server:
        s = await super().get_server(region, server_id)
        s.ipv4 = [ip for ip in s.ipv4 if not ip.startswith(("10.", "192.168.", "172.16."))]
        return s
