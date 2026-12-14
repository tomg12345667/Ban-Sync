"""
Ban sync rules, shared with Halo.

This mirrors Halo's bansync/sync.go so both bots behave the same way. Discord
is reached only through the `DiscordAPI` interface, which bot.py implements
with discord.py and the tests implement with a fake.
"""
from __future__ import annotations

import logging
import time
from typing import Optional, Protocol

from db import (Database, Entry, BanList, GuildConfig, MODE_AUTO, MODE_ALERT, SCOPE_MEMBERS,
                PENDING_BAN, PENDING_UNBAN, PENDING_ALERT)

log = logging.getLogger("bansync.core")

SYNC_REASON_PREFIX = "[Ban Sync"
OLD_TAG = "[BanSync]"  # what earlier versions of this bot tagged its bans with
MAX_AUDIT_REASON = 500
MAX_FULL_SYNC_ENTRIES = 2000
MAX_APPROVALS_PER_SYNC = 25


def is_sync_reason(reason: Optional[str]) -> bool:
    return bool(reason) and (reason.startswith(SYNC_REASON_PREFIX) or reason.startswith(OLD_TAG))


def is_softban_reason(reason: Optional[str]) -> bool:
    return bool(reason) and (reason.startswith("Softban: ") or ": Softban: " in reason)


def sync_reason(lst: BanList, detail: str) -> str:
    r = f"{SYNC_REASON_PREFIX}: {lst.name}] {detail}"
    return r if len(r) <= MAX_AUDIT_REASON else r[:MAX_AUDIT_REASON - 1] + "…"


class DiscordAPI(Protocol):
    """What the sync rules need from Discord."""

    def in_guild(self, guild_id: int) -> bool: ...
    def guild_name(self, guild_id: int) -> str: ...
    async def is_member(self, guild_id: int, user_id: int) -> bool: ...
    async def get_ban_reason(self, guild_id: int, user_id: int) -> tuple[bool, Optional[str]]:
        """(banned, reason)"""
    async def ban(self, guild_id: int, user_id: int, reason: str) -> Optional[str]:
        """Returns an error message, or None on success."""
    async def unban(self, guild_id: int, user_id: int, reason: str) -> Optional[str]: ...
    async def post_request(self, guild_id: int, channel_id: int, kind: str, lst: BanList, user_id: int,
                           reason: str, source: str, moderator: str, auto_status: Optional[str] = None) -> int:
        """Posts an approval card (or, with auto_status, an already-decided notice). Returns the message ID."""
    async def close_request(self, channel_id: int, message_id: int, status: str) -> None: ...
    async def send_text(self, channel_id: int, text: str) -> None: ...
    async def post_ban_log(self, channel_id: int, guild_id: int, user_id: int, reason: str, moderator: str) -> None: ...
    async def fetch_all_bans(self, guild_id: int) -> list[tuple[int, Optional[str]]]: ...


class SyncEngine:
    def __init__(self, db: Database, api: DiscordAPI) -> None:
        self.db = db
        self.api = api
        # (guild_id, user_id, kind) -> expiry: bans/unbans this bot is about to make itself
        self._own_actions: dict[tuple[int, int, str], float] = {}

    # ---------- loop prevention ----------
    def mark_own(self, guild_id: int, user_id: int, kind: str) -> None:
        self._own_actions[(guild_id, user_id, kind)] = time.time() + 60

    def is_own(self, guild_id: int, user_id: int, kind: str) -> bool:
        exp = self._own_actions.pop((guild_id, user_id, kind), None)
        return exp is not None and exp > time.time()

    def card_channel(self, cfg: GuildConfig) -> int:
        """Where a server's cards and alerts go: its staff server's channel when this bot is in that
        server, otherwise its own approval channel."""
        if cfg.has_staff_link and self.api.in_guild(cfg.staff_guild):
            return cfg.staff_channel
        return cfg.approval_channel

    async def log_staff_ban(self, guild_id: int, user_id: int, reason: Optional[str], moderator: str) -> None:
        """Posts a ban made in a server to its staff server, when the ban log is on."""
        cfg = await self.db.get_config(guild_id)
        if not cfg.lite_handles or not cfg.staff_ban_log or not cfg.has_staff_link:
            return
        if not self.api.in_guild(cfg.staff_guild):
            return
        await self.api.post_ban_log(cfg.staff_channel, guild_id, user_id, (reason or "").strip() or "No reason given",
                                    moderator)

    def entry_source(self, e: Entry) -> str:
        return "the list owner" if not e.source_guild_id else self.api.guild_name(e.source_guild_id)

    # ---------- incoming events ----------
    async def on_local_ban(self, guild_id: int, user_id: int, reason: Optional[str], moderator: str) -> None:
        """A ban happened in one of this bot's servers: share it onto that server's lists."""
        if self.is_own(guild_id, user_id, PENDING_BAN):
            return
        cfg = await self.db.get_config(guild_id)
        if not cfg.lite_handles:
            return
        lists = await self.db.guild_lists(guild_id)
        if not lists:
            return
        # They chose to ban this person themselves, so an earlier "ignore" no longer applies.
        await self.db.unignore(guild_id, user_id)
        if not cfg.share_bans or cfg.mode == MODE_ALERT or is_sync_reason(reason) or is_softban_reason(reason):
            return

        reason = (reason or "").strip() or "No reason given"
        for lst in lists:
            e = Entry(list_id=lst.id, user_id=user_id, reason=reason, source_guild_id=guild_id, moderator=moderator)
            if await self.db.add_entry(e):
                await self.propagate_ban(lst, e, guild_id)

    async def on_local_unban(self, guild_id: int, user_id: int) -> None:
        if self.is_own(guild_id, user_id, PENDING_UNBAN):
            return
        cfg = await self.db.get_config(guild_id)
        if not cfg.lite_handles or cfg.mode == MODE_ALERT:
            return

        await self._cancel_pending(guild_id, user_id, PENDING_BAN, "They were unbanned here.")
        entries = await self.db.guild_entries_for_user(guild_id, user_id)
        if not entries:
            return
        if not cfg.share_unbans:
            await self.db.ignore(guild_id, user_id)
            return

        why = f"Unbanned in {self.api.guild_name(guild_id)}"
        for e in entries:
            if await self.db.remove_entry(e.list_id, user_id):
                lst = await self.db.get_list(e.list_id)
                if lst:
                    await self.propagate_unban(lst, user_id, guild_id, why)

    async def on_member_join(self, guild_id: int, user_id: int) -> None:
        e = await self.db.entry_for_guild_user(guild_id, user_id)
        if not e:
            return
        lst = await self.db.get_list(e.list_id)
        if lst:
            await self.apply_ban(guild_id, lst, e, known_member=True)

    # ---------- spreading changes ----------
    async def propagate_ban(self, lst: BanList, e: Entry, except_guild: int) -> None:
        await self.propagate_ban_local(lst, e, except_guild)
        await self.db.notify("ban", lst.id, user_id=e.user_id, source_guild=except_guild)

    async def propagate_ban_local(self, lst: BanList, e: Entry, except_guild: int) -> None:
        for g in await self.db.list_guilds(lst.id):
            if g == except_guild:
                continue
            try:
                await self.apply_ban(g, lst, e)
            except Exception:
                log.exception("Failed applying list ban in %s", g)

    async def propagate_unban(self, lst: BanList, user_id: int, except_guild: int, why: str) -> None:
        await self.propagate_unban_local(lst, user_id, except_guild, why)
        await self.db.notify("unban", lst.id, user_id=user_id, source_guild=except_guild, why=why)

    async def propagate_unban_local(self, lst: BanList, user_id: int, except_guild: int, why: str) -> None:
        for g in await self.db.list_guilds(lst.id):
            if g == except_guild:
                continue
            try:
                await self.apply_unban(g, lst, user_id, why)
            except Exception:
                log.exception("Failed applying list unban in %s", g)

    async def _cancel_pending(self, guild_id: int, user_id: int, kind: str, note: str) -> None:
        taken = await self.db.take_pending(guild_id, user_id, kind)
        if taken and taken[1]:
            await self.api.close_request(taken[0], taken[1], f"🚫 Cancelled. {note}")

    async def apply_ban(self, guild_id: int, lst: BanList, e: Entry, known_member: bool = False) -> str:
        """Acts on one list entry in one server. Returns "banned", "requested" or "skipped"."""
        if await self.db.is_ignored(guild_id, e.user_id) or not self.api.in_guild(guild_id):
            return "skipped"
        cfg = await self.db.get_config(guild_id)
        if not cfg.lite_handles or not cfg.receives:
            return "skipped"  # Halo handles that server, or it's send-only
        if cfg.mode == MODE_ALERT:
            return await self._alert(cfg, lst, e, known_member)
        if cfg.scope == SCOPE_MEMBERS and not known_member and not await self.api.is_member(guild_id, e.user_id):
            return "skipped"  # caught when they join
        banned, _ = await self.api.get_ban_reason(guild_id, e.user_id)
        if banned:
            return "skipped"

        source = self.entry_source(e)
        channel = self.card_channel(cfg)
        if cfg.mode == MODE_AUTO:
            self.mark_own(guild_id, e.user_id, PENDING_BAN)
            err = await self.api.ban(guild_id, e.user_id, sync_reason(lst, f"{e.reason} (from {source})"))
            if err:
                self.is_own(guild_id, e.user_id, PENDING_BAN)  # clear the mark
                log.warning("Auto ban failed in %s: %s", guild_id, err)
                if not channel:
                    return "skipped"
                # Fall back to a request so a human can retry once the problem is fixed.
                return await self._request(cfg, PENDING_BAN, lst, e.user_id, e.reason, source, e.moderator,
                                           note=f"Auto ban failed: {err}")
            if channel:
                await self.api.post_request(guild_id, channel, PENDING_BAN, lst, e.user_id,
                                            e.reason, source, e.moderator, auto_status="⚡ Banned automatically")
            return "banned"

        return await self._request(cfg, PENDING_BAN, lst, e.user_id, e.reason, source, e.moderator)

    async def _alert(self, cfg: GuildConfig, lst: BanList, e: Entry, known_member: bool) -> str:
        """Alert-only servers: warn the moderators about a member who is on a list. Never touches bans,
        so it works without moderator permissions."""
        channel = self.card_channel(cfg)
        if not channel:
            return "skipped"
        if not known_member and not await self.api.is_member(cfg.guild_id, e.user_id):
            return "skipped"  # alerted if they join
        if not await self.db.add_pending(cfg.guild_id, e.user_id, PENDING_ALERT, lst.id):
            return "skipped"  # already alerted
        try:
            msg_id = await self.api.post_request(cfg.guild_id, channel, PENDING_ALERT, lst, e.user_id,
                                                 e.reason, self.entry_source(e), e.moderator)
        except Exception:
            await self.db.take_pending(cfg.guild_id, e.user_id, PENDING_ALERT)
            raise
        await self.db.set_pending_message(cfg.guild_id, e.user_id, PENDING_ALERT, channel, msg_id)
        return "alerted"

    async def _request(self, cfg: GuildConfig, kind: str, lst: BanList, user_id: int, reason: str, source: str,
                       moderator: str, note: str = "") -> str:
        channel = self.card_channel(cfg)
        if not channel:
            return "skipped"  # nowhere to ask; the next sync picks it up once a channel is set
        if not await self.db.add_pending(cfg.guild_id, user_id, kind, lst.id):
            return "skipped"  # already waiting
        try:
            msg_id = await self.api.post_request(cfg.guild_id, channel, kind, lst, user_id,
                                                 (reason + (f"\n⚠️ {note}" if note else "")), source, moderator)
        except Exception:
            await self.db.take_pending(cfg.guild_id, user_id, kind)
            raise
        await self.db.set_pending_message(cfg.guild_id, user_id, kind, channel, msg_id)
        return "requested"

    async def apply_unban(self, guild_id: int, lst: BanList, user_id: int, why: str) -> None:
        if not self.api.in_guild(guild_id):
            return
        cfg = await self.db.get_config(guild_id)
        if not cfg.lite_handles or not cfg.receives:
            return
        if cfg.mode == MODE_ALERT:
            await self._cancel_pending(guild_id, user_id, PENDING_ALERT, f"Taken off the list: {why}")
            return
        await self._cancel_pending(guild_id, user_id, PENDING_BAN, why)
        if await self.db.entry_for_guild_user(guild_id, user_id):
            return  # still on another of this server's lists
        banned, reason = await self.api.get_ban_reason(guild_id, user_id)
        if not banned or not is_sync_reason(reason):
            return  # only undo bans that came from a list

        if cfg.mode == MODE_AUTO:
            self.mark_own(guild_id, user_id, PENDING_UNBAN)
            err = await self.api.unban(guild_id, user_id, sync_reason(lst, why))
            if err:
                self.is_own(guild_id, user_id, PENDING_UNBAN)
                log.warning("Auto unban failed in %s: %s", guild_id, err)
            elif self.card_channel(cfg):
                await self.api.post_request(guild_id, self.card_channel(cfg), PENDING_UNBAN, lst, user_id, why,
                                            "", "", auto_status="⚡ Unbanned automatically")
            return

        await self._request(cfg, PENDING_UNBAN, lst, user_id, why, "", "")

    # ---------- approval buttons ----------
    async def decide(self, guild_id: int, list_id: int, user_id: int, action: str, decided_by: str) -> tuple[str, str]:
        """Handles a button press. Returns (status for the card, private reply), or ("", reply) when
        the card should stay as it is."""
        kind = {"unban": PENDING_UNBAN, "keep": PENDING_UNBAN, "handled": PENDING_ALERT}.get(action, PENDING_BAN)
        if not await self.db.take_pending(guild_id, user_id, kind):
            return "Already handled", "This request was already handled."

        lst = await self.db.get_list(list_id) or BanList(id=list_id, name="a ban list")
        if action == "ban":
            e = await self.db.get_entry(list_id, user_id)
            if not e:
                return "No longer on the list, nothing done", "They were taken off the list in the meantime."
            self.mark_own(guild_id, user_id, PENDING_BAN)
            reason = sync_reason(lst, f"{e.reason} (from {self.entry_source(e)}, approved by {decided_by})")
            err = await self.api.ban(guild_id, user_id, reason)
            if err:
                self.is_own(guild_id, user_id, PENDING_BAN)
                await self.db.add_pending(guild_id, user_id, PENDING_BAN, list_id)
                return "", f"⚠️ Couldn't ban: {err}"
            return f"✅ Banned by {decided_by}", "✅ Banned."

        if action == "ignore":
            await self.db.ignore(guild_id, user_id)
            return f"❌ Ignored by {decided_by}. This list ban won't be applied here.", "Ignored."

        if action == "unban":
            self.mark_own(guild_id, user_id, PENDING_UNBAN)
            err = await self.api.unban(guild_id, user_id, sync_reason(lst, f"Unban approved by {decided_by}"))
            if err and "not banned" not in err.lower():
                self.is_own(guild_id, user_id, PENDING_UNBAN)
                await self.db.add_pending(guild_id, user_id, PENDING_UNBAN, list_id)
                return "", f"⚠️ Couldn't unban: {err}"
            return f"🕊️ Unbanned by {decided_by}", "✅ Unbanned."

        if action == "handled":
            # Handled once means no repeat alerts for them here.
            await self.db.ignore(guild_id, user_id)
            return f"✅ Handled by {decided_by}", "Marked as handled. You won't be alerted about them here again."

        return f"🔒 Kept banned by {decided_by}", "Kept the ban."

    # ---------- full sync and import ----------
    async def full_sync(self, guild_id: int) -> str:
        entries = await self.db.entries_for_guild(guild_id, MAX_FULL_SYNC_ENTRIES + 1)
        truncated = len(entries) > MAX_FULL_SYNC_ENTRIES
        entries = entries[:MAX_FULL_SYNC_ENTRIES]
        lists: dict[int, Optional[BanList]] = {}
        checked = banned = requested = alerted = 0
        capped = False
        for e in entries:
            if e.list_id not in lists:
                lists[e.list_id] = await self.db.get_list(e.list_id)
            lst = lists[e.list_id]
            if not lst:
                continue
            checked += 1
            try:
                res = await self.apply_ban(guild_id, lst, e)
            except Exception:
                log.exception("Full sync entry failed in %s", guild_id)
                continue
            if res == "banned":
                banned += 1
            elif res in ("requested", "alerted"):
                if res == "alerted":
                    alerted += 1
                else:
                    requested += 1
                if requested + alerted >= MAX_APPROVALS_PER_SYNC:
                    capped = True
                    break

        msg = f"Checked {checked} list bans: {banned} banned"
        if requested:
            msg += f", {requested} sent for approval"
        if alerted:
            msg += f", {alerted} current members flagged"
        msg += "."
        if capped:
            msg += (f" Only {MAX_APPROVALS_PER_SYNC} approval requests or alerts are posted per sync; "
                    "run it again after handling them.")
        if truncated:
            msg += f" Only the first {MAX_FULL_SYNC_ENTRIES} bans were checked."
        return msg

    async def import_bans(self, guild_id: int) -> str:
        lists = await self.db.guild_lists(guild_id)
        bans = await self.api.fetch_all_bans(guild_id)
        added: dict[int, int] = {}
        skipped = 0
        for user_id, reason in bans:
            if is_sync_reason(reason) or is_softban_reason(reason):
                skipped += 1
                continue
            reason = (reason or "").strip() or "No reason given"
            for lst in lists:
                if await self.db.add_entry(Entry(list_id=lst.id, user_id=user_id, reason=reason,
                                                 source_guild_id=guild_id)):
                    added[lst.id] = added.get(lst.id, 0) + 1

        for lst in lists:
            if added.get(lst.id):
                await self.share_import_local(lst, guild_id, added[lst.id])
                await self.db.notify("import", lst.id, source_guild=guild_id, count=added[lst.id])

        msg = f"Found {len(bans)} bans here: added {sum(added.values())} to your lists"
        if skipped:
            msg += f", skipped {skipped} that came from ban sync or softbans"
        return msg + "."

    async def share_import_local(self, lst: BanList, source_guild: int, count: int) -> None:
        """New imported bans reach this bot's servers: auto servers sync, approval servers get one summary."""
        for g in await self.db.list_guilds(lst.id):
            if g == source_guild or not self.api.in_guild(g):
                continue
            cfg = await self.db.get_config(g)
            if not cfg.lite_handles or not cfg.receives:
                continue
            if cfg.mode == MODE_AUTO:
                await self.full_sync(g)
            elif cfg.approval_channel:
                await self.api.send_text(
                    cfg.approval_channel,
                    f"📥 **Ban Sync:** {self.api.guild_name(source_guild)} added {count} bans to **{lst.name}**. "
                    f"Run `/syncbans` to review them ({MAX_APPROVALS_PER_SYNC} at a time).")

    # ---------- events from Halo ----------
    async def on_peer_event(self, ev: dict) -> None:
        try:
            lst = await self.db.get_list(int(ev.get("list_id", 0)))
            if not lst:
                return
            op, user_id, source = ev.get("op"), int(ev.get("user_id", 0)), int(ev.get("source_guild", 0))
            if op == "ban":
                e = await self.db.get_entry(lst.id, user_id)
                if e:
                    await self.propagate_ban_local(lst, e, source)
            elif op == "unban":
                await self.propagate_unban_local(lst, user_id, source, ev.get("why") or "Unbanned on the list")
            elif op == "import":
                await self.share_import_local(lst, source, int(ev.get("count", 0)))
        except Exception:
            log.exception("Failed handling event from Halo: %s", ev)
