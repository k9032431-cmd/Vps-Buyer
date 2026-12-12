"""Choosing a region must never leave «⏳ Смотрю свободные IP…» hanging: a provider that hangs falls
back after a timeout, and any error afterwards shows a retry screen."""
import asyncio
import tempfile

from aiogram import Bot, Dispatcher

from bot import db
from bot.config import config
from bot.handlers import accounts, buy, menu, servers, update
from bot.providers import IpPool
from tests.test_servers_update import UID, FakeSession, cb_update


class Hangs:
    async def __aenter__(self): return self
    async def __aexit__(self, *a): pass
    async def ip_pools(self, region):
        await asyncio.sleep(3600)


class Works(Hangs):
    async def ip_pools(self, region):
        return [IpPool("51.75.10", "ext", ["x"], "sub", None)]


async def run(client, break_render=False):
    async def cf(cb, state): return client
    buy._client_for = cf
    orig = buy.render_ip_screen
    if break_render:
        async def boom(*a, **k): raise RuntimeError("boom")
        buy.render_ip_screen = boom
    s = FakeSession(); bot = Bot("1:x", session=s); dp = Dispatcher()
    for r in (menu.router, accounts.router, servers.router, buy.router, update.router):
        r._parent_router = None
    dp.include_routers(menu.router, accounts.router, servers.router, buy.router, update.router)
    ctx = dp.fsm.get_context(bot, UID, UID)
    await ctx.set_data({"provider": "ovh", "account_id": ACC, "regions": ["DE1"],
                        "region_labels": {"DE1": "🇩🇪 Франкфурт · DE1"}})
    try:
        await asyncio.wait_for(dp.feed_update(bot, cb_update(1, "buy:reg:0")), 10)
    finally:
        buy.render_ip_screen = orig
    return s


async def main():
    global ACC
    object.__setattr__(config, "db_path", tempfile.mkdtemp() + "/t.db")
    object.__setattr__(config, "admin_ids", {UID})
    object.__setattr__(config, "auto_scout", 0)
    await db.init_db()
    ACC = await db.add_account(UID, "ovh", "u", "p", "proj")
    buy.IP_POOLS_TIMEOUT = 0.5

    s = await run(Hangs())  # hanging API → timeout, the picker still opens
    assert "Смотрю свободные IP" not in s.texts()[-1], s.texts()[-1]

    s = await run(Works())
    assert "51.75.10" in s.texts()[-1], s.texts()[-1]

    s = await run(Works(), break_render=True)  # any later error → retry screen, not a stuck «⏳»
    last = s.texts()[-1]
    assert "долго не отвечает" in last, last
    print("ok")


asyncio.run(main())
