"""Watching bought servers: every minute each server is checked the same way as at purchase. A server
that fails the check MONITOR_FAILS times in a row has a blocked IP — its owner gets a message with a
delete button, and the server is not checked again. A server that can't be logged into is not called
blocked (it may be off, deleted in the panel or busy)."""
import asyncio
import logging

from aiogram import Bot
from aiogram.types import InlineKeyboardButton as Btn
from aiogram.utils.text_decorations import html_decoration as hd

from . import checker, cleanup, db, sshkey
from .config import config
from .keyboards import kb
from .providers import PROVIDER_NAMES

log = logging.getLogger(__name__)
CLEAN_EVERY_ROUNDS = 10


def blocked_text(provider: str, row: db.ServerRow) -> str:
    return ("🚫 <b>Сервер заблокирован</b>\n\n"
            "IP сервера перестал работать — похоже, его заблокировали.\n\n"
            + (f"☁️ Провайдер: <b>{hd.quote(PROVIDER_NAMES.get(provider, provider))}</b>\n" if provider else "")
            + f"📍 Локация: {hd.quote(row.region)}\n"
            f"🌐 IP: <code>{row.ip}</code>\n"
            f"🏷 Имя: <code>{hd.quote(row.name)}</code>\n\n"
            "🗑 Удалите его, чтобы не платить зря, или оставьте — бот больше его не проверяет.")


def blocked_kb(row_id: int):
    return kb([Btn(text="🗑 Удалить сервер", callback_data=f"srv:del:{row_id}")],
              [Btn(text="👌 Оставить", callback_data=f"mon:keep:{row_id}")])


async def check_one(bot: Bot, user_id: int, fails: int, provider: str, row: db.ServerRow, key_file: str | None):
    ok, why = await checker.check_server(row.ip, config.check_url, password=row.admin_pass, key_file=key_file,
                                         ssh_timeout=30)
    if ok is None:  # could not log in: says nothing about the IP
        return
    if ok:
        if fails:
            await db.set_watch(row.id, "watch", 0)
        return
    fails += 1
    if fails < config.monitor_fails:
        await db.set_watch(row.id, "watch", fails)
        return
    await db.set_watch(row.id, "blocked", fails)
    log.info("server %s (%s) looks blocked: %s", row.id, row.ip, why)
    try:
        await bot.send_message(user_id, blocked_text(provider, row), reply_markup=blocked_kb(row.id))
    except Exception:
        log.exception("can't tell %s about blocked server %s", user_id, row.id)


async def run_round(bot: Bot) -> int:
    if not config.check_url:
        return 0
    servers = await db.servers_to_watch(config.monitor_grace)
    if not servers:
        return 0
    key_file = sshkey.bot_key()[0]
    sem = asyncio.Semaphore(max(1, config.monitor_parallel))

    async def one(item):
        async with sem:
            try:
                await check_one(bot, *item, key_file)
            except Exception:
                log.exception("watching server %s failed", item[3].id)
    await asyncio.gather(*(one(s) for s in servers))
    return len(servers)


async def run(bot: Bot) -> None:
    if config.monitor_every <= 0:
        return
    rounds = 0
    while True:
        started = asyncio.get_running_loop().time()
        try:
            await run_round(bot)
        except Exception:
            log.exception("monitor round failed")
        rounds += 1
        if rounds % CLEAN_EVERY_ROUNDS == 1:  # the bot's leftover trial servers, every ~10 minutes
            try:
                await cleanup.clean_all()
            except Exception:
                log.exception("leftover cleanup failed")
        await asyncio.sleep(max(5, config.monitor_every - (asyncio.get_running_loop().time() - started)))
