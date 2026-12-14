"""
Ban Sync Bot
============
The lightweight companion to Halo. It shares Halo's ban lists: a server can use
either bot, and bans reach every server on a list whichever bot each one uses.

- Server admins join a list with /syncbans <code>, set it up with /setupban, and
  upload their existing bans with /synccurrentbans.
- Lists are created and managed by the bot owner in Halo's owner panel.
- Approval cards can be decided by the server owner, administrators, members with
  Ban Members, or the server's approver roles.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from core import SyncEngine, MAX_APPROVALS_PER_SYNC
from db import (Database, GuildConfig, HANDLER_LITE, MODE_AUTO, MODE_APPROVAL, MODE_ALERT, MODE_SEND_ONLY, SCOPE_ALL,
                SCOPE_MEMBERS, PENDING_BAN, PENDING_ALERT)

load_dotenv()

TOKEN = os.environ.get("DISCORD_TOKEN", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
HOME_GUILD_ID = int(os.getenv("HOME_GUILD_ID") or 0) or None
EXTRA_OWNER_IDS = {int(x) for x in os.getenv("OWNER_IDS", "").replace(" ", "").split(",") if x}
# Joins are only seen with the Server Members intent (turn it on in the Developer Portal first).
MEMBERS_INTENT = os.getenv("MEMBERS_INTENT", "false").lower() in {"1", "true", "yes"}
# Bot owners can press the approval buttons in any server (set to false to leave it to each server).
OWNER_CAN_APPROVE = os.getenv("OWNER_CAN_APPROVE", "true").lower() in {"1", "true", "yes"}
DASHBOARD_URL = os.getenv("HALO_DASHBOARD_URL", "").rstrip("/")

CUSTOM_ID_PREFIX = "bansync"

log = logging.getLogger("bansync")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

REQUIRED_PERMS = discord.Permissions(
    view_channel=True, send_messages=True, embed_links=True, read_message_history=True,
    ban_members=True, view_audit_log=True,
)
# For servers that won't give the bot moderator permissions (alert-only mode).
ALERT_ONLY_PERMS = discord.Permissions(
    view_channel=True, send_messages=True, embed_links=True, read_message_history=True,
)


def mode_label(mode: str) -> str:
    return {MODE_AUTO: "auto ban", MODE_ALERT: "alert only", MODE_SEND_ONLY: "send only"}.get(mode, "request approval")


def scope_label(scope: str) -> str:
    return "everyone on the list" if scope == SCOPE_ALL else "only current members"


# ======================================================================
# Cards
# ======================================================================
def build_card(kind: str, list_name: str, user: Optional[discord.User], user_id: int, reason: str, source: str,
               moderator: str, status: str, server: str = "") -> discord.Embed:
    """server is the name of the server the card is about, when it's posted in a staff server."""
    here = f"in **{server}**" if server else "here"
    if kind == PENDING_ALERT:
        e = discord.Embed(title="⚠️ A member is on a ban list", color=0xF1C40F,
                          description=f"<@{user_id}> was **banned** in **{source or 'another server'}** and is a member "
                                      f"{here}.\nBan sync is in alert-only mode, so nothing was done. Your moderators decide.")
    elif kind == PENDING_BAN:
        e = discord.Embed(title="🔨 Ban Sync Request", color=0xF1C40F,
                          description=f"<@{user_id}> was **banned** in **{source or 'another server'}**.\n"
                                      f"Should they be banned {here} as well?")
    else:
        e = discord.Embed(title="🕊️ Unban Sync Request", color=0xF1C40F,
                          description=f"<@{user_id}> was taken off the ban list.\n"
                                      f"They were banned {here} through the list. Should they be unbanned there too?"
                                      if server else
                                      f"<@{user_id}> was taken off the ban list.\n"
                                      f"They were banned here through the list. Should they be unbanned here too?")
    if server:
        e.add_field(name="Server", value=server, inline=False)
    tag = str(user) if user else "unknown"
    e.add_field(name="User", value=f"<@{user_id}>\n`{tag}`\n`{user_id}`", inline=True)
    e.add_field(name="Ban list", value=list_name, inline=True)
    if kind in (PENDING_BAN, PENDING_ALERT):
        e.add_field(name="Actioned by", value=moderator or "Unknown", inline=True)
    e.add_field(name="Why" if kind == "unban" else "Reason", value=(reason or "*No reason provided*")[:1024],
                inline=False)
    created = int(discord.utils.snowflake_time(user_id).timestamp())
    e.add_field(name="Account created", value=f"<t:{created}:D> (<t:{created}:R>)", inline=True)
    e.add_field(name="Status", value=status, inline=False)
    if user and user.display_avatar:
        e.set_thumbnail(url=user.display_avatar.url)
    e.set_footer(text="Approvers: the staff role, or Ban Members in this server" if server else
                 "Approvers: server owner, administrators, Ban Members, approver roles")
    e.timestamp = discord.utils.utcnow()
    return e


def card_view(kind: str, list_id: int, user_id: int, guild_id: int) -> discord.ui.View:
    """Buttons carry the list, user and server in their custom_id, so they keep working after restarts
    (handled in on_interaction, not by a stored View). The server is needed because a staff server's
    cards are pressed in a different server from the one they act on."""
    v = discord.ui.View(timeout=None)
    if kind == PENDING_ALERT:
        v.add_item(discord.ui.Button(label="Mark handled", emoji="✅", style=discord.ButtonStyle.secondary,
                                     custom_id=f"{CUSTOM_ID_PREFIX}:handled:{list_id}:{user_id}:{guild_id}"))
    elif kind == PENDING_BAN:
        v.add_item(discord.ui.Button(label="Approve Ban", emoji="🔨", style=discord.ButtonStyle.danger,
                                     custom_id=f"{CUSTOM_ID_PREFIX}:ban:{list_id}:{user_id}:{guild_id}"))
        v.add_item(discord.ui.Button(label="Ignore", emoji="✖️", style=discord.ButtonStyle.secondary,
                                     custom_id=f"{CUSTOM_ID_PREFIX}:ignore:{list_id}:{user_id}:{guild_id}"))
    else:
        v.add_item(discord.ui.Button(label="Approve Unban", emoji="🕊️", style=discord.ButtonStyle.success,
                                     custom_id=f"{CUSTOM_ID_PREFIX}:unban:{list_id}:{user_id}:{guild_id}"))
        v.add_item(discord.ui.Button(label="Keep Ban", emoji="🔒", style=discord.ButtonStyle.secondary,
                                     custom_id=f"{CUSTOM_ID_PREFIX}:keep:{list_id}:{user_id}:{guild_id}"))
    return v


def parse_custom_id(cid: str) -> Optional[tuple[str, int, int, int]]:
    """(action, list, user, server). Cards from before the server was in the ID give server 0,
    meaning the server they were pressed in."""
    parts = cid.split(":")
    if len(parts) not in (4, 5) or parts[0] != CUSTOM_ID_PREFIX or parts[1] not in {"ban", "ignore", "unban", "keep", "handled"}:
        return None
    try:
        guild_id = int(parts[4]) if len(parts) == 5 else 0
        if len(parts) == 5 and guild_id <= 0:
            return None
        return parts[1], int(parts[2]), int(parts[3]), guild_id
    except ValueError:
        return None


# ======================================================================
# Bot
# ======================================================================
class BanSyncBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        intents.moderation = True  # ban/unban + audit log events (not privileged)
        intents.members = MEMBERS_INTENT
        super().__init__(command_prefix=commands.when_mentioned, intents=intents, help_command=None)
        self.db = Database(DATABASE_URL)
        self.engine = SyncEngine(self.db, self)
        self.owner_set: set[int] = set(EXTRA_OWNER_IDS)
        self._known_names: dict[int, str] = {}  # names of servers Halo is in, for servers this bot isn't in

    # ---------- lifecycle ----------
    async def setup_hook(self) -> None:
        await self.db.connect()
        await self.db.listen(self.engine.on_peer_event)
        self.keep_listening.start()

        app = await self.application_info()
        if app.team:
            self.owner_set |= {m.id for m in app.team.members}
        elif app.owner:
            self.owner_set.add(app.owner.id)
        log.info("Bot owners: %s", self.owner_set)

        for cmd in (syncbans, synccurrentbans, setupban, staffalerts):
            self.tree.add_command(cmd)
        owner_group = OwnerGroup()
        home_ok = False
        if HOME_GUILD_ID:
            home = discord.Object(HOME_GUILD_ID)
            self.tree.add_command(owner_group, guild=home)
            try:
                await self.tree.sync(guild=home)
                home_ok = True
            except discord.HTTPException as e:
                # Usually: the bot hasn't been invited to that server yet.
                self.tree.remove_command(owner_group.name, guild=home)
                log.warning("Couldn't add owner commands to HOME_GUILD_ID %s (%s). Using global commands; "
                            "invite me there and restart to move them.", HOME_GUILD_ID, e.text or e)
        if not home_ok:
            self.tree.add_command(owner_group)
        await self.tree.sync()
        app_id = self.application_id
        log.info("Invite link: %s", discord.utils.oauth_url(app_id, permissions=REQUIRED_PERMS,
                                                            scopes=("bot", "applications.commands")))
        log.info("Alert-only invite link (no mod permissions): %s",
                 discord.utils.oauth_url(app_id, permissions=ALERT_ONLY_PERMS, scopes=("bot", "applications.commands")))
        log.info("Commands synced (new ones can take a few minutes to appear)")

    @tasks.loop(seconds=30)
    async def keep_listening(self) -> None:
        try:
            self._known_names = await self.db.known_guild_names()
        except Exception:
            log.warning("Could not refresh server names")
        conn = self.db._listen_conn
        if conn is None or conn.is_closed():
            log.warning("Lost the connection that hears Halo; reconnecting")
            try:
                await self.db.listen(self.engine.on_peer_event)
            except Exception:
                log.exception("Reconnect failed; will retry")

    async def close(self) -> None:
        await self.db.close()
        await super().close()

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s) in %d servers", self.user, self.user.id, len(self.guilds))

    # ---------- DiscordAPI for the sync engine ----------
    def in_guild(self, guild_id: int) -> bool:
        return self.get_guild(guild_id) is not None

    def guild_name(self, guild_id: int) -> str:
        g = self.get_guild(guild_id)
        return g.name if g else self._known_names.get(guild_id, f"server {guild_id}")

    async def is_member(self, guild_id: int, user_id: int) -> bool:
        g = self.get_guild(guild_id)
        if not g:
            return False
        if g.get_member(user_id):
            return True
        try:
            await g.fetch_member(user_id)
            return True
        except discord.HTTPException:
            return False

    async def get_ban_reason(self, guild_id: int, user_id: int) -> tuple[bool, Optional[str]]:
        g = self.get_guild(guild_id)
        if not g:
            return False, None
        try:
            ban = await g.fetch_ban(discord.Object(user_id))
            return True, ban.reason
        except discord.NotFound:
            return False, None
        except discord.HTTPException:
            return False, None

    async def ban(self, guild_id: int, user_id: int, reason: str) -> Optional[str]:
        g = self.get_guild(guild_id)
        if not g:
            return "I'm not in that server."
        try:
            await g.ban(discord.Object(user_id), reason=reason[:512], delete_message_seconds=0)
            return None
        except discord.NotFound:
            return "User not found."
        except discord.Forbidden:
            return "Missing permission. Make sure I have **Ban Members** and my role is above theirs."
        except discord.HTTPException as e:
            return f"Discord error: {e.text or e}"

    async def unban(self, guild_id: int, user_id: int, reason: str) -> Optional[str]:
        g = self.get_guild(guild_id)
        if not g:
            return "I'm not in that server."
        try:
            await g.unban(discord.Object(user_id), reason=reason[:512])
            return None
        except discord.NotFound:
            return "Not banned."
        except discord.Forbidden:
            return "Missing permission. Make sure I have **Ban Members**."
        except discord.HTTPException as e:
            return f"Discord error: {e.text or e}"

    async def post_request(self, guild_id, channel_id, kind, lst, user_id, reason, source, moderator,
                           auto_status=None) -> int:
        ch = self.get_channel(channel_id)
        if not isinstance(ch, discord.abc.Messageable):
            raise RuntimeError(f"Approval channel {channel_id} not found")
        try:
            user = await self.fetch_user(user_id)
        except discord.HTTPException:
            user = None
        status = auto_status or ("⏳ Waiting for a moderator" if kind == PENDING_ALERT else "⏳ Awaiting approval")
        ch_guild = getattr(getattr(ch, "guild", None), "id", guild_id)
        server = self.guild_name(guild_id) if ch_guild != guild_id else ""  # posted in a staff server
        embed = build_card(kind, lst.name, user, user_id, reason, source, moderator, status, server)
        if auto_status:
            embed.color = 0x3498DB
            msg = await ch.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        else:
            msg = await ch.send(embed=embed, view=card_view(kind, lst.id, user_id, guild_id),
                                allowed_mentions=discord.AllowedMentions.none())
        return msg.id

    async def post_ban_log(self, channel_id: int, guild_id: int, user_id: int, reason: str, moderator: str) -> None:
        ch = self.get_channel(channel_id)
        if not isinstance(ch, discord.abc.Messageable):
            return
        try:
            user = await self.fetch_user(user_id)
        except discord.HTTPException:
            user = None
        e = discord.Embed(title=f"🔨 Banned in {self.guild_name(guild_id)}", color=0xE74C3C)
        e.add_field(name="User", value=f"<@{user_id}>\n`{user or 'unknown'}`\n`{user_id}`", inline=True)
        e.add_field(name="Banned by", value=moderator or "Unknown", inline=True)
        e.add_field(name="Reason", value=reason[:1024], inline=False)
        if user and user.display_avatar:
            e.set_thumbnail(url=user.display_avatar.url)
        e.timestamp = discord.utils.utcnow()
        try:
            await ch.send(embed=e, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as err:
            log.warning("Could not post to staff server: %s", err)

    async def close_request(self, channel_id: int, message_id: int, status: str) -> None:
        ch = self.get_channel(channel_id)
        if not isinstance(ch, discord.abc.Messageable):
            return
        try:
            msg = await ch.fetch_message(message_id)
            if not msg.embeds:
                return
            e = msg.embeds[0]
            for i, f in enumerate(e.fields):
                if f.name == "Status":
                    e.set_field_at(i, name="Status", value=status, inline=False)
            e.color = 0x95A5A6 if status.startswith(("❌", "🚫", "🔒")) else 0x2ECC71
            await msg.edit(embed=e, view=None)
        except discord.HTTPException as err:
            log.warning("Could not update request card: %s", err)

    async def send_text(self, channel_id: int, text: str) -> None:
        ch = self.get_channel(channel_id)
        if isinstance(ch, discord.abc.Messageable):
            try:
                await ch.send(text, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    async def fetch_all_bans(self, guild_id: int) -> list[tuple[int, Optional[str]]]:
        g = self.get_guild(guild_id)
        if not g:
            return []
        return [(b.user.id, b.reason) async for b in g.bans(limit=10000)]

    # ---------- permissions ----------
    async def can_decide(self, member: discord.abc.User, guild: discord.Guild, target: int = 0) -> bool:
        """guild is where the button was pressed; target the server the card acts on, when different
        (a staff server's card): then the staff roles, or Ban Members in the staff server, decide."""
        if OWNER_CAN_APPROVE and member.id in self.owner_set:
            return True
        if not isinstance(member, discord.Member):
            return False
        if target and target != guild.id:
            cfg = await self.db.get_config(target)
            if not cfg.has_staff_link or cfg.staff_guild != guild.id:
                return False  # not (or no longer) that server's staff server
            p = member.guild_permissions
            return (member.id == guild.owner_id or p.administrator or p.ban_members
                    or any(r.id in cfg.staff_roles for r in member.roles))
        p = member.guild_permissions
        if member.id == guild.owner_id or p.administrator or p.ban_members:
            return True
        cfg = await self.db.get_config(guild.id)
        return any(r.id in cfg.approver_roles for r in member.roles)

    # ---------- audit log ----------
    async def find_audit(self, guild: discord.Guild, user: discord.abc.User):
        """(moderator, reason) for the most recent ban of `user`, from humans, other bots, AutoMod or the API."""
        for attempt in range(4):
            try:
                async for entry in guild.audit_logs(limit=15, action=discord.AuditLogAction.ban):
                    if entry.target and entry.target.id == user.id:
                        if (discord.utils.utcnow() - entry.created_at).total_seconds() < 120:
                            return entry.user, entry.reason
            except discord.Forbidden:
                log.warning("Missing View Audit Log in %s", guild.name)
                break
            except discord.HTTPException:
                pass
            await asyncio.sleep(1.5 * (attempt + 1))  # audit log entries can lag behind the event
        try:
            return None, (await guild.fetch_ban(user)).reason
        except discord.HTTPException:
            return None, None

    # ---------- events ----------
    async def on_member_ban(self, guild: discord.Guild, user: discord.User | discord.Member) -> None:
        try:
            if not (await self.db.get_config(guild.id)).lite_handles:
                return
            moderator, reason = await self.find_audit(guild, user)
            await self.engine.log_staff_ban(guild.id, user.id, reason,
                                            f"{moderator} (<@{moderator.id}>)" if moderator else "")
            if moderator and moderator.id == self.user.id:
                return
            await self.engine.on_local_ban(guild.id, user.id, reason, str(moderator) if moderator else "")
        except Exception:
            log.exception("Error handling ban of %s in %s", user, guild)

    async def on_member_unban(self, guild: discord.Guild, user: discord.User) -> None:
        try:
            await self.engine.on_local_unban(guild.id, user.id)
        except Exception:
            log.exception("Error handling unban of %s in %s", user, guild)

    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            return
        try:
            await self.engine.on_member_join(member.guild.id, member.id)
        except Exception:
            log.exception("Error checking %s joining %s", member, member.guild)

    # ---------- buttons ----------
    async def on_interaction(self, inter: discord.Interaction) -> None:
        if inter.type is not discord.InteractionType.component or not inter.guild:
            return
        parsed = parse_custom_id((inter.data or {}).get("custom_id", ""))
        if not parsed:
            return
        action, list_id, user_id, target = parsed
        target = target or inter.guild.id
        try:
            if not await self.can_decide(inter.user, inter.guild, target):
                return await inter.response.send_message(
                    "⛔ Only the staff role or members with Ban Members here can decide this." if target != inter.guild.id
                    else "⛔ Only the server owner, administrators, members with Ban Members, or an approver role "
                         "can decide this.", ephemeral=True)
            await inter.response.defer(ephemeral=True, thinking=True)
            status, reply = await self.engine.decide(target, list_id, user_id, action, str(inter.user))
            if status and inter.message:
                await self.close_request(inter.channel_id, inter.message.id, status)
            await inter.followup.send(reply, ephemeral=True)
        except Exception:
            log.exception("Button handling failed")
            msg = "Something went wrong handling that. Check the bot logs."
            if inter.response.is_done():
                await inter.followup.send(msg, ephemeral=True)
            else:
                await inter.response.send_message(msg, ephemeral=True)

    # ---------- background jobs ----------
    def run_and_report(self, coro, channel_id: int) -> None:
        async def runner():
            try:
                text = await coro
            except Exception:
                log.exception("Background job failed")
                text = "it failed, please try again later."
            if channel_id:
                await self.send_text(channel_id, text)
        asyncio.get_running_loop().create_task(runner())


bot = BanSyncBot()


def settings_text(cfg: GuildConfig, lists, changed: bool) -> str:
    lines = ["✅ Saved.\n" if changed else "", "**Ban Sync settings**"]
    lines.append("• Handled by: " + ("this bot" if cfg.lite_handles
                                     else "Halo (run `/syncbans` here to switch to this bot)"))
    lines.append(f"• List bans: {mode_label(cfg.mode)}")
    lines.append(f"• Applies to: {scope_label(cfg.scope)}")
    lines.append(f"• Approval channel: <#{cfg.approval_channel}>" if cfg.approval_channel
                 else "• Approval channel: not set")
    lines.append("• This server's bans: " + ("shared to its lists" if cfg.share_bans else "not shared"))
    lines.append("• This server's unbans: " + ("sent to the other servers" if cfg.share_unbans else "kept local"))
    if cfg.approver_roles:
        lines.append("• Approver roles: " + ", ".join(f"<@&{r}>" for r in cfg.approver_roles))
    if cfg.has_staff_link:
        logged = ", and this server's bans are logged there" if cfg.staff_ban_log else ""
        lines.append(f"• Staff server: **{bot.guild_name(cfg.staff_guild)}** <#{cfg.staff_channel}>: cards and alerts "
                     f"go there instead{logged}. Change it with `/staffalerts` in that server.")
    if lists:
        lines.append("\nLists: " + ", ".join(f"**{l.name}** ({l.bans} bans)" for l in lists))
    else:
        lines.append("\nNot on any ban list yet. Join one with `/syncbans <code>`.")
    if cfg.mode not in (MODE_AUTO, MODE_SEND_ONLY) and not (cfg.approval_channel or cfg.has_staff_link):
        lines.append("\n⚠️ This mode needs a channel. Set one with the `channel` option.")
    if cfg.mode == MODE_SEND_ONLY:
        lines.append("\nℹ️ Send only: this server's bans go to its lists, but nothing from the lists is applied here."
                     + ("" if cfg.share_bans else " ⚠️ Sharing is off too, so ban sync does nothing here. "
                                                  "Turn it on with `share:On`."))
    if cfg.mode == MODE_ALERT:
        lines.append("\nℹ️ Alert only: I never ban here. I warn your moderators when someone on a list is a member, "
                     "and this server's own bans aren't shared.")
    if not MEMBERS_INTENT and cfg.scope == SCOPE_MEMBERS:
        lines.append("\nℹ️ People who join later are only checked when you run `/syncbans`, "
                     "since I can't see joins on this setup.")
    return "\n".join(l for l in lines if l is not None).strip()


# ======================================================================
# Server commands (Manage Server)
# ======================================================================
async def require_manager(inter: discord.Interaction) -> bool:
    """Server commands: members with Manage Server (or admins) and the bot owners, who can set up any server.
    Replies and returns False for everyone else."""
    if inter.user.id in bot.owner_set:
        return True
    perms = getattr(inter.user, "guild_permissions", None)
    if perms and (perms.manage_guild or perms.administrator):
        return True
    await inter.response.send_message("⛔ You need the **Manage Server** permission to set up ban sync here.",
                                      ephemeral=True)
    return False


@app_commands.command(name="syncbans", description="Join a ban list with its invite code and apply its bans, "
                                                    "or re-apply your lists' bans")
@app_commands.describe(code="Invite code for a ban list (leave out to re-sync)")
@app_commands.guild_only()
async def syncbans(inter: discord.Interaction, code: Optional[str] = None):
    if not await require_manager(inter):
        return
    db = bot.db
    gid = inter.guild_id
    cfg = await db.get_config(gid)
    notes = []

    if code:
        lst = await db.list_by_code(code)
        if not lst:
            return await inter.response.send_message(
                "That invite code doesn't match any ban list. Check it with whoever gave it to you.", ephemeral=True)
        if await db.join_list(lst.id, gid):
            notes.append(f"✅ Joined the ban list **{lst.name}** ({lst.bans} bans, {lst.servers} other servers).")
        else:
            notes.append(f"This server is already on **{lst.name}**.")
    elif not await db.guild_lists(gid):
        return await inter.response.send_message(
            "This server isn't on any ban list yet. Run `/syncbans` with an invite code to join one.", ephemeral=True)

    if not cfg.lite_handles:
        cfg.handler = HANDLER_LITE
        notes.append("This bot now handles ban sync here, instead of Halo.")
    if cfg.mode != MODE_AUTO and not cfg.approval_channel:
        cfg.approval_channel = inter.channel_id
        notes.append(f"Approval requests will be posted in <#{inter.channel_id}>. Change that with `/setupban`.")
    await db.save_config(cfg)

    if not cfg.receives:
        notes.append("📤 This server is in send-only mode: its bans go to the list, and nothing from the list is "
                     "applied here. Upload the bans you already have with `/synccurrentbans`.")
        return await inter.response.send_message("\n".join(notes))
    notes.append(f"🔄 Syncing bans now ({mode_label(cfg.mode)}, {scope_label(cfg.scope)}). "
                 "I'll post the result here when it's done.")
    await inter.response.send_message("\n".join(notes))
    bot.run_and_report(_prefixed("🔄 **Ban Sync:** ", bot.engine.full_sync(gid)), inter.channel_id)


async def _prefixed(prefix: str, coro) -> str:
    return prefix + await coro


@app_commands.command(name="synccurrentbans", description="Upload this server's existing bans to its ban lists")
@app_commands.guild_only()
async def synccurrentbans(inter: discord.Interaction):
    if not await require_manager(inter):
        return
    db = bot.db
    gid = inter.guild_id
    lists = await db.guild_lists(gid)
    if not lists:
        return await inter.response.send_message(
            "This server isn't on any ban list yet. Join one with `/syncbans <code>` first.", ephemeral=True)
    cfg = await db.get_config(gid)
    if cfg.mode == MODE_ALERT:
        return await inter.response.send_message(
            "This server is in alert-only mode, where I have no permission to read your bans. "
            "Switch modes with `/setupban mode:` first.", ephemeral=True)
    if not cfg.share_bans:
        return await inter.response.send_message(
            "Sharing this server's bans is turned off. Turn it on with `/setupban share:On` first.", ephemeral=True)

    await inter.response.send_message(
        f"📤 Uploading this server's bans to {', '.join(f'**{l.name}**' for l in lists)}. I'll post the result here "
        f"when it's done.\nServers on auto ban apply them right away; servers on approval get one summary and review "
        f"them with `/syncbans` ({MAX_APPROVALS_PER_SYNC} at a time).")
    bot.run_and_report(_prefixed("📤 **Ban Sync import:** ", bot.engine.import_bans(gid)), inter.channel_id)


@app_commands.command(name="setupban", description="Show or change how this server handles bans from its ban lists")
@app_commands.describe(mode="Ban automatically, ask for approval, or only alert (no mod permissions)", who="Only current members, or everyone on the list",
                       channel="Where approval requests are posted",
                       unbans="Send this server's unbans to the other servers, or keep them local",
                       share="Share this server's bans to its lists",
                       approver_add="Let a role press the approval buttons", approver_remove="Remove an approver role")
@app_commands.choices(
    mode=[app_commands.Choice(name="Auto ban", value=MODE_AUTO),
          app_commands.Choice(name="Request approval", value=MODE_APPROVAL),
          app_commands.Choice(name="Alert only (no moderator permissions needed)", value=MODE_ALERT),
          app_commands.Choice(name="Send only (share our bans, never receive)", value=MODE_SEND_ONLY)],
    who=[app_commands.Choice(name="Only current members", value=SCOPE_MEMBERS),
         app_commands.Choice(name="Everyone on the list", value=SCOPE_ALL)],
    unbans=[app_commands.Choice(name="Send to other servers", value="send"),
            app_commands.Choice(name="Keep local", value="keep")],
    share=[app_commands.Choice(name="On", value="on"), app_commands.Choice(name="Off", value="off")],
)
@app_commands.guild_only()
async def setupban(inter: discord.Interaction,
                   mode: Optional[app_commands.Choice[str]] = None,
                   who: Optional[app_commands.Choice[str]] = None,
                   channel: Optional[discord.TextChannel] = None,
                   unbans: Optional[app_commands.Choice[str]] = None,
                   share: Optional[app_commands.Choice[str]] = None,
                   approver_add: Optional[discord.Role] = None,
                   approver_remove: Optional[discord.Role] = None):
    if not await require_manager(inter):
        return
    db = bot.db
    cfg = await db.get_config(inter.guild_id)
    changed = False
    if mode:
        cfg.mode, changed = mode.value, True
    if who:
        cfg.scope, changed = who.value, True
    if channel:
        cfg.approval_channel, changed = channel.id, True
    if unbans:
        cfg.share_unbans, changed = unbans.value == "send", True
    if share:
        cfg.share_bans, changed = share.value == "on", True
    if approver_add and approver_add.id not in cfg.approver_roles:
        cfg.approver_roles.append(approver_add.id)
        changed = True
    if approver_remove and approver_remove.id in cfg.approver_roles:
        cfg.approver_roles.remove(approver_remove.id)
        changed = True
    if changed:
        await db.save_config(cfg)

    text = settings_text(cfg, await db.guild_lists(inter.guild_id), changed)
    if DASHBOARD_URL:
        text += f"\n\nDashboard: <{DASHBOARD_URL}/manage/{inter.guild_id}/bansync>"
    await inter.response.send_message(text, ephemeral=True)


# ======================================================================
# Staff server (run in the staff server)
# ======================================================================
def staff_roles_label(roles: list[int]) -> str:
    return ", ".join(f"<@&{r}>" for r in roles) if roles else "members with Ban Members here"


async def main_server_ac(inter: discord.Interaction, current: str):
    cur = current.lower()
    return [app_commands.Choice(name=f"{g.name} ({g.id})"[:100], value=str(g.id))
            for g in sorted(inter.client.guilds, key=lambda g: g.name.lower())
            if g.id != inter.guild_id and (cur in g.name.lower() or cur in str(g.id))][:25]


@app_commands.command(name="staffalerts", description="Run in your staff server: post another server's ban sync "
                                                       "requests, alerts and bans in this channel")
@app_commands.describe(server="The server whose alerts should come here (leave out to see what's linked)",
                       role="Staff role here that may press the buttons", bans="Also log every ban made in that server here",
                       stop="Stop sending that server's alerts here")
@app_commands.autocomplete(server=main_server_ac)
@app_commands.choices(bans=[app_commands.Choice(name="On", value="on"), app_commands.Choice(name="Off", value="off")],
                      stop=[app_commands.Choice(name="Yes, stop", value="yes")])
@app_commands.guild_only()
async def staffalerts(inter: discord.Interaction, server: Optional[str] = None, role: Optional[discord.Role] = None,
                      bans: Optional[app_commands.Choice[str]] = None, stop: Optional[app_commands.Choice[str]] = None):
    if not await require_manager(inter):
        return
    db = bot.db
    staff_guild = inter.guild_id
    if not server:
        links = await db.staff_links(staff_guild)
        if not links:
            return await inter.response.send_message(
                "No server sends its ban sync alerts here yet. In the channel you want them in, run "
                "`/staffalerts server:<main server> role:@Staff`.", ephemeral=True)
        lines = ["**Servers sending their ban sync alerts here**"]
        lines += [f"• **{bot.guild_name(c.guild_id)}** (`{c.guild_id}`) → <#{c.staff_channel}>, bans "
                  f"{'logged' if c.staff_ban_log else 'not logged'}, buttons: {staff_roles_label(c.staff_roles)}"
                  for c in links]
        return await inter.response.send_message("\n".join(lines), ephemeral=True)

    main_id = int(server) if server.strip().isdigit() else 0
    if not main_id:
        raise app_commands.AppCommandError("Pick the main server from the suggestions, or paste its ID.")
    if main_id == staff_guild:
        raise app_commands.AppCommandError("That's this server. Run this in your **staff** server and pick the **main** one.")
    main = bot.get_guild(main_id)
    if not main:
        raise app_commands.AppCommandError("I'm not in that server, so I can't send its alerts here. Add me there first.")
    if inter.user.id not in bot.owner_set:
        member = main.get_member(inter.user.id)
        if member is None:
            try:
                member = await main.fetch_member(inter.user.id)
            except discord.HTTPException:
                member = None
        p = member.guild_permissions if member else None
        if not p or not (p.manage_guild or p.administrator):
            raise app_commands.AppCommandError(f"You need **Manage Server** in **{main.name}** too, to send its alerts here.")

    cfg = await db.get_config(main_id)
    if stop:
        if not cfg.has_staff_link or cfg.staff_guild != staff_guild:
            return await inter.response.send_message(f"**{main.name}** doesn't send its alerts here.", ephemeral=True)
        cfg.clear_staff_link()
        await db.save_config(cfg)
        return await inter.response.send_message(
            f"✅ Stopped. **{main.name}**'s cards and alerts go back to its own channel.", ephemeral=True)

    if cfg.staff_guild != staff_guild:  # new link: log bans by default, no roles yet
        cfg.staff_roles, cfg.staff_ban_log = [], True
    cfg.staff_guild, cfg.staff_channel = staff_guild, inter.channel_id
    if role:
        cfg.staff_roles = [role.id]
    if bans:
        cfg.staff_ban_log = bans.value == "on"
    await db.save_config(cfg)

    lines = [f"✅ **{main.name}**'s ban sync requests and alerts will be posted in <#{inter.channel_id}> instead of "
             f"its own channel.",
             "• Its bans: " + ("logged here" if cfg.staff_ban_log else "not logged here"),
             "• Who can press the buttons: " + staff_roles_label(cfg.staff_roles)]
    if not cfg.lite_handles:
        lines.append("\nℹ️ Halo handles ban sync in that server, so Halo posts here instead of me. It must be in this server.")
    elif cfg.mode not in (MODE_ALERT, MODE_SEND_ONLY):
        lines.append(f"\nI still need **Ban Members** in **{main.name}** for the Approve button to work.")
    await inter.response.send_message("\n".join(lines), ephemeral=True)


# ======================================================================
# Owner commands
# ======================================================================
async def server_ac(inter: discord.Interaction, current: str):
    cur = current.lower()
    return [app_commands.Choice(name=f"{g.name} ({g.id})"[:100], value=str(g.id))
            for g in sorted(inter.client.guilds, key=lambda g: g.name.lower())
            if cur in g.name.lower() or cur in str(g.id)][:25]


async def channel_ac(inter: discord.Interaction, current: str):
    server = getattr(inter.namespace, "server", None)
    g = inter.client.get_guild(int(server)) if server and str(server).isdigit() else None
    if not g:
        return []
    cur = current.lower()
    return [app_commands.Choice(name=f"#{ch.name}"[:100], value=str(ch.id))
            for ch in g.text_channels if cur in ch.name.lower()][:25]


async def list_ac(inter: discord.Interaction, current: str):
    cur = current.lower()
    return [app_commands.Choice(name=f"{l.name} ({l.invite_code})"[:100], value=l.invite_code)
            for l in await bot.db.all_lists() if cur in l.name.lower() or cur in l.invite_code.lower()][:25]


class OwnerGroup(app_commands.Group):
    def __init__(self):
        super().__init__(name="bansync", description="Ban Sync network (bot owner only)", guild_only=True)

    async def interaction_check(self, inter: discord.Interaction) -> bool:
        if inter.user.id in inter.client.owner_set:
            return True
        await inter.response.send_message("⛔ Only the bot owner can use this.", ephemeral=True)
        return False

    @app_commands.command(name="link", description="Put a server on a ban list and set it up, without needing Manage Server there")
    @app_commands.describe(server="Server to add", ban_list="The ban list", channel="Channel for cards and alerts",
                           mode="How list bans are handled there", who="Only current members, or everyone on the list")
    @app_commands.autocomplete(server=server_ac, ban_list=list_ac, channel=channel_ac)
    @app_commands.choices(
        mode=[app_commands.Choice(name="Auto ban", value=MODE_AUTO),
              app_commands.Choice(name="Request approval", value=MODE_APPROVAL),
              app_commands.Choice(name="Alert only (no moderator permissions needed)", value=MODE_ALERT),
          app_commands.Choice(name="Send only (share our bans, never receive)", value=MODE_SEND_ONLY)],
        who=[app_commands.Choice(name="Only current members", value=SCOPE_MEMBERS),
             app_commands.Choice(name="Everyone on the list", value=SCOPE_ALL)],
    )
    async def link(self, inter: discord.Interaction, server: str, ban_list: str, channel: Optional[str] = None,
                   mode: Optional[app_commands.Choice[str]] = None, who: Optional[app_commands.Choice[str]] = None):
        g = inter.client.get_guild(int(server)) if server.isdigit() else None
        if not g:
            raise app_commands.AppCommandError("I'm not in that server (pick one from the list).")
        lst = await bot.db.list_by_code(ban_list)
        if not lst:
            raise app_commands.AppCommandError("Pick a ban list from the suggestions.")
        if channel and not (channel.isdigit() and g.get_channel(int(channel))):
            raise app_commands.AppCommandError("That channel isn't in the selected server (pick one from the list).")

        # Settings first, so the first sync already uses them.
        cfg = await bot.db.get_config(g.id)
        cfg.handler = HANDLER_LITE
        if channel:
            cfg.approval_channel = int(channel)
        if mode:
            cfg.mode = mode.value
        if who:
            cfg.scope = who.value
        await bot.db.save_config(cfg)
        await bot.db.join_list(lst.id, g.id)

        needed = ALERT_ONLY_PERMS if cfg.mode == MODE_ALERT else REQUIRED_PERMS
        missing = [n for n, v in needed if v and not getattr(g.me.guild_permissions, n)]
        warn = f"\n⚠️ Missing permissions there: `{', '.join(missing)}`" if missing else ""
        if not cfg.approval_channel and cfg.mode != MODE_AUTO:
            warn += "\n⚠️ No channel set, so nothing can be posted there. Add `channel:`."
        elif cfg.approval_channel:
            ch = g.get_channel(cfg.approval_channel)
            p = ch.permissions_for(g.me) if ch else None
            if not p or not (p.view_channel and p.send_messages and p.embed_links):
                warn += f"\n⚠️ I can't post in <#{cfg.approval_channel}>: give me View Channel, Send Messages and Embed Links there."
        await inter.response.send_message(
            f"✅ **{g.name}** is on **{lst.name}**, handled by this bot ({mode_label(cfg.mode)}, "
            f"{'members only' if cfg.mode == MODE_ALERT else scope_label(cfg.scope)}).{warn}", ephemeral=True)
        if not cfg.receives:
            return
        bot.run_and_report(_prefixed("🔄 **Ban Sync:** ", bot.engine.full_sync(g.id)), cfg.approval_channel)

    @app_commands.command(name="unlink", description="Take a server off a ban list")
    @app_commands.autocomplete(server=server_ac, ban_list=list_ac)
    async def unlink(self, inter: discord.Interaction, server: str, ban_list: str):
        lst = await bot.db.list_by_code(ban_list)
        if not lst or not server.isdigit():
            raise app_commands.AppCommandError("Pick a server and a ban list from the suggestions.")
        ok = await bot.db.leave_list(lst.id, int(server))
        await inter.response.send_message("✅ Removed. Bans already applied stay in place." if ok
                                          else "That server wasn't on that list.", ephemeral=True)

    @app_commands.command(name="lists", description="Every ban list, its servers and which bot handles each")
    async def lists(self, inter: discord.Interaction):
        e = discord.Embed(title="🔗 Ban lists", color=0x5865F2,
                          description="Create and manage lists in Halo's owner panel.")
        for lst in await bot.db.all_lists():
            guilds = await bot.db.list_guilds(lst.id)
            handlers = await bot.db.guild_handlers(guilds)
            lines = [f"• {inter.client.guild_name(g)} — {'this bot' if handlers.get(g) == HANDLER_LITE else 'Halo'}"
                     for g in guilds]
            e.add_field(name=f"{lst.name} • `{lst.invite_code}` • {lst.bans} bans"[:256],
                        value=("\n".join(lines) or "No servers yet")[:1024], inline=False)
        await inter.response.send_message(embed=e, ephemeral=True)

    @app_commands.command(name="lookup", description="Which ban lists a user is on")
    @app_commands.describe(user_id="The user's ID")
    async def lookup(self, inter: discord.Interaction, user_id: str):
        if not user_id.isdigit():
            raise app_commands.AppCommandError("Give a numeric user ID.")
        found = await bot.db.entries_for_user(int(user_id))
        if not found:
            return await inter.response.send_message("That user isn't on any ban list.", ephemeral=True)
        e = discord.Embed(title=f"Ban lists for {user_id}", color=0x5865F2)
        for entry, list_name in found:
            src = "the list owner" if not entry.source_guild_id else inter.client.guild_name(entry.source_guild_id)
            by = f" by {entry.moderator}" if entry.moderator else ""
            e.add_field(name=list_name[:256], value=f"From {src}{by}\nReason: {entry.reason}"[:1024], inline=False)
        await inter.response.send_message(embed=e, ephemeral=True)

    @app_commands.command(name="invite", description="Invite links: normal, and alert-only (no mod permissions)")
    async def invite(self, inter: discord.Interaction):
        scopes = ("bot", "applications.commands")
        full = discord.utils.oauth_url(inter.client.user.id, permissions=REQUIRED_PERMS, scopes=scopes)
        alert = discord.utils.oauth_url(inter.client.user.id, permissions=ALERT_ONLY_PERMS, scopes=scopes)
        await inter.response.send_message(
            f"**Normal** (can ban):\n{full}\n\n**Alert only** (no moderator permissions; use "
            f"`/setupban mode:Alert only` there):\n{alert}", ephemeral=True)


@bot.tree.error
async def on_app_command_error(inter: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure) and inter.response.is_done():
        return
    msg = str(error) if not isinstance(error, app_commands.CommandInvokeError) else "Something went wrong."
    if isinstance(error, app_commands.CommandInvokeError):
        log.exception("Command error", exc_info=error.original)
    if inter.response.is_done():
        await inter.followup.send(f"⚠️ {msg}", ephemeral=True)
    else:
        await inter.response.send_message(f"⚠️ {msg}", ephemeral=True)


if __name__ == "__main__":
    if not TOKEN or not DATABASE_URL:
        raise SystemExit("Set DISCORD_TOKEN and DATABASE_URL in your environment or .env file.")
    bot.run(TOKEN, log_handler=None)
