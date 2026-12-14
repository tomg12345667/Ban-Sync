"""
Postgres access for the shared ban lists.

The tables belong to Halo (its "bansync" plugin creates them on startup), and
this bot reads and writes the same rows, so both bots work from one set of
lists. Keep the queries here in step with Halo's bansync/bansync.go.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

import asyncpg

HANDLER_HALO = "halo"
HANDLER_LITE = "lite"  # this bot

MODE_AUTO = "auto"
MODE_APPROVAL = "approval"
MODE_ALERT = "alert"  # no moderator permissions: only warn about members on a list
MODE_SEND_ONLY = "sendonly"  # share this server's bans, never receive any
SCOPE_MEMBERS = "members"
SCOPE_ALL = "all"

PENDING_BAN = "ban"
PENDING_UNBAN = "unban"
PENDING_ALERT = "alert"

PEER_CHANNEL = "bansync"

REQUIRED_TABLES = (
    "bansync_lists", "bansync_members", "bansync_entries",
    "bansync_guild_configs", "bansync_ignores", "bansync_pending",
)


@dataclass
class GuildConfig:
    guild_id: int
    mode: str = MODE_APPROVAL
    scope: str = SCOPE_MEMBERS
    approval_channel: int = 0
    share_bans: bool = True
    share_unbans: bool = True
    handler: str = HANDLER_HALO
    approver_roles: list[int] = field(default_factory=list)
    # Staff server link: cards and alerts go to staff_channel (in staff_guild) instead of approval_channel,
    # staff_roles there may press the buttons, and with staff_ban_log every ban here is logged there too.
    staff_guild: int = 0
    staff_channel: int = 0
    staff_roles: list[int] = field(default_factory=list)
    staff_ban_log: bool = False

    def normalize(self) -> None:
        if self.mode not in (MODE_AUTO, MODE_ALERT, MODE_SEND_ONLY):
            self.mode = MODE_APPROVAL
        if self.scope != SCOPE_ALL:
            self.scope = SCOPE_MEMBERS
        if self.handler != HANDLER_LITE:
            self.handler = HANDLER_HALO
        self.approver_roles = list(self.approver_roles or [])
        self.staff_roles = list(self.staff_roles or [])
        if not self.staff_guild or not self.staff_channel:
            self.clear_staff_link()

    @property
    def has_staff_link(self) -> bool:
        return bool(self.staff_guild and self.staff_channel)

    def clear_staff_link(self) -> None:
        self.staff_guild, self.staff_channel, self.staff_roles, self.staff_ban_log = 0, 0, [], False

    @property
    def receives(self) -> bool:
        return self.mode != MODE_SEND_ONLY

    @property
    def lite_handles(self) -> bool:
        return self.handler == HANDLER_LITE


@dataclass
class BanList:
    id: int
    name: str
    description: str = ""
    invite_code: str = ""
    servers: int = 0
    bans: int = 0


@dataclass
class Entry:
    list_id: int
    user_id: int
    reason: str
    source_guild_id: int = 0
    moderator: str = ""


def normalize_code(code: str) -> str:
    code = code.strip().upper().replace(" ", "")
    if len(code) == 12 and "-" not in code:
        code = f"{code[0:4]}-{code[4:8]}-{code[8:12]}"
    return code


_LIST_COLUMNS = """l.id, l.name, l.description, l.invite_code,
    (SELECT count(*) FROM bansync_members m WHERE m.list_id = l.id) AS servers,
    (SELECT count(*) FROM bansync_entries e WHERE e.list_id = l.id) AS bans"""


def _list(r) -> BanList:
    return BanList(id=r["id"], name=r["name"], description=r["description"], invite_code=r["invite_code"],
                   servers=r["servers"], bans=r["bans"])


def _entry(r) -> Entry:
    return Entry(list_id=r["list_id"], user_id=r["user_id"], reason=r["reason"],
                 source_guild_id=r["source_guild_id"], moderator=r["moderator"])


class Database:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.pool: Optional[asyncpg.Pool] = None
        self._listen_conn: Optional[asyncpg.Connection] = None

    async def connect(self) -> None:
        self.pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=5)
        missing = []
        for t in REQUIRED_TABLES:
            if not await self.pool.fetchval("SELECT to_regclass($1) IS NOT NULL", t):
                missing.append(t)
        if missing or not await self.pool.fetchval(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'bansync_guild_configs' AND column_name = 'staff_ban_log')"):
            raise SystemExit(
                "Halo's ban list tables are missing or out of date. Update Halo (the 'halo' branch) "
                "and start it once so it creates them, then start this bot.")

    async def close(self) -> None:
        if self._listen_conn:
            await self._listen_conn.close()
        if self.pool:
            await self.pool.close()

    # ---------- server settings ----------
    async def get_config(self, guild_id: int) -> GuildConfig:
        r = await self.pool.fetchrow(
            "SELECT mode, scope, approval_channel, share_bans, share_unbans, handler, approver_roles, "
            "staff_guild, staff_channel, staff_roles, staff_ban_log "
            "FROM bansync_guild_configs WHERE guild_id = $1", guild_id)
        cfg = GuildConfig(guild_id=guild_id)
        if r:
            cfg = GuildConfig(guild_id=guild_id, mode=r["mode"], scope=r["scope"],
                              approval_channel=r["approval_channel"], share_bans=r["share_bans"],
                              share_unbans=r["share_unbans"], handler=r["handler"],
                              approver_roles=list(r["approver_roles"] or []),
                              staff_guild=r["staff_guild"], staff_channel=r["staff_channel"],
                              staff_roles=list(r["staff_roles"] or []), staff_ban_log=r["staff_ban_log"])
        cfg.normalize()
        return cfg

    async def save_config(self, c: GuildConfig) -> None:
        c.normalize()
        await self.pool.execute(
            """INSERT INTO bansync_guild_configs
                (guild_id, mode, scope, approval_channel, share_bans, share_unbans, handler, approver_roles,
                 staff_guild, staff_channel, staff_roles, staff_ban_log, updated_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, now())
               ON CONFLICT (guild_id) DO UPDATE SET mode = EXCLUDED.mode, scope = EXCLUDED.scope,
                approval_channel = EXCLUDED.approval_channel, share_bans = EXCLUDED.share_bans,
                share_unbans = EXCLUDED.share_unbans, handler = EXCLUDED.handler,
                approver_roles = EXCLUDED.approver_roles, staff_guild = EXCLUDED.staff_guild,
                staff_channel = EXCLUDED.staff_channel, staff_roles = EXCLUDED.staff_roles,
                staff_ban_log = EXCLUDED.staff_ban_log, updated_at = now()""",
            c.guild_id, c.mode, c.scope, c.approval_channel, c.share_bans, c.share_unbans, c.handler,
            c.approver_roles, c.staff_guild, c.staff_channel, c.staff_roles, c.staff_ban_log)

    async def staff_links(self, staff_guild: int) -> list[GuildConfig]:
        """The servers that send their cards and alerts to this staff server."""
        rows = await self.pool.fetch(
            "SELECT guild_id FROM bansync_guild_configs WHERE staff_guild = $1 ORDER BY guild_id", staff_guild)
        return [await self.get_config(r["guild_id"]) for r in rows]

    # ---------- lists ----------
    async def all_lists(self) -> list[BanList]:
        return [_list(r) for r in await self.pool.fetch(f"SELECT {_LIST_COLUMNS} FROM bansync_lists l ORDER BY l.id")]

    async def guild_lists(self, guild_id: int) -> list[BanList]:
        rows = await self.pool.fetch(
            f"SELECT {_LIST_COLUMNS} FROM bansync_lists l "
            "JOIN bansync_members gm ON gm.list_id = l.id AND gm.guild_id = $1 ORDER BY l.id", guild_id)
        return [_list(r) for r in rows]

    async def get_list(self, list_id: int) -> Optional[BanList]:
        r = await self.pool.fetchrow(f"SELECT {_LIST_COLUMNS} FROM bansync_lists l WHERE l.id = $1", list_id)
        return _list(r) if r else None

    async def list_by_code(self, code: str) -> Optional[BanList]:
        r = await self.pool.fetchrow(f"SELECT {_LIST_COLUMNS} FROM bansync_lists l WHERE l.invite_code = $1",
                                     normalize_code(code))
        return _list(r) if r else None

    async def join_list(self, list_id: int, guild_id: int) -> bool:
        res = await self.pool.execute(
            "INSERT INTO bansync_members (list_id, guild_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            list_id, guild_id)
        return res.endswith(" 1")

    async def leave_list(self, list_id: int, guild_id: int) -> bool:
        res = await self.pool.execute("DELETE FROM bansync_members WHERE list_id = $1 AND guild_id = $2",
                                      list_id, guild_id)
        return res.endswith(" 1")

    async def list_guilds(self, list_id: int) -> list[int]:
        rows = await self.pool.fetch(
            "SELECT guild_id FROM bansync_members WHERE list_id = $1 ORDER BY joined_at", list_id)
        return [r["guild_id"] for r in rows]

    async def guild_handlers(self, guild_ids: list[int]) -> dict[int, str]:
        rows = await self.pool.fetch(
            "SELECT guild_id, handler FROM bansync_guild_configs WHERE guild_id = ANY($1)", guild_ids)
        return {r["guild_id"]: r["handler"] for r in rows}

    # ---------- entries ----------
    async def add_entry(self, e: Entry) -> bool:
        res = await self.pool.execute(
            """INSERT INTO bansync_entries (list_id, user_id, reason, source_guild_id, moderator)
               VALUES ($1, $2, $3, $4, $5) ON CONFLICT DO NOTHING""",
            e.list_id, e.user_id, e.reason, e.source_guild_id, e.moderator)
        return res.endswith(" 1")

    async def remove_entry(self, list_id: int, user_id: int) -> bool:
        res = await self.pool.execute("DELETE FROM bansync_entries WHERE list_id = $1 AND user_id = $2",
                                      list_id, user_id)
        return res.endswith(" 1")

    async def get_entry(self, list_id: int, user_id: int) -> Optional[Entry]:
        r = await self.pool.fetchrow(
            "SELECT list_id, user_id, reason, source_guild_id, moderator FROM bansync_entries "
            "WHERE list_id = $1 AND user_id = $2", list_id, user_id)
        return _entry(r) if r else None

    async def entries_for_guild(self, guild_id: int, limit: int) -> list[Entry]:
        rows = await self.pool.fetch(
            """SELECT DISTINCT ON (e.user_id) e.list_id, e.user_id, e.reason, e.source_guild_id, e.moderator
               FROM bansync_entries e
               JOIN bansync_members m ON m.list_id = e.list_id AND m.guild_id = $1
               WHERE NOT EXISTS (SELECT 1 FROM bansync_ignores i WHERE i.guild_id = $1 AND i.user_id = e.user_id)
               ORDER BY e.user_id, e.created_at LIMIT $2""", guild_id, limit)
        return [_entry(r) for r in rows]

    async def entry_for_guild_user(self, guild_id: int, user_id: int) -> Optional[Entry]:
        r = await self.pool.fetchrow(
            """SELECT e.list_id, e.user_id, e.reason, e.source_guild_id, e.moderator
               FROM bansync_entries e
               JOIN bansync_members m ON m.list_id = e.list_id AND m.guild_id = $1
               WHERE e.user_id = $2 ORDER BY e.created_at LIMIT 1""", guild_id, user_id)
        return _entry(r) if r else None

    async def guild_entries_for_user(self, guild_id: int, user_id: int) -> list[Entry]:
        rows = await self.pool.fetch(
            """SELECT e.list_id, e.user_id, e.reason, e.source_guild_id, e.moderator
               FROM bansync_entries e
               JOIN bansync_members m ON m.list_id = e.list_id AND m.guild_id = $1
               WHERE e.user_id = $2""", guild_id, user_id)
        return [_entry(r) for r in rows]

    async def entries_for_user(self, user_id: int) -> list[tuple[Entry, str]]:
        """Every list entry for a user, with the list's name (for the owner lookup)."""
        rows = await self.pool.fetch(
            """SELECT e.list_id, e.user_id, e.reason, e.source_guild_id, e.moderator, l.name
               FROM bansync_entries e JOIN bansync_lists l ON l.id = e.list_id
               WHERE e.user_id = $1 ORDER BY e.created_at""", user_id)
        return [(_entry(r), r["name"]) for r in rows]

    async def known_guild_names(self) -> dict[int, str]:
        """Names of the servers Halo is in (from Halo's joined_guilds table)."""
        if not await self.pool.fetchval("SELECT to_regclass('joined_guilds') IS NOT NULL"):
            return {}
        rows = await self.pool.fetch("SELECT id, name FROM joined_guilds WHERE left_at IS NULL")
        return {r["id"]: r["name"] for r in rows}

    # ---------- ignores ----------
    async def ignore(self, guild_id: int, user_id: int) -> None:
        await self.pool.execute(
            "INSERT INTO bansync_ignores (guild_id, user_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            guild_id, user_id)

    async def unignore(self, guild_id: int, user_id: int) -> None:
        await self.pool.execute("DELETE FROM bansync_ignores WHERE guild_id = $1 AND user_id = $2",
                                guild_id, user_id)

    async def is_ignored(self, guild_id: int, user_id: int) -> bool:
        return await self.pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM bansync_ignores WHERE guild_id = $1 AND user_id = $2)",
            guild_id, user_id)

    # ---------- pending approvals ----------
    async def add_pending(self, guild_id: int, user_id: int, kind: str, list_id: int) -> bool:
        res = await self.pool.execute(
            """INSERT INTO bansync_pending (guild_id, user_id, kind, list_id) VALUES ($1, $2, $3, $4)
               ON CONFLICT DO NOTHING""", guild_id, user_id, kind, list_id)
        return res.endswith(" 1")

    async def set_pending_message(self, guild_id: int, user_id: int, kind: str, channel_id: int,
                                  message_id: int) -> None:
        await self.pool.execute(
            """UPDATE bansync_pending SET channel_id = $4, message_id = $5
               WHERE guild_id = $1 AND user_id = $2 AND kind = $3""",
            guild_id, user_id, kind, channel_id, message_id)

    async def take_pending(self, guild_id: int, user_id: int, kind: str) -> Optional[tuple[int, int]]:
        """Remove a waiting request. Returns its (channel_id, message_id), or None if there wasn't one,
        so two moderators clicking at once can't both act on it."""
        r = await self.pool.fetchrow(
            "DELETE FROM bansync_pending WHERE guild_id = $1 AND user_id = $2 AND kind = $3 "
            "RETURNING channel_id, message_id", guild_id, user_id, kind)
        return (r["channel_id"], r["message_id"]) if r else None

    # ---------- talking to Halo ----------
    async def notify(self, op: str, list_id: int, user_id: int = 0, source_guild: int = 0,
                     why: str = "", count: int = 0) -> None:
        ev = {"op": op, "origin": HANDLER_LITE, "list_id": list_id}
        if user_id:
            ev["user_id"] = user_id
        if source_guild:
            ev["source_guild"] = source_guild
        if why:
            ev["why"] = why
        if count:
            ev["count"] = count
        await self.pool.execute("SELECT pg_notify($1, $2)", PEER_CHANNEL, json.dumps(ev))

    async def listen(self, callback: Callable[[dict], Awaitable[None]]) -> None:
        """Call `callback` with every event Halo sends. Events from this bot itself are skipped."""
        import asyncio

        def on_notify(_conn, _pid, _channel, payload: str) -> None:
            try:
                ev = json.loads(payload)
            except ValueError:
                return
            if ev.get("origin") == HANDLER_LITE:
                return
            asyncio.get_running_loop().create_task(callback(ev))

        self._listen_conn = await asyncpg.connect(self.dsn)
        await self._listen_conn.add_listener(PEER_CHANNEL, on_notify)
