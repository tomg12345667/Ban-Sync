# Ban Sync Bot

The lightweight companion to **Halo**. It does one thing: ban sync. It shares
Halo's ban lists, so communities that don't want a full moderation bot can
invite just this one, and still be on the same lists as servers that use Halo.

When someone is banned in a server on a list, whether by a moderator, AutoMod,
another bot (Dyno, Carl, Wick…) or the API, the other servers on that list get it:

> 🔨 **Ban Sync Request**: `@user` was banned in **Server A**. Should they be banned here as well?
> User · Ban list · Actioned by · Reason · Account created
> **[🔨 Approve Ban]  [✖️ Ignore]**

## How it fits with Halo

- **One set of lists.** The bot owner creates lists in Halo's owner panel
  (Owner panel → **Ban lists**). Each list has an invite code.
- **Each server picks a bot.** A server runs `/syncbans <code>` with whichever bot it
  invited. That bot then handles ban sync there. If both bots are in a server, only
  that one acts, so nothing happens twice. Running `/syncbans` with the other bot
  switches over.
- **Live link.** When either bot changes a list, it signals the other through
  Postgres, which applies the change to the servers it handles.
- This bot reads and writes Halo's database tables, so **Halo must be running
  its ban sync update** (the `halo` branch of
  [tomg12345667/yagpdb](https://github.com/tomg12345667/yagpdb/tree/halo)).

## Commands

**Server commands** (Manage Server, or the bot owner in any server; everyone else gets a short "no permission" reply):

| Command | What it does |
|---|---|
| `/syncbans code` | Join a ban list and apply its bans. Without a code, re-apply everything |
| `/synccurrentbans` | Upload this server's existing bans to its lists |
| `/setupban` | Show or change the settings below |
| `/staffalerts` | Run in a **staff server**: send another server's cards, alerts and bans there (see below) |

`/setupban` options:

| Option | Values | What it does |
|---|---|---|
| `mode` | Auto ban / Request approval / Alert only / Send only | Ban right away (and post a notice), post an approval card, only warn (see below), or share this server's bans without ever receiving any |
| `who` | Only current members / Everyone on the list | Members only (others are caught when they join), or ban ahead of time |
| `channel` | a channel | Where cards and sync results go |
| `unbans` | Send / Keep local | Send: unbanning here takes them off the lists, and other servers undo their list bans. Keep: they stay banned elsewhere, and this server stops applying their list ban |
| `share` | On / Off | Whether this server's own bans go onto its lists |
| `approver_add` / `approver_remove` | a role | Roles that can press the approval buttons |

The same settings are on Halo's dashboard (**Moderation → Ban Sync**) for servers
where Halo is also present.

### Alert only: no moderator permissions

Some communities won't give a bot any moderator permissions. Invite it with the
**alert-only link** (`/bansync invite` shows it; it asks only for View Channels, Send
Messages, Embed Links and Read Message History), then run:

```
/syncbans <code>
/setupban mode:Alert only
```

In this mode the bot **never bans or reads bans** in that server. When someone on one of
its lists is a member, the bot posts a ⚠️ alert: who they are, which list, why, and where they
were banned. Members are flagged when `/syncbans` runs and, with the Server Members intent
on, the moment they join. Moderators decide what to do; **Mark handled** closes the alert
and stops repeat alerts for that person. The server only receives: its own bans aren't shared.

**Who can press the buttons:** the server owner, administrators, members with
**Ban Members**, the server's approver roles, and the bot owner.

### Staff server alerts

For communities with a separate staff server. In the staff server, in the channel
the alerts should go to, someone with **Manage Server in both servers** runs:

```
/staffalerts server:<main server> role:@Staff
```

From then on the main server's approval cards and alerts are posted in that staff
channel instead of the main server's channel (with a **Server** line saying which
server they're for), and every ban made in the main server is logged there too
(who, reason, banned by). Pressing **Approve Ban** in the staff server bans in the main
server, so the bot still needs Ban Members there.

- **Buttons in the staff server:** the chosen staff role, members with Ban Members or
  admin in the staff server, and the bot owner.
- `bans:Off` keeps the cards but stops the ban log. `stop:Yes` unlinks.
- `/staffalerts` with no options lists the servers linked to this staff server.
- The bot must be in both servers. If it leaves the staff server, cards go back to
  the main server's own channel.

**Owner commands** (`/bansync`, bot owner only):

| Command | What it does |
|---|---|
| `/bansync link server ban_list [channel] [mode] [who]` | Put a server on a list and set it up, handled by this bot. Works in servers where you don't have Manage Server |
| `/bansync unlink server ban_list` | Take a server off a list |
| `/bansync lists` | Every list, its servers, and which bot handles each |
| `/bansync lookup user_id` | Which lists a user is on, where from, and why |
| `/bansync invite` | Invite links: normal, and alert-only (no moderator permissions) |

## Setup (next to Halo, with Docker)

1. **Create the bot** at <https://discord.com/developers/applications> as a new
   application, separate from Halo. Copy its token. If you want "only current members"
   to catch people when they join, also turn on **Server Members Intent** under Bot.
2. **Get the code** on the server that runs Halo:
   ```bash
   git clone https://github.com/tomg12345667/Ban-Sync /opt/ban-sync
   cd /opt/ban-sync
   cp .env.example .env
   nano .env   # token, and Halo's database password from yagpdb_docker/db.env
   ```
3. **Check Halo's Docker network name**, and fix `docker-compose.yml` if it differs:
   ```bash
   docker network ls | grep yagpdb      # usually yagpdb_docker_default
   ```
4. **Start it**:
   ```bash
   docker compose up -d --build
   docker compose logs -f              # "Logged in as ..." then Ctrl+C
   ```
5. **Invite it** with `/bansync invite`, then drag its role **above** the roles of
   anyone it may need to ban.

Permissions it needs: View Channels, Send Messages, Embed Links, Read Message
History, **Ban Members**, **View Audit Log**.

## Behavior notes

- **No loops:** bans either bot makes because of a list start with `[Ban Sync: <list>]`
  (older versions of this bot used `[BanSync]`) and are never shared again. Softbans
  aren't shared either.
- **Unbans** only undo bans that came from a list. A ban a server made on its own is
  never lifted by another server's unban.
- If an automatic ban fails (missing permission, role too low), the bot posts an
  approval card instead, so a human can retry once it's fixed.
- A full sync checks up to 2,000 list bans and posts up to 25 approval cards at a
  time; run `/syncbans` again after handling them.
- Bans made while the bot is offline aren't caught; Discord doesn't replay those
  events. `/synccurrentbans` uploads anything missed.

## Moving from the old version

Earlier versions kept their own network in SQLite. That network isn't carried over
automatically. To move a server onto a shared list, create the list in Halo's owner
panel, then either run `/bansync link server ban_list` here or have the server's admins
run `/syncbans <code>`. Then run `/synccurrentbans` in each server to upload its
existing bans.

## Tests

The tests need a Postgres to create Halo's tables in (they drop and recreate them, so
use a throwaway database):

```bash
pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://postgres@localhost/bansync_test python -m pytest tests
```
