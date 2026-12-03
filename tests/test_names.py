"""Server names: set on the order summary (numbered for several servers), shown in «Мои серверы», renamed later."""
import asyncio
import tempfile
from datetime import datetime

from aiogram import Bot, Dispatcher
from aiogram.types import Chat, Message, Update, User

from bot import db
from bot.config import config
from bot.handlers import accounts, buy, menu, servers, update
from bot.providers import Server
from tests.test_servers_update import UID, FakeSession, cb_update


def text_update(n, text):
    user = User(id=UID, is_bot=False, first_name="A")
    return Update(update_id=n, message=Message(message_id=n, date=datetime.now(), chat=Chat(id=UID, type="private"),
                                               from_user=user, text=text))


def buttons(s):
    last = next(c for c in reversed(s.calls) if getattr(c, "reply_markup", None))
    return [b for row in last.reply_markup.inline_keyboard for b in row]


async def scenario():
    object.__setattr__(config, "db_path", tempfile.mkdtemp() + "/t.db")
    object.__setattr__(config, "admin_ids", {UID})
    object.__setattr__(config, "check_url", "")
    await db.init_db()
    acc = await db.add_account(UID, "upcloud", "me", "ucat_x", "")
    s = FakeSession()
    bot = Bot("1:x", session=s)
    dp = Dispatcher()
    for r in (menu.router, accounts.router, servers.router, buy.router, update.router):
        r._parent_router = None
    dp.include_routers(menu.router, accounts.router, servers.router, buy.router, update.router)
    ctx = dp.fsm.get_context(bot, UID, UID)
    await ctx.set_data({"provider": "upcloud", "account_id": acc, "region": "pl-waw1", "region_label": "🇵🇱 Варшава",
                        "prefixes": [], "targets": [], "network_id": None, "count": 2, "is_admin": True,
                        "image": {"id": "t", "name": "Ubuntu 24.04"},
                        "flavor": {"id": "1xCPU-1GB", "name": "1xCPU-1GB", "vcpus": 1, "ram_mb": 1024, "disk_gb": 25,
                                   "price": ""}})
    await dp.feed_update(bot, cb_update(1, "buy:confirm"))
    assert "🏷 Название: авто" in [b.text for b in buttons(s)]
    await dp.feed_update(bot, cb_update(2, "buy:name"))
    await dp.feed_update(bot, text_update(3, "  Poland <b>UpCloud</b>  "))
    confirm = s.texts()[-1]
    assert "🏷 Название: <b>Poland bUpCloud/b</b> (1…2)" in confirm, confirm
    assert (await ctx.get_data())["server_title"] == "Poland bUpCloud/b"
    await ctx.update_data(server_title="Poland UpCloud")

    async def fake_run(client, job, progress):
        for i, ip in enumerate(["94.237.1.1", "94.237.2.2"]):
            job.kept.append(Server(f"u{i}", f"vps-{i}", "ACTIVE", [ip], "pw"))
            await job.on_found(job.kept[-1])
        return job
    orig = buy.run_purchase
    buy.run_purchase = fake_run
    try:
        await dp.feed_update(bot, cb_update(4, "buy:go"))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if not buy.running_jobs():
                break
    finally:
        buy.run_purchase = orig
    rows = sorted(await db.list_servers(UID, 10), key=lambda r: r.ip)
    assert [r.name for r in rows] == ["Poland UpCloud 1", "Poland UpCloud 2"], [r.name for r in rows]
    found = [t for t in s.texts() if t.startswith("┌ 🖥")]
    assert "┌ 🖥 <b>Poland UpCloud 1</b>" in found[0]

    # «Мои серверы»: the name is in the lists; rename from the card
    await dp.feed_update(bot, cb_update(5, f"srv:p:upcloud"))
    assert "<b>Poland UpCloud 2</b> · <code>94.237.2.2</code>" in s.texts()[-1]
    assert any(b.text.startswith("🖥 Poland UpCloud 1 · 94.237.1.1") for b in buttons(s))
    await dp.feed_update(bot, cb_update(6, f"srv:{rows[0].id}"))
    assert "srv:ren:" in "".join(b.callback_data or "" for b in buttons(s))
    await dp.feed_update(bot, cb_update(7, f"srv:ren:{rows[0].id}"))
    await dp.feed_update(bot, text_update(8, "Warsaw main"))
    assert (await db.get_server(UID, rows[0].id)).name == "Warsaw main"
    assert "Переименовано" in s.texts()[-1] and "Warsaw main" in s.texts()[-1]


def test_names():
    asyncio.run(scenario())


if __name__ == "__main__":
    test_names()
    print("OK")
