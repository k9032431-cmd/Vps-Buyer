"""«Мои серверы»: blocked servers deleted with one tap (servers bought without the check are marked ⬜ and never
touched); search by IP shows the server card with a delete button."""
import asyncio
import tempfile

from aiogram import Bot, Dispatcher

from bot import db
from bot.config import config
from bot.handlers import accounts, buy, menu, servers, update
from tests.test_names import buttons, text_update
from tests.test_servers_update import UID, FakeSession, cb_update


async def scenario():
    object.__setattr__(config, "db_path", tempfile.mkdtemp() + "/t.db")
    object.__setattr__(config, "admin_ids", {UID})
    await db.init_db()
    acc = await db.add_account(UID, "hetzner", "me", "t", "")
    ids = {}
    for name, ip in (("ok", "1.1.1.1"), ("b1", "2.2.2.2"), ("b2", "2.2.2.3"), ("free", "3.3.3.3")):
        ids[ip] = await db.add_server(UID, acc, "fsn1", f"id-{name}", name, ip, "pw")
    await db.set_watch(ids["2.2.2.2"], "blocked", 2)
    await db.set_watch(ids["2.2.2.3"], "blocked", 2)
    await db.set_watch(ids["3.3.3.3"], "off", 0)  # bought «⬜ Без проверки»

    deleted = []

    async def fake_delete(uid, row):
        deleted.append(row.ip)
        await db.delete_server_row(uid, row.id)

    async def no_live(uid, a):
        return None
    servers._delete, servers._live = fake_delete, no_live
    s = FakeSession()
    bot = Bot("1:x", session=s)
    dp = Dispatcher()
    for r in (menu.router, accounts.router, servers.router, buy.router, update.router):
        r._parent_router = None
    dp.include_routers(menu.router, accounts.router, servers.router, buy.router, update.router)

    await dp.feed_update(bot, cb_update(1, "servers"))
    main = s.texts()[-1]
    assert "Заблокированных: <b>2</b>" in main and "без проверки: <b>1</b>" in main, main
    labels = [b.text for b in buttons(s)]
    assert "🚫 Удалить заблокированные · 2" in labels and "🔎 Найти сервер по IP" in labels, labels

    # search: exact IP → the card with delete; a part → a list; nothing → «не найдено»
    await dp.feed_update(bot, cb_update(2, "srv:find"))
    await dp.feed_update(bot, text_update(3, "вот этот 3.3.3.3 пожалуйста"))
    card = s.texts()[-1]
    assert "Найдено" in card and "3.3.3.3" in card and "без проверки" in card, card
    assert f"srv:del:{ids['3.3.3.3']}" in [b.callback_data for b in buttons(s)]
    await dp.feed_update(bot, cb_update(4, "srv:find"))
    await dp.feed_update(bot, text_update(5, "2.2.2"))
    assert "Найдено: 2" in s.texts()[-1]
    await dp.feed_update(bot, cb_update(6, "srv:find"))
    await dp.feed_update(bot, text_update(7, "9.9.9.9"))
    assert "Не найдено" in s.texts()[-1]

    # one tap: blocked ones gone, the unchecked and the working ones stay
    await dp.feed_update(bot, cb_update(8, "srv:delblk"))
    assert sorted(deleted) == ["2.2.2.2", "2.2.2.3"], deleted
    assert sorted(r.ip for r in await db.list_servers(UID, 10)) == ["1.1.1.1", "3.3.3.3"]
    assert "не тронуты" in s.texts()[-1]


def test_find_blocked():
    orig = servers._delete, servers._live
    try:
        asyncio.run(scenario())
    finally:
        servers._delete, servers._live = orig


if __name__ == "__main__":
    test_find_blocked()
    print("OK")
