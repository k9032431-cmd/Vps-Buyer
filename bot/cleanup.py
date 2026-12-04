"""Leftovers of the bot: trial servers (named vps-… / ipscan-…) that no user owns in the bot — a delete that
did not go through during a purchase. They are removed automatically, but never while a purchase or a
scan is running (its fresh servers are not saved yet and would look the same)."""
import asyncio
import logging

from . import db
from .providers import Server, make_client as _make


def make_client(acc: db.Account):
    return _make(acc.provider, acc.username, acc.password, acc.project_name)

log = logging.getLogger(__name__)
BOT_NAMES = ("vps-", "ipscan-")
_RUNNING: set[asyncio.Task] = set()
_CLEANING: set[tuple] = set()  # accounts being cleaned now


def is_leftover(s: Server, known: set[str]) -> bool:
    return s.id not in known and s.name.startswith(BOT_NAMES)


def busy() -> bool:
    from .handlers.buy import running_jobs  # a purchase / scan has servers not saved yet
    return bool(running_jobs())


async def delete_leftovers(acc: db.Account, leftovers: list[Server]) -> int:
    key = (acc.provider, acc.password)
    if key in _CLEANING or busy():
        return 0
    _CLEANING.add(key)
    done = 0
    try:
        async with make_client(acc) as client:
            for s in leftovers:
                if busy():
                    break
                try:
                    await client.delete_server(s.region, s.id)
                    done += 1
                except Exception as e:
                    log.info("leftover %s not deleted: %s", s.id, e)
    finally:
        _CLEANING.discard(key)
    if done:
        log.info("deleted %d leftover servers in %s account %s", done, acc.provider, acc.id)
    return done


def delete_in_background(acc: db.Account, leftovers: list[Server]) -> None:
    task = asyncio.create_task(delete_leftovers(acc, leftovers))
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)


async def clean_all() -> int:
    """Every connected account (each API key once): delete the bot's leftovers."""
    if busy():
        return 0
    known = await db.known_server_ids()
    seen, total = set(), 0
    for acc in await db.all_accounts():
        key = (acc.provider, acc.password)
        if key in seen:
            continue
        seen.add(key)
        try:
            async with make_client(acc) as client:
                if not hasattr(client, "list_servers"):
                    continue
                live = await asyncio.wait_for(client.list_servers(), 60)
        except Exception as e:
            log.info("cleanup: %s account %s not listed: %s", acc.provider, acc.id, e)
            continue
        leftovers = [s for s in live if is_leftover(s, known)]
        if leftovers:
            total += await delete_leftovers(acc, leftovers)
    return total
