"""
Tests for the shared ban sync rules, run against a real Postgres with Halo's tables
and a fake Discord.

    TEST_DATABASE_URL=postgresql://postgres@/bansync_test?host=/tmp&port=5433 python -m pytest tests
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys

import asyncpg
import pytest
import pytest_asyncio

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from core import SyncEngine, is_sync_reason  # noqa: E402
from db import (Database, Entry, GuildConfig, HANDLER_HALO, HANDLER_LITE, MODE_AUTO, MODE_APPROVAL,  # noqa: E402
                SCOPE_ALL, SCOPE_MEMBERS)

DSN = os.environ.get("TEST_DATABASE_URL", "postgresql://postgres@/bansync_test?host=/tmp&port=5433")
SCHEMA = (pathlib.Path(__file__).parent / "halo_schema.sql").read_text()

A, B, C, D = 100, 200, 300, 400  # servers


class FakeDiscord:
    """Records what the bot would do on Discord."""

    def __init__(self, guilds, members=None, bans=None):
        self.guilds = set(guilds)
        self.members = members or {}          # guild -> set(user)
        self.bans: dict[tuple[int, int], str] = dict(bans or {})  # (guild, user) -> reason
        self.cards: list[dict] = []
        self.closed: list[tuple[int, str]] = []
        self.texts: list[tuple[int, str]] = []
        self.fail_ban = False

    def in_guild(self, g): return g in self.guilds
    def guild_name(self, g): return {A: "RingNet", B: "DialStyle", C: "Possum Net", D: "Vortex"}.get(g, str(g))
    async def is_member(self, g, u): return u in self.members.get(g, set())

    async def get_ban_reason(self, g, u):
        return ((g, u) in self.bans), self.bans.get((g, u))

    async def ban(self, g, u, reason):
        if self.fail_ban:
            return "Missing permission."
        self.bans[(g, u)] = reason
        return None

    async def unban(self, g, u, reason):
        if (g, u) not in self.bans:
            return "Not banned."
        del self.bans[(g, u)]
        return None

    async def post_request(self, g, channel, kind, lst, u, reason, source, moderator, auto_status=None):
        self.cards.append(dict(guild=g, channel=channel, kind=kind, list=lst.name, user=u, reason=reason,
                               source=source, moderator=moderator, auto=auto_status))
        return 9000 + len(self.cards)

    async def close_request(self, channel, message, status): self.closed.append((message, status))
    async def send_text(self, channel, text): self.texts.append((channel, text))
    async def fetch_all_bans(self, g): return [(u, r) for (gg, u), r in self.bans.items() if gg == g]


@pytest_asyncio.fixture
async def db():
    conn = await asyncpg.connect(DSN)
    await conn.execute("DROP TABLE IF EXISTS bansync_pending, bansync_ignores, bansync_guild_configs, "
                       "bansync_entries, bansync_members, bansync_lists, joined_guilds CASCADE")
    await conn.execute(SCHEMA)
    await conn.close()
    d = Database(DSN)
    await d.connect()
    yield d
    await d.close()


async def make_list(db, name="RingNet Network", code="AAAA-BBBB-CCCC"):
    lid = await db.pool.fetchval("INSERT INTO bansync_lists (name, invite_code) VALUES ($1, $2) RETURNING id",
                                 name, code)
    return await db.get_list(lid)


async def setup_guild(db, gid, lst, handler=HANDLER_LITE, mode=MODE_APPROVAL, scope=SCOPE_ALL, channel=None,
                      share_unbans=True):
    await db.join_list(lst.id, gid)
    await db.save_config(GuildConfig(guild_id=gid, mode=mode, scope=scope, approval_channel=channel or gid + 1,
                                     share_unbans=share_unbans, handler=handler))


class Notifications:
    """Collects what this bot tells Halo."""

    def __init__(self): self.events = []

    async def __aenter__(self):
        self.conn = await asyncpg.connect(DSN)
        await self.conn.add_listener("bansync", lambda *a: self.events.append(json.loads(a[3])))
        return self

    async def __aexit__(self, *a):
        await asyncio.sleep(0.2)
        await self.conn.close()


# ---------------------------------------------------------------------------

async def test_missing_tables_message():
    conn = await asyncpg.connect(DSN)
    await conn.execute("DROP TABLE IF EXISTS bansync_pending CASCADE")
    await conn.close()
    d = Database(DSN)
    with pytest.raises(SystemExit, match="Update Halo"):
        await d.connect()
    await d.close()


async def test_ban_spreads_to_this_bots_servers_and_tells_halo(db):
    lst = await make_list(db)
    await setup_guild(db, A, lst, mode=MODE_AUTO)          # source, this bot
    await setup_guild(db, B, lst, mode=MODE_APPROVAL)      # this bot, approval
    await setup_guild(db, C, lst, mode=MODE_AUTO)          # this bot, auto
    await setup_guild(db, D, lst, handler=HANDLER_HALO, mode=MODE_AUTO)  # Halo's server
    api = FakeDiscord([A, B, C, D])
    eng = SyncEngine(db, api)

    async with Notifications() as n:
        await eng.on_local_ban(A, 5555, "raiding", "Tom#0001")

    e = await db.get_entry(lst.id, 5555)
    assert e.reason == "raiding" and e.source_guild_id == A and e.moderator == "Tom#0001"

    # B: approval card with who banned them; C: banned automatically; D: left for Halo.
    cards = {c["guild"]: c for c in api.cards}
    assert cards[B]["kind"] == "ban" and cards[B]["source"] == "RingNet" and cards[B]["moderator"] == "Tom#0001"
    assert not cards[B]["auto"]
    assert is_sync_reason(api.bans[(C, 5555)]) and "raiding (from RingNet)" in api.bans[(C, 5555)]
    assert cards[C]["auto"]
    assert (D, 5555) not in api.bans and D not in cards

    assert n.events == [{"op": "ban", "origin": "lite", "list_id": lst.id, "user_id": 5555, "source_guild": A}]

    # The auto ban in C fires a ban event there; it must not be shared again.
    await eng.on_local_ban(C, 5555, api.bans[(C, 5555)], "")
    assert len((await db.guild_entries_for_user(C, 5555))) == 1


async def test_halo_servers_events_are_ignored(db):
    lst = await make_list(db)
    await setup_guild(db, A, lst, handler=HANDLER_HALO)
    await setup_guild(db, B, lst)
    eng = SyncEngine(db, FakeDiscord([A, B]))
    await eng.on_local_ban(A, 1, "spam", "")
    assert await db.get_entry(lst.id, 1) is None


async def test_sync_and_softban_reasons_not_shared(db):
    lst = await make_list(db)
    await setup_guild(db, A, lst)
    eng = SyncEngine(db, FakeDiscord([A]))
    for i, r in enumerate(["[Ban Sync: X] spam", "[BanSync] ban from X", "Tom#0: Softban: spam"]):
        await eng.on_local_ban(A, 10 + i, r, "")
    assert await db.entries_for_guild(A, 10) == []


async def test_event_from_halo_reaches_this_bots_servers(db):
    lst = await make_list(db)
    await setup_guild(db, A, lst, handler=HANDLER_HALO)    # Halo's server where the ban happened
    await setup_guild(db, B, lst, mode=MODE_AUTO)
    await db.add_entry(Entry(list_id=lst.id, user_id=77, reason="scam", source_guild_id=A, moderator="Mod#1"))
    api = FakeDiscord([B])
    eng = SyncEngine(db, api)

    # The exact JSON Halo sends (bansync/peers.go PeerEvent).
    await eng.on_peer_event(json.loads('{"op":"ban","origin":"halo","list_id":%d,"user_id":77,"source_guild":%d}'
                                       % (lst.id, A)))
    assert "scam (from" in api.bans[(B, 77)]


async def test_listener_hears_halo_and_skips_itself(db):
    got = []

    async def cb(ev): got.append(ev)
    await db.listen(cb)
    await db.pool.execute("SELECT pg_notify('bansync', $1)", '{"op":"unban","origin":"halo","list_id":3,"user_id":4}')
    await db.notify("ban", 3, user_id=4)  # from this bot: not delivered back
    await asyncio.sleep(0.3)
    assert got == [{"op": "unban", "origin": "halo", "list_id": 3, "user_id": 4}]


async def test_members_only_waits_for_join(db):
    lst = await make_list(db)
    await setup_guild(db, A, lst)
    await setup_guild(db, B, lst, mode=MODE_AUTO, scope=SCOPE_MEMBERS)
    api = FakeDiscord([A, B])
    eng = SyncEngine(db, api)
    await eng.on_local_ban(A, 42, "spam", "")
    assert (B, 42) not in api.bans
    await eng.on_member_join(B, 42)
    assert (B, 42) in api.bans


async def test_approval_buttons(db):
    lst = await make_list(db)
    await setup_guild(db, A, lst)
    await setup_guild(db, B, lst)
    api = FakeDiscord([A, B])
    eng = SyncEngine(db, api)
    await eng.on_local_ban(A, 1, "spam", "")
    await eng.on_local_ban(A, 2, "spam", "")

    status, reply = await eng.decide(B, lst.id, 1, "ban", "Mod#2")
    assert status.startswith("✅ Banned") and (B, 1) in api.bans and "approved by Mod#2" in api.bans[(B, 1)]
    status, reply = await eng.decide(B, lst.id, 1, "ban", "Mod#3")
    assert reply == "This request was already handled." and status == "Already handled"

    await eng.decide(B, lst.id, 2, "ignore", "Mod#2")
    assert await db.is_ignored(B, 2) and (B, 2) not in api.bans
    assert "Full" not in await eng.full_sync(B)  # the ignored user isn't asked about again
    assert len([c for c in api.cards if c["guild"] == B and c["user"] == 2]) == 1

    # A failed ban keeps the request open.
    await db.add_entry(Entry(list_id=lst.id, user_id=3, reason="x", source_guild_id=A))
    await eng.apply_ban(B, lst, await db.get_entry(lst.id, 3))
    api.fail_ban = True
    status, reply = await eng.decide(B, lst.id, 3, "ban", "Mod#2")
    assert status == "" and "Couldn't ban" in reply
    api.fail_ban = False
    status, _ = await eng.decide(B, lst.id, 3, "ban", "Mod#2")
    assert status.startswith("✅")


async def test_unbans_only_undo_list_bans(db):
    lst = await make_list(db)
    await setup_guild(db, A, lst, mode=MODE_AUTO)
    await setup_guild(db, B, lst, mode=MODE_AUTO)
    await setup_guild(db, C, lst, mode=MODE_APPROVAL)
    api = FakeDiscord([A, B, C], bans={(A, 9): "Tom: spam"})
    eng = SyncEngine(db, api)
    await eng.on_local_ban(A, 9, "Tom: spam", "")
    api.bans[(C, 9)] = "Own ban, not from the list"   # C banned them on its own

    async with Notifications() as n:
        del api.bans[(A, 9)]
        await eng.on_local_unban(A, 9)

    assert await db.get_entry(lst.id, 9) is None
    assert (B, 9) not in api.bans                        # list ban undone automatically
    assert api.bans[(C, 9)] == "Own ban, not from the list"  # own ban kept, no unban card
    assert not [c for c in api.cards if c["guild"] == C and c["kind"] == "unban"]
    assert n.events[0]["op"] == "unban" and n.events[0]["why"] == "Unbanned in RingNet"


async def test_unban_approval_card_and_keep_local(db):
    lst = await make_list(db)
    await setup_guild(db, A, lst, mode=MODE_AUTO)
    await setup_guild(db, B, lst, mode=MODE_AUTO)
    await setup_guild(db, C, lst, mode=MODE_AUTO, share_unbans=False)
    api = FakeDiscord([A, B, C])
    eng = SyncEngine(db, api)
    await eng.on_local_ban(A, 5, "spam", "")
    assert (B, 5) in api.bans and (C, 5) in api.bans

    # C keeps unbans local: C is ignored for this user from now on, the list and B are unchanged.
    del api.bans[(C, 5)]
    await eng.on_local_unban(C, 5)
    assert await db.is_ignored(C, 5) and await db.get_entry(lst.id, 5) and (B, 5) in api.bans

    # Switch B to approval, then A unbans: B gets an unban card.
    cfg = await db.get_config(B)
    cfg.mode = MODE_APPROVAL
    await db.save_config(cfg)
    await eng.on_local_unban(A, 5)
    card = [c for c in api.cards if c["guild"] == B and c["kind"] == "unban"][-1]
    assert card["reason"] == "Unbanned in RingNet"
    status, _ = await eng.decide(B, lst.id, 5, "unban", "Mod#2")
    assert status.startswith("🕊️") and (B, 5) not in api.bans


async def test_unban_cancels_waiting_request(db):
    lst = await make_list(db)
    await setup_guild(db, A, lst, mode=MODE_AUTO)
    await setup_guild(db, B, lst)
    api = FakeDiscord([A, B])
    eng = SyncEngine(db, api)
    await eng.on_local_ban(A, 6, "spam", "")
    await eng.on_local_unban(A, 6)
    assert api.closed and api.closed[0][1].startswith("🚫 Cancelled")
    status, reply = await eng.decide(B, lst.id, 6, "ban", "Mod")
    assert reply == "This request was already handled."


async def test_import(db):
    lst = await make_list(db)
    await setup_guild(db, A, lst)
    await setup_guild(db, B, lst, mode=MODE_APPROVAL)
    await setup_guild(db, C, lst, mode=MODE_AUTO)
    bans = {(A, u): f"r{u}" for u in range(1, 31)}
    bans[(A, 31)] = "[Ban Sync: X] came from a list"
    bans[(A, 32)] = None
    api = FakeDiscord([A, B, C], bans=bans)
    eng = SyncEngine(db, api)

    async with Notifications() as n:
        msg = await eng.import_bans(A)
    assert msg == "Found 32 bans here: added 31 to your lists, skipped 1 that came from ban sync or softbans."
    assert (await db.get_entry(lst.id, 32)).reason == "No reason given"
    # Approval server: one summary, not 31 cards. Auto server: banned.
    assert len(api.texts) == 1 and "added 31 bans" in api.texts[0][1]
    assert not [c for c in api.cards if c["guild"] == B]
    assert len([k for k in api.bans if k[0] == C]) == 31
    assert n.events == [{"op": "import", "origin": "lite", "list_id": lst.id, "source_guild": A, "count": 31}]

    again = await eng.import_bans(A)
    assert "added 0" in again


async def test_full_sync_caps_approvals(db):
    lst = await make_list(db)
    await setup_guild(db, B, lst)
    for u in range(1, 41):
        await db.add_entry(Entry(list_id=lst.id, user_id=u, reason="x"))
    api = FakeDiscord([B])
    msg = await SyncEngine(db, api).full_sync(B)
    assert "25 sent for approval" in msg and "run it again" in msg
    assert len(api.cards) == 25


async def test_config_round_trip_matches_halo_defaults(db):
    c = await db.get_config(123)
    assert (c.mode, c.scope, c.handler, c.share_bans, c.share_unbans) == (MODE_APPROVAL, SCOPE_MEMBERS,
                                                                           HANDLER_HALO, True, True)
    c.handler, c.approver_roles = HANDLER_LITE, [5, 6]
    await db.save_config(c)
    got = await db.get_config(123)
    assert got.lite_handles and got.approver_roles == [5, 6]


# ---------------------------------------------------------------------------
# Alert-only mode: no moderator permissions, never bans, only warns.

class NoModPerms(FakeDiscord):
    """A server where the bot has no moderator permissions: any ban call is a bug."""

    def __init__(self, *a, no_perm_guilds=(), **kw):
        super().__init__(*a, **kw)
        self.no_perm = set(no_perm_guilds)

    async def get_ban_reason(self, g, u):
        assert g not in self.no_perm, "must not read bans without permission"
        return await super().get_ban_reason(g, u)

    async def ban(self, g, u, reason):
        assert g not in self.no_perm, "must not ban without permission"
        return await super().ban(g, u, reason)

    async def unban(self, g, u, reason):
        assert g not in self.no_perm, "must not unban without permission"
        return await super().unban(g, u, reason)


async def test_alert_mode_warns_about_members_and_never_bans(db):
    from db import MODE_ALERT
    lst = await make_list(db)
    await setup_guild(db, A, lst, mode=MODE_AUTO)
    await setup_guild(db, B, lst, mode=MODE_ALERT, scope=SCOPE_ALL)  # "all" is ignored in alert mode
    api = NoModPerms([A, B], members={B: {7}}, no_perm_guilds={B})
    eng = SyncEngine(db, api)

    await eng.on_local_ban(A, 7, "scam links", "Mod#1")   # member of B: alert
    await eng.on_local_ban(A, 8, "spam", "Mod#1")         # not in B: nothing yet
    alerts = [c for c in api.cards if c["guild"] == B]
    assert [(c["kind"], c["user"], c["source"], c["moderator"]) for c in alerts] == [("alert", 7, "RingNet", "Mod#1")]
    assert not any(k[0] == B for k in api.bans)

    # 8 joins later: alerted then.
    await eng.on_member_join(B, 8)
    assert [c["user"] for c in api.cards if c["guild"] == B] == [7, 8]

    # A re-sync doesn't repeat alerts that are still open.
    assert "0 current members flagged" not in await eng.full_sync(B)
    assert len([c for c in api.cards if c["guild"] == B]) == 2

    # "Mark handled" stops repeat alerts for that person.
    status, reply = await eng.decide(B, lst.id, 7, "handled", "Mod#2")
    assert status.startswith("✅ Handled") and await db.is_ignored(B, 7)
    await eng.full_sync(B)
    assert len([c for c in api.cards if c["guild"] == B and c["user"] == 7]) == 1


async def test_alert_mode_server_does_not_share_and_closes_cards(db):
    from db import MODE_ALERT
    lst = await make_list(db)
    await setup_guild(db, A, lst, mode=MODE_AUTO)
    await setup_guild(db, B, lst, mode=MODE_ALERT)
    api = NoModPerms([A, B], members={B: {9}}, no_perm_guilds={B})
    eng = SyncEngine(db, api)

    # A ban seen in the alert-only server isn't shared.
    await eng.on_local_ban(B, 5, "own ban", "")
    assert await db.get_entry(lst.id, 5) is None

    # Taken off the list: the open alert card is closed.
    await eng.on_local_ban(A, 9, "spam", "")
    await eng.on_local_unban(A, 9)
    assert api.closed and api.closed[-1][1].startswith("🚫 Cancelled. Taken off the list")


async def test_alert_mode_full_sync_report(db):
    from db import MODE_ALERT
    lst = await make_list(db)
    await setup_guild(db, B, lst, mode=MODE_ALERT)
    for u in (1, 2, 3):
        await db.add_entry(Entry(list_id=lst.id, user_id=u, reason="x"))
    api = NoModPerms([B], members={B: {1, 3}}, no_perm_guilds={B})
    msg = await SyncEngine(db, api).full_sync(B)
    assert msg == "Checked 3 list bans: 0 banned, 2 current members flagged."


async def test_send_only_shares_but_never_receives(db):
    from db import MODE_SEND_ONLY
    lst = await make_list(db)
    await setup_guild(db, A, lst, mode=MODE_SEND_ONLY)
    await setup_guild(db, B, lst, mode=MODE_AUTO)
    api = NoModPerms([A, B], members={A: {50}}, no_perm_guilds={A})  # any ban action in A would fail the test
    eng = SyncEngine(db, api)

    # A's own ban is shared, and reaches B.
    await eng.on_local_ban(A, 40, "spam", "Mod#1")
    assert await db.get_entry(lst.id, 40) and (B, 40) in api.bans

    # B's ban never reaches A: no ban, no card, no alert, even for a member.
    await eng.on_local_ban(B, 50, "raid", "Mod#2")
    assert not [c for c in api.cards if c["guild"] == A]
    await eng.on_member_join(A, 50)
    assert "Checked 2 list bans: 0 banned." == await eng.full_sync(A)
    assert not [c for c in api.cards if c["guild"] == A]


async def test_staff_server_gets_cards_alerts_and_ban_log(db):
    lst = await make_list(db)
    STAFF = 900
    api = FakeDiscord([A, B, STAFF], members={B: {7, 8}})
    api.ban_logs = []

    async def post_ban_log(channel, g, u, reason, moderator):
        api.ban_logs.append(dict(channel=channel, guild=g, user=u, reason=reason, moderator=moderator))
    api.post_ban_log = post_ban_log
    eng = SyncEngine(db, api)
    await setup_guild(db, A, lst)
    await setup_guild(db, B, lst)

    cfg = await db.get_config(B)
    cfg.staff_guild, cfg.staff_channel, cfg.staff_roles, cfg.staff_ban_log = STAFF, 901, [902], True
    await db.save_config(cfg)
    got = await db.get_config(B)
    assert got.has_staff_link and got.staff_roles == [902] and got.staff_ban_log
    assert [c.guild_id for c in await db.staff_links(STAFF)] == [B]

    # A ban in A: B's approval card goes to the staff channel, and acts on B.
    await eng.on_local_ban(A, 7, "raider", "mod#1")
    card = api.cards[-1]
    assert card["guild"] == B and card["channel"] == 901 and card["kind"] == "ban"
    pending = await db.pool.fetchrow("SELECT channel_id FROM bansync_pending WHERE guild_id = $1 AND user_id = 7", B)
    assert pending["channel_id"] == 901
    status, _ = await eng.decide(B, lst.id, 7, "ban", "staffer")
    assert status.startswith("✅") and (B, 7) in api.bans

    # B's own ban is logged in the staff server; A has no staff link, so nothing for A.
    await eng.log_staff_ban(B, 8, "spam", "mod#2")
    await eng.log_staff_ban(A, 8, "spam", "mod#2")
    assert api.ban_logs == [dict(channel=901, guild=B, user=8, reason="spam", moderator="mod#2")]

    # Ban log off: cards still go to staff, no log.
    cfg = await db.get_config(B)
    cfg.staff_ban_log = False
    await db.save_config(cfg)
    await eng.log_staff_ban(B, 8, "spam", "")
    assert len(api.ban_logs) == 1

    # Bot not in the staff server: back to B's own channel.
    api.guilds.discard(STAFF)
    await eng.on_local_ban(A, 8, "raider", "")
    assert api.cards[-1]["channel"] == B + 1

    # Unlinked.
    cfg = await db.get_config(B)
    cfg.clear_staff_link()
    await db.save_config(cfg)
    assert not (await db.get_config(B)).has_staff_link and await db.staff_links(STAFF) == []

    # Halo-handled servers aren't logged by this bot.
    cfg = await db.get_config(A)
    cfg.handler, cfg.staff_guild, cfg.staff_channel, cfg.staff_ban_log = HANDLER_HALO, STAFF, 1, True
    await db.save_config(cfg)
    api.guilds.add(STAFF)
    await eng.log_staff_ban(A, 9, "x", "")
    assert len(api.ban_logs) == 1


async def test_custom_ids_carry_the_server():
    pytest.importorskip("discord")
    import bot as botmod
    v = botmod.card_view("ban", 3, 1234567890123456789, 1234567890123456789)
    ids = [c.custom_id for c in v.children]
    assert all(len(i) <= 100 for i in ids)
    assert botmod.parse_custom_id(ids[0]) == ("ban", 3, 1234567890123456789, 1234567890123456789)
    assert botmod.parse_custom_id("bansync:ban:3:4") == ("ban", 3, 4, 0)  # old cards
    for bad in ("bansync:ban:3:4:0", "bansync:ban:3:4:x", "bansync:nope:3:4:5", "bansync:ban:3:4:5:6"):
        assert botmod.parse_custom_id(bad) is None
    e = botmod.build_card("ban", "L", None, 4, "r", "A", "m", "⏳", server="Main")
    assert "in **Main**" in e.description and e.fields[0].value == "Main"
