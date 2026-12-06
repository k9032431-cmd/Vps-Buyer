import json
import os
from dataclasses import dataclass

import aiosqlite
from cryptography.fernet import Fernet

from .config import config

_fernet = Fernet(config.encryption_key.encode()) if config.encryption_key else None


def _enc(value: str) -> str:
    return _fernet.encrypt(value.encode()).decode() if _fernet else value


def _dec(value: str) -> str:
    return _fernet.decrypt(value.encode()).decode() if _fernet else value


@dataclass
class Account:
    id: int
    user_id: int
    provider: str
    username: str
    password: str
    project_name: str


SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    provider TEXT NOT NULL,
    username TEXT NOT NULL,
    password TEXT NOT NULL,
    project_name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS servers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    account_id INTEGER NOT NULL,
    region TEXT NOT NULL,
    server_id TEXT NOT NULL,
    name TEXT NOT NULL,
    ip TEXT NOT NULL,
    admin_pass TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,              -- pending | approved | denied
    requested_at TEXT DEFAULT CURRENT_TIMESTAMP,
    decided_at TEXT,
    decided_by INTEGER
);
CREATE TABLE IF NOT EXISTS ip_seen (
    provider TEXT NOT NULL,
    region TEXT NOT NULL,
    ip TEXT NOT NULL,
    PRIMARY KEY (provider, region, ip)
);
CREATE TABLE IF NOT EXISTS check_blocks (
    provider TEXT NOT NULL,
    region TEXT NOT NULL,
    block TEXT NOT NULL,             -- a.b.c (/24)
    passed INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (provider, region, block)
);
CREATE TABLE IF NOT EXISTS visitors (    -- everyone who ever wrote to the bot (with or without access)
    user_id INTEGER PRIMARY KEY,
    username TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL DEFAULT '',
    first_seen TEXT DEFAULT CURRENT_TIMESTAMP,
    blocked INTEGER NOT NULL DEFAULT 0  -- the person blocked the bot: no more broadcasts
);
CREATE TABLE IF NOT EXISTS monitor (      -- watching bought servers: blocked ones are not checked again
    server_row INTEGER PRIMARY KEY,       -- servers.id
    state TEXT NOT NULL DEFAULT 'watch',  -- watch | blocked
    fails INTEGER NOT NULL DEFAULT 0,     -- failed checks in a row
    checked_at TEXT
);
CREATE TABLE IF NOT EXISTS presets (     -- subnets the admin chose for everyone, per provider + location
    provider TEXT NOT NULL,
    region TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    prefixes TEXT NOT NULL,          -- JSON list of prefixes / CIDRs
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (provider, region)
);
CREATE TABLE IF NOT EXISTS ssh_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    public_key TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS subnets_seen (
    provider TEXT NOT NULL,
    region TEXT NOT NULL,
    cidr TEXT NOT NULL,
    PRIMARY KEY (provider, region, cidr)
);
CREATE TABLE IF NOT EXISTS region_geo (
    provider TEXT NOT NULL,
    region TEXT NOT NULL,
    country TEXT NOT NULL,
    city TEXT NOT NULL,
    PRIMARY KEY (provider, region)
);
"""


async def init_db() -> None:
    os.makedirs(os.path.dirname(config.db_path) or ".", exist_ok=True)
    async with aiosqlite.connect(config.db_path) as db:
        await db.executescript(SCHEMA)
        await db.commit()


async def add_account(user_id: int, provider: str, username: str, password: str, project_name: str) -> int:
    async with aiosqlite.connect(config.db_path) as db:
        cur = await db.execute(
            "INSERT INTO accounts (user_id, provider, username, password, project_name) VALUES (?,?,?,?,?)",
            (user_id, provider, username, _enc(password), project_name),
        )
        await db.commit()
        return cur.lastrowid


async def list_accounts(user_id: int, provider: str) -> list[Account]:
    async with aiosqlite.connect(config.db_path) as db:
        rows = await (await db.execute(
            "SELECT id, user_id, provider, username, password, project_name FROM accounts "
            "WHERE user_id=? AND provider=? ORDER BY id", (user_id, provider),
        )).fetchall()
    return [Account(r[0], r[1], r[2], r[3], _dec(r[4]), r[5]) for r in rows]


async def get_account(user_id: int, account_id: int) -> Account | None:
    async with aiosqlite.connect(config.db_path) as db:
        r = await (await db.execute(
            "SELECT id, user_id, provider, username, password, project_name FROM accounts WHERE id=? AND user_id=?",
            (account_id, user_id),
        )).fetchone()
    return Account(r[0], r[1], r[2], r[3], _dec(r[4]), r[5]) if r else None


async def delete_account(user_id: int, account_id: int) -> None:
    async with aiosqlite.connect(config.db_path) as db:
        await db.execute("DELETE FROM accounts WHERE id=? AND user_id=?", (account_id, user_id))
        await db.commit()


async def add_server(user_id: int, account_id: int, region: str, server_id: str, name: str, ip: str,
                     admin_pass: str | None) -> int:
    async with aiosqlite.connect(config.db_path) as db:
        cur = await db.execute(
            "INSERT INTO servers (user_id, account_id, region, server_id, name, ip, admin_pass) VALUES (?,?,?,?,?,?,?)",
            (user_id, account_id, region, server_id, name, ip, _enc(admin_pass) if admin_pass else None),
        )
        await db.commit()
        return cur.lastrowid


async def count_servers(user_id: int) -> int:
    async with aiosqlite.connect(config.db_path) as db:
        r = await (await db.execute("SELECT COUNT(*) FROM servers WHERE user_id=?", (user_id,))).fetchone()
    return r[0]


async def count_accounts(user_id: int) -> int:
    async with aiosqlite.connect(config.db_path) as db:
        r = await (await db.execute("SELECT COUNT(*) FROM accounts WHERE user_id=?", (user_id,))).fetchone()
    return r[0]


@dataclass
class ServerRow:
    id: int
    account_id: int
    region: str
    server_id: str
    name: str
    ip: str
    admin_pass: str | None
    created_at: str


_SERVER_COLS = "id, account_id, region, server_id, name, ip, admin_pass, created_at"


def _server(r) -> ServerRow:
    return ServerRow(r[0], r[1], r[2], r[3], r[4], r[5], _dec(r[6]) if r[6] else None, r[7])


async def list_servers(user_id: int, limit: int = 50) -> list[ServerRow]:
    async with aiosqlite.connect(config.db_path) as db:
        rows = await (await db.execute(
            f"SELECT {_SERVER_COLS} FROM servers WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit),
        )).fetchall()
    return [_server(r) for r in rows]


async def get_server(user_id: int, row_id: int) -> ServerRow | None:
    async with aiosqlite.connect(config.db_path) as db:
        r = await (await db.execute(
            f"SELECT {_SERVER_COLS} FROM servers WHERE id=? AND user_id=?", (row_id, user_id))).fetchone()
    return _server(r) if r else None


async def delete_server_row(user_id: int, row_id: int) -> None:
    async with aiosqlite.connect(config.db_path) as db:
        await db.execute("DELETE FROM servers WHERE id=? AND user_id=?", (row_id, user_id))
        await db.commit()


async def get_region_geo(provider: str, region: str) -> tuple[str, str] | None:
    async with aiosqlite.connect(config.db_path) as db:
        r = await (await db.execute(
            "SELECT country, city FROM region_geo WHERE provider=? AND region=?", (provider, region))).fetchone()
    return (r[0], r[1]) if r else None


async def set_region_geo(provider: str, region: str, country: str, city: str) -> None:
    async with aiosqlite.connect(config.db_path) as db:
        await db.execute("INSERT OR REPLACE INTO region_geo (provider, region, country, city) VALUES (?,?,?,?)",
                         (provider, region, country, city))
        await db.commit()


async def add_seen_ips(provider: str, region: str, ips: list[str]) -> None:
    async with aiosqlite.connect(config.db_path) as db:
        await db.executemany("INSERT OR IGNORE INTO ip_seen (provider, region, ip) VALUES (?,?,?)",
                             [(provider, region, ip) for ip in ips])
        await db.commit()


async def seen_ips(provider: str, region: str) -> list[str]:
    async with aiosqlite.connect(config.db_path) as db:
        rows = await (await db.execute(
            "SELECT ip FROM ip_seen WHERE provider=? AND region=?", (provider, region))).fetchall()
    return [r[0] for r in rows]


async def update_server_password(user_id: int, row_id: int, password: str) -> None:
    async with aiosqlite.connect(config.db_path) as db:
        await db.execute("UPDATE servers SET admin_pass=? WHERE id=? AND user_id=?", (_enc(password), row_id, user_id))
        await db.commit()


# ---------- access (users approved by an admin) ----------
@dataclass
class BotUser:
    user_id: int
    username: str
    full_name: str
    status: str
    requested_at: str
    decided_at: str | None


_USER_COLS = "user_id, username, full_name, status, requested_at, decided_at"


async def get_user(user_id: int) -> BotUser | None:
    async with aiosqlite.connect(config.db_path) as db:
        r = await (await db.execute(f"SELECT {_USER_COLS} FROM users WHERE user_id=?", (user_id,))).fetchone()
    return BotUser(*r) if r else None


async def request_access(user_id: int, username: str, full_name: str) -> None:
    async with aiosqlite.connect(config.db_path) as db:
        await db.execute(
            "INSERT INTO users (user_id, username, full_name, status) VALUES (?,?,?, 'pending') "
            "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, full_name=excluded.full_name, "
            "status='pending', requested_at=CURRENT_TIMESTAMP, decided_at=NULL, decided_by=NULL",
            (user_id, username, full_name))
        await db.commit()


async def set_user_status(user_id: int, status: str, admin_id: int, username: str = "", full_name: str = "") -> None:
    async with aiosqlite.connect(config.db_path) as db:
        await db.execute(
            "INSERT INTO users (user_id, username, full_name, status, decided_at, decided_by) "
            "VALUES (?,?,?,?, CURRENT_TIMESTAMP, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET status=excluded.status, decided_at=CURRENT_TIMESTAMP, "
            "decided_by=excluded.decided_by",
            (user_id, username, full_name, status, admin_id))
        await db.commit()


async def list_users(status: str) -> list[BotUser]:
    async with aiosqlite.connect(config.db_path) as db:
        rows = await (await db.execute(
            f"SELECT {_USER_COLS} FROM users WHERE status=? ORDER BY requested_at DESC", (status,))).fetchall()
    return [BotUser(*r) for r in rows]


async def add_subnets(provider: str, region: str, cidrs: list[str]) -> None:
    if not cidrs:
        return
    async with aiosqlite.connect(config.db_path) as db:
        await db.executemany("INSERT OR IGNORE INTO subnets_seen (provider, region, cidr) VALUES (?,?,?)",
                             [(provider, region, c) for c in cidrs])
        await db.commit()


async def subnets(provider: str, region: str) -> list[str]:
    async with aiosqlite.connect(config.db_path) as db:
        rows = await (await db.execute(
            "SELECT cidr FROM subnets_seen WHERE provider=? AND region=?", (provider, region))).fetchall()
    return [r[0] for r in rows]


# ---------- SSH public keys (per user) ----------
async def add_ssh_key(user_id: int, name: str, public_key: str) -> int:
    async with aiosqlite.connect(config.db_path) as db:
        row = await (await db.execute("SELECT id FROM ssh_keys WHERE user_id=? AND public_key=?",
                                      (user_id, public_key))).fetchone()
        if row:
            return row[0]
        cur = await db.execute("INSERT INTO ssh_keys (user_id, name, public_key) VALUES (?,?,?)",
                               (user_id, name, public_key))
        await db.commit()
        return cur.lastrowid


async def list_ssh_keys(user_id: int) -> list[tuple[int, str, str]]:
    async with aiosqlite.connect(config.db_path) as db:
        return await (await db.execute("SELECT id, name, public_key FROM ssh_keys WHERE user_id=? ORDER BY id",
                                       (user_id,))).fetchall()


async def get_ssh_key(user_id: int, key_id: int) -> tuple[int, str, str] | None:
    async with aiosqlite.connect(config.db_path) as db:
        return await (await db.execute("SELECT id, name, public_key FROM ssh_keys WHERE id=? AND user_id=?",
                                       (key_id, user_id))).fetchone()


async def delete_ssh_key(user_id: int, key_id: int) -> None:
    async with aiosqlite.connect(config.db_path) as db:
        await db.execute("DELETE FROM ssh_keys WHERE id=? AND user_id=?", (key_id, user_id))
        await db.commit()


# ---------- "only working" check results per /24 block ----------
async def check_stats(provider: str, region: str) -> dict[str, list[int]]:
    async with aiosqlite.connect(config.db_path) as db:
        rows = await (await db.execute("SELECT block, passed, failed FROM check_blocks WHERE provider=? AND region=?",
                                       (provider, region))).fetchall()
    return {b: [p, 0] for b, p, f in rows}  # failed checks no longer mark a block as bad


async def add_check_results(provider: str, region: str, results: list[tuple[str, bool]]) -> None:
    if not results:
        return
    async with aiosqlite.connect(config.db_path) as db:
        for block, passed in results:
            if not passed:
                continue  # only working subnets are remembered
            await db.execute(
                "INSERT INTO check_blocks (provider, region, block, passed, failed) VALUES (?,?,?,?,?) "
                "ON CONFLICT(provider, region, block) DO UPDATE SET passed=passed+excluded.passed, "
                "failed=failed+excluded.failed", (provider, region, block, int(passed), int(not passed)))
        await db.commit()


# ---------- admin's subnets for everyone ----------
async def get_preset(provider: str, region: str) -> list[str]:
    async with aiosqlite.connect(config.db_path) as db:
        row = await (await db.execute("SELECT prefixes FROM presets WHERE provider=? AND region=?",
                                      (provider, region))).fetchone()
    return json.loads(row[0]) if row else []


async def set_preset(provider: str, region: str, label: str, prefixes: list[str]) -> None:
    async with aiosqlite.connect(config.db_path) as db:
        if prefixes:
            await db.execute(
                "INSERT INTO presets (provider, region, label, prefixes) VALUES (?,?,?,?) "
                "ON CONFLICT(provider, region) DO UPDATE SET label=excluded.label, prefixes=excluded.prefixes, "
                "updated_at=CURRENT_TIMESTAMP", (provider, region, label, json.dumps(prefixes)))
        else:
            await db.execute("DELETE FROM presets WHERE provider=? AND region=?", (provider, region))
        await db.commit()


async def list_presets() -> list[tuple[str, str, str, list[str]]]:
    async with aiosqlite.connect(config.db_path) as db:
        rows = await (await db.execute(
            "SELECT provider, region, label, prefixes FROM presets ORDER BY provider, label")).fetchall()
    return [(p, r, label, json.loads(x)) for p, r, label, x in rows]


# ---------- everyone who used the bot (for announcements) ----------
async def touch_visitor(user_id: int, username: str, full_name: str) -> None:
    async with aiosqlite.connect(config.db_path) as db:
        await db.execute(
            "INSERT INTO visitors (user_id, username, full_name) VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE "
            "SET username=excluded.username, full_name=excluded.full_name, blocked=0",
            (user_id, username or "", full_name or ""))
        await db.commit()


async def broadcast_recipients() -> list[int]:
    """Visitors who haven't blocked the bot, plus users and account owners known from before visitors existed."""
    async with aiosqlite.connect(config.db_path) as db:
        rows = await (await db.execute(
            "SELECT user_id FROM visitors WHERE blocked=0 UNION SELECT user_id FROM users "
            "WHERE user_id NOT IN (SELECT user_id FROM visitors WHERE blocked=1) "
            "UNION SELECT user_id FROM accounts WHERE user_id NOT IN (SELECT user_id FROM visitors WHERE blocked=1)"
        )).fetchall()
    return sorted(r[0] for r in rows)


async def mark_blocked(user_id: int) -> None:
    async with aiosqlite.connect(config.db_path) as db:
        await db.execute("INSERT INTO visitors (user_id, blocked) VALUES (?, 1) "
                         "ON CONFLICT(user_id) DO UPDATE SET blocked=1", (user_id,))
        await db.commit()


async def reset_check_stats(provider: str, region: str, only_failed: bool = True) -> int:
    """Forget failed checks of a location (blocks marked 🚫 by mistake)."""
    async with aiosqlite.connect(config.db_path) as db:
        if only_failed:
            cur = await db.execute("UPDATE check_blocks SET failed=0 WHERE provider=? AND region=? AND failed>0",
                                   (provider, region))
        else:
            cur = await db.execute("DELETE FROM check_blocks WHERE provider=? AND region=?", (provider, region))
        await db.commit()
        return cur.rowcount


# ---------- watching bought servers ----------
async def servers_to_watch(grace_seconds: int) -> list[tuple[int, int, str, "ServerRow"]]:
    """(user_id, fails, provider, server) of every saved server that is not blocked and old enough."""
    async with aiosqlite.connect(config.db_path) as db:
        rows = await (await db.execute(
            f"SELECT s.user_id, COALESCE(m.fails, 0), a.provider, {', '.join('s.' + c.strip() for c in _SERVER_COLS.split(','))} "
            "FROM servers s LEFT JOIN monitor m ON m.server_row = s.id LEFT JOIN accounts a ON a.id = s.account_id "
            "WHERE COALESCE(m.state, 'watch') = 'watch' "
            "AND (julianday('now') - julianday(s.created_at)) * 86400 >= ?", (grace_seconds,))).fetchall()
    return [(r[0], r[1], r[2] or "", _server(r[3:])) for r in rows]


async def set_watch(server_row: int, state: str, fails: int) -> None:
    async with aiosqlite.connect(config.db_path) as db:
        await db.execute(
            "INSERT INTO monitor (server_row, state, fails, checked_at) VALUES (?,?,?,CURRENT_TIMESTAMP) "
            "ON CONFLICT(server_row) DO UPDATE SET state=excluded.state, fails=excluded.fails, "
            "checked_at=CURRENT_TIMESTAMP", (server_row, state, fails))
        await db.commit()


async def blocked_servers(user_id: int) -> set[int]:
    async with aiosqlite.connect(config.db_path) as db:
        rows = await (await db.execute(
            "SELECT m.server_row FROM monitor m JOIN servers s ON s.id = m.server_row "
            "WHERE s.user_id=? AND m.state='blocked'", (user_id,))).fetchall()
    return {r[0] for r in rows}


async def unchecked_servers(user_id: int) -> set[int]:
    """Servers bought without the check («⬜ Без проверки»): never checked, never deleted by the bot."""
    async with aiosqlite.connect(config.db_path) as db:
        rows = await (await db.execute(
            "SELECT m.server_row FROM monitor m JOIN servers s ON s.id = m.server_row "
            "WHERE s.user_id=? AND m.state='off'", (user_id,))).fetchall()
    return {r[0] for r in rows}


async def find_servers(user_id: int, query: str, limit: int = 20) -> list["ServerRow"]:
    """The user's saved servers by IP (exact first, then a part of it) or by name."""
    q = query.strip()
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    async with aiosqlite.connect(config.db_path) as db:
        rows = await (await db.execute(
            f"SELECT {_SERVER_COLS} FROM servers WHERE user_id=? AND (ip=? OR ip LIKE ? ESCAPE '\\' "
            "OR name LIKE ? ESCAPE '\\') ORDER BY (ip=?) DESC, id DESC LIMIT ?",
            (user_id, q, like, like, q, limit))).fetchall()
    return [_server(r) for r in rows]


async def rename_server(user_id: int, row_id: int, name: str) -> None:
    async with aiosqlite.connect(config.db_path) as db:
        await db.execute("UPDATE servers SET name=? WHERE id=? AND user_id=?", (name, row_id, user_id))
        await db.commit()


async def known_server_ids() -> set[str]:
    """Provider ids of every server the bot bought, for any user (others' servers are not leftovers)."""
    async with aiosqlite.connect(config.db_path) as db:
        rows = await (await db.execute("SELECT server_id FROM servers")).fetchall()
    return {r[0] for r in rows}


async def all_accounts() -> list[Account]:
    async with aiosqlite.connect(config.db_path) as db:
        rows = await (await db.execute(
            "SELECT id, user_id, provider, username, password, project_name FROM accounts")).fetchall()
    return [Account(r[0], r[1], r[2], r[3], _dec(r[4]), r[5]) for r in rows]
