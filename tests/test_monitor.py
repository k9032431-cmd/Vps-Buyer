"""Watching bought servers: a server that fails the check twice in a row is reported once (delete / keep
buttons) and never checked again; a server that can't be logged into is not called blocked; fresh
servers wait; «👌 Оставить» keeps it; «Мои серверы» marks it 🚫."""
import asyncio
import tempfile

from aiogram import Bot, Dispatcher
from aiogram.methods import SendMessage

from bot import checker, db, monitor
from bot.config import config
from bot.handlers import accounts, buy, menu, servers, update
from tests.test_servers_update import UID, FakeSession, cb_update


async def scenario():
    object.__setattr__(config, "db_path", tempfile.mkdtemp() + "/t.db")
    object.__setattr__(config, "admin_ids", {UID})
    object.__setattr__(config, "monitor_grace", 0)
    await db.init_db()
    acc = await db.add_account(UID, "hetzner", "me", "t", "")
    rows = {}
    for name, ip in (("ok", "1.1.1.1"), ("blocked", "2.2.2.2"), ("nologin", "3.3.3.3"), ("flaky", "4.4.4.4")):
        await db.add_server(UID, acc, "fsn1", f"id-{name}", f"vps-{name}", ip, "pw")
    for r in await db.list_servers(UID, 100):
        rows[r.ip] = r.id
    checks = []
    results = {"1.1.1.1": [True] * 9, "2.2.2.2": [False] * 9, "3.3.3.3": [None] * 9,
               "4.4.4.4": [False, True, False, True, True, True]}

    async def fake_check(ip, url, password=None, key_file=None, ssh_timeout=0):
        checks.append(ip)
        return results[ip].pop(0), "x"
    orig = checker.check_server
    checker.check_server = fake_check
    s = FakeSession()
    bot = Bot("1:x", session=s)
    try:
        for _ in range(3):
            await monitor.run_round(bot)
    finally:
        checker.check_server = orig
    sent = [c for c in s.calls if isinstance(c, SendMessage)]
    assert len(sent) == 1, [c.text for c in sent]
    msg = sent[0]
    assert "Сервер заблокирован" in msg.text and "2.2.2.2" in msg.text and "Hetzner" in msg.text
    assert "turkmen" not in msg.text.lower() and "curl" not in msg.text.lower(), "how servers are checked stays hidden"
    buttons = [b.callback_data for row in msg.reply_markup.inline_keyboard for b in row]
    assert buttons == [f"srv:del:{rows['2.2.2.2']}", f"mon:keep:{rows['2.2.2.2']}"]
    assert checks.count("2.2.2.2") == 2, "blocked after 2 failures, then skipped"
    assert checks.count("1.1.1.1") == 3 and checks.count("3.3.3.3") == 3 and checks.count("4.4.4.4") == 3
    assert await db.blocked_servers(UID) == {rows["2.2.2.2"]}, "no login ≠ blocked; one failure ≠ blocked"

    # fresh servers wait
    object.__setattr__(config, "monitor_grace", 3600)
    assert await monitor.run_round(bot) == 0
    object.__setattr__(config, "monitor_grace", 0)

    # «👌 Оставить» and the 🚫 mark in the server card
    dp = Dispatcher()
    for r in (menu.router, accounts.router, servers.router, buy.router, update.router):
        r._parent_router = None
    dp.include_routers(menu.router, accounts.router, servers.router, buy.router, update.router)
    await dp.feed_update(bot, cb_update(1, f"mon:keep:{rows['2.2.2.2']}"))
    await dp.feed_update(bot, cb_update(2, f"srv:{rows['2.2.2.2']}"))
    assert "IP заблокирован" in s.texts()[-1]
    await dp.feed_update(bot, cb_update(3, f"srv:{rows['1.1.1.1']}"))
    assert "IP заблокирован" not in s.texts()[-1]


def test_monitor():
    asyncio.run(scenario())


if __name__ == "__main__":
    test_monitor()
    print("OK")
