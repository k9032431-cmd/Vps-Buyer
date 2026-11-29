"""«📄 Все IP файлом»: whole subnets behind the chosen blocks and every IP of them as text files;
OpenStack ports fall back to "any IP of the network" when the cloud forbids choosing the subnet."""
import asyncio
import tempfile

from aiogram import Bot, Dispatcher
from aiogram.methods import SendDocument

from bot import db
from bot.config import config
from bot.handlers import accounts, buy, menu, servers, update
from bot.handlers.buy import export_networks
from bot.providers import ProviderError
from bot.providers.hostvds import HostVDSClient
from tests.test_servers_update import UID, FakeSession, cb_update


def nets(pools, chosen):
    return [str(n) for n in export_networks(pools, chosen)]


async def port_policy():
    c = HostVDSClient("http://127.0.0.1:9", "u", "p", "u")
    c._sg["r"] = "sg"
    sent = []

    async def request(method, service, region, path, json=None, params=None, **kw):
        sent.append(dict(json["port"]))
        if "fixed_ips" in json["port"]:
            raise ProviderError('POST network/ports → 403: {"NeutronError": {"type": "PolicyNotAuthorized", "message": '
                                '"(rule:create_port and (rule:create_port:fixed_ips:subnet_id)) is disallowed by policy"}}',
                                403)
        return {"port": {"id": "p1", "fixed_ips": [{"ip_address": "185.190.52.7"}]}}
    c._request = request
    assert await c.create_port("r", "net", "sub") == ("p1", "185.190.52.7")
    assert await c.create_port("r", "net", "sub") == ("p1", "185.190.52.7")
    assert ["fixed_ips" in p for p in sent] == [True, False, False], "asked once, then the network only"


async def handler():
    object.__setattr__(config, "db_path", tempfile.mkdtemp() + "/t.db")
    object.__setattr__(config, "admin_ids", {UID})
    await db.init_db()
    s = FakeSession()
    bot = Bot("1:x", session=s)
    dp = Dispatcher()
    for r in (menu.router, accounts.router, servers.router, buy.router, update.router):
        r._parent_router = None
    dp.include_routers(menu.router, accounts.router, servers.router, buy.router, update.router)
    ctx = dp.fsm.get_context(bot, UID, UID)
    await ctx.set_data({"provider": "hostvds", "region": "eu-north3", "region_label": "🇫🇮 Хельсинки",
                        "pools": [{"prefix": "185.190.52", "cidrs": ["185.190.52.0/22"]},
                                  {"prefix": "185.190.53", "cidrs": ["185.190.52.0/22"]},
                                  {"prefix": "95.182.87", "cidrs": ["95.182.87.5"]}],
                        "selected": [], "custom": []})
    await dp.feed_update(bot, cb_update(1, "buy:ipexport"))
    docs = [c for c in s.calls if isinstance(c, SendDocument)]
    assert [d.document.filename for d in docs] == ["subnets_hostvds_eu-north3.txt", "ips_hostvds_eu-north3.txt"]
    subnets = docs[0].document.data.decode().split()
    ips = docs[1].document.data.decode().split()
    assert subnets == ["95.182.87.0/24", "185.190.52.0/24", "185.190.53.0/24", "185.190.54.0/24",
                       "185.190.55.0/24"], subnets
    assert len(ips) == 254 + 1022 and ips[0] == "95.182.87.1" and "185.190.55.254" in ips and "185.190.52.0" not in ips
    # only the chosen one
    await ctx.update_data(selected=[2])
    await dp.feed_update(bot, cb_update(2, "buy:ipexport"))
    docs = [c for c in s.calls if isinstance(c, SendDocument)][2:]
    assert docs[0].document.data.decode().split() == ["95.182.87.0/24"]


async def custom_list():
    """A long list of working subnets pasted over several messages and as a .txt file is taken whole."""
    import io
    from datetime import datetime
    from aiogram.types import Chat, Document, Message, Update, User
    from bot.handlers.buy import parse_prefixes
    found, skipped = parse_prefixes("5.9.0.0/23\n~~5.9.2.0/24~~\n5.9.3.32/28, 46.4.186.0/24 junk 5.9.4.17 300.1.1.1")
    assert found == ["5.9.0.0/23", "5.9.2.0/24", "5.9.3.32/28", "46.4.186.0/24", "5.9.4.17/32"] and skipped == 2
    s = FakeSession()
    bot = Bot("1:x", session=s)
    dp = Dispatcher()
    for r in (menu.router, accounts.router, servers.router, buy.router, update.router):
        r._parent_router = None
    dp.include_routers(menu.router, accounts.router, servers.router, buy.router, update.router)
    ctx = dp.fsm.get_context(bot, UID, UID)
    await ctx.set_data({"provider": "hetzner", "region": "fsn1", "region_label": "🇩🇪 Фалькенштайн", "account_id": 1,
                        "pools": [{"prefix": "5.9.2.0/24", "cidrs": []}], "selected": [], "custom": [], "is_admin": True})
    await dp.feed_update(bot, cb_update(1, "buy:ip:custom"))
    user = User(id=UID, is_bot=False, first_name="A")

    def msg(n, text=None, document=None):
        return Update(update_id=n, message=Message(message_id=n, date=datetime.now(), chat=Chat(id=UID, type="private"),
                                                    from_user=user, text=text, document=document))
    first = "\n".join(f"46.4.{i}.0/27" for i in range(150)) + "\n5.9.2.0/24"  # ~3000 chars
    await dp.feed_update(bot, msg(2, first))
    assert "Добавлено: <b>151</b>" in s.texts()[-1]
    await dp.feed_update(bot, msg(3, "46.4.200.0/26\n46.4.0.0/27"))  # the rest of a split message (+ a repeat)
    assert "Добавлено: <b>1</b>" in s.texts()[-1] and "всего своих: <b>151</b>" in s.texts()[-1]
    orig = bot.download

    async def download(doc, *a, **k):
        return io.BytesIO("\n".join(f"5.9.{i}.32/28" for i in range(3, 103)).encode())
    bot.download = download
    try:
        await dp.feed_update(bot, msg(4, document=Document(file_id="f", file_unique_id="u", file_name="ok.txt",
                                                              file_size=2000)))
    finally:
        bot.download = orig
    assert "всего своих: <b>251</b>" in s.texts()[-1]
    data = await ctx.get_data()
    assert data["selected"] == [0], "a listed subnet is ticked, not added twice"
    await dp.feed_update(bot, cb_update(5, "buy:ipback"))  # «✅ Готово»
    screen = s.texts()[-1]
    assert "Добавлено вручную: <b>251</b>" in screen and "и ещё 241" in screen and len(screen) < 4096
    await dp.feed_update(bot, cb_update(6, "buy:ipok"))
    data = await ctx.get_data()
    assert len(data["prefixes"]) == 252 and "5.9.3.32/28" in data["prefixes"]


async def marks_scenario():
    """Own subnets that are in the provider's list get ticked (anywhere in it); smaller ones mark their /24."""
    from datetime import datetime
    from aiogram.types import Chat, Message, Update, User
    s = FakeSession()
    bot = Bot("1:x", session=s)
    dp = Dispatcher()
    for r in (menu.router, accounts.router, servers.router, buy.router, update.router):
        r._parent_router = None
    dp.include_routers(menu.router, accounts.router, servers.router, buy.router, update.router)
    ctx = dp.fsm.get_context(bot, UID, UID)
    pools = [{"prefix": f"5.9.{i}.0/24", "cidrs": []} for i in range(200)]
    await ctx.set_data({"provider": "hetzner", "region": "fsn1", "region_label": "fsn1", "account_id": 1,
                        "pools": pools, "selected": [], "custom": [], "is_admin": True})
    await dp.feed_update(bot, cb_update(1, "buy:ip:custom"))
    user = User(id=UID, is_bot=False, first_name="A")
    await dp.feed_update(bot, Update(update_id=2, message=Message(
        message_id=2, date=datetime.now(), chat=Chat(id=UID, type="private"), from_user=user,
        text="5.9.150.0/24\n5.9.3.32/28\n5.9.7.0/24\n9.9.9.0/24")))
    assert "отмечено в списке: <b>2</b>" in s.texts()[-1] and "всего своих: <b>2</b>" in s.texts()[-1]
    data = await ctx.get_data()
    assert data["selected"] == [7, 150] and data["custom"] == ["5.9.3.32/28", "9.9.9.0/24"]
    await dp.feed_update(bot, cb_update(3, "buy:ipback"))
    groups = s.texts()[-1]
    assert "✅ <code>5.9.#.#</code>" in groups and "✏️ свои в 1" in groups, groups
    await dp.feed_update(bot, cb_update(4, "buy:ipg:5.9"))
    sub = s.texts()[-1]
    assert "✏️ <code>5.9.3.0/24</code>" in sub and "✅ <code>5.9.7.0/24</code>" in sub


def test_export():
    # whole known subnets, /24 for blocks learned from single IPs, CIDRs as they are, overlaps merged
    pools = [{"prefix": "185.190.52", "cidrs": ["185.190.52.0/22"]}, {"prefix": "185.190.53", "cidrs": ["185.190.52.0/22"]},
             {"prefix": "95.182.87", "cidrs": ["95.182.87.5", "95.182.87.9"]}]
    assert nets(pools, ["185.190.52", "185.190.53", "95.182.87"]) == ["95.182.87.0/24", "185.190.52.0/22"]
    assert nets([], ["142.93.96.0/20", "142.93.100.0/24"]) == ["142.93.96.0/20"]
    assert nets([], ["5.188"]) == ["5.188.0.0/16"]
    # big lists: .txt up to the Telegram limit, one .zip above it, zip parts only when even that is too big
    import io
    import ipaddress
    import zipfile
    from bot.handlers import buy as b
    big = [ipaddress.ip_network("10.0.0.0/12")]  # ~1M IPs
    orig = b.TG_FILE_LIMIT
    try:
        b.TG_FILE_LIMIT = 10 * 1024 * 1024
        files = b.export_files("x", big)
        assert [f for f, _ in files] == ["ips_x.zip"]
        inner = zipfile.ZipFile(io.BytesIO(files[0][1])).read("ips_x.txt").decode().split()
        assert len(inner) == 2 ** 20 - 2 and inner[0] == "10.0.0.1"
        b.TG_FILE_LIMIT = 200_000
        parts = b.export_files("x", big)
        assert len(parts) > 1 and all(len(blob) <= b.TG_FILE_LIMIT for _, blob in parts), [len(x) for _, x in parts]
        joined = [ip for _, blob in parts for n in zipfile.ZipFile(io.BytesIO(blob)).namelist()
                  for ip in zipfile.ZipFile(io.BytesIO(blob)).read(n).decode().split()]
        assert joined == inner, "parts hold every IP once, in order"
    finally:
        b.TG_FILE_LIMIT = orig
    asyncio.run(port_policy())
    asyncio.run(handler())
    asyncio.run(custom_list())
    asyncio.run(marks_scenario())


if __name__ == "__main__":
    test_export()
    print("OK")
