-- Halo's ban list tables (bansync/bansync.go DBSchemas), for the tests only.
-- Halo creates these itself on startup.
CREATE TABLE IF NOT EXISTS bansync_lists (
	id BIGSERIAL PRIMARY KEY,
	name TEXT NOT NULL,
	description TEXT NOT NULL DEFAULT '',
	invite_code TEXT NOT NULL UNIQUE,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS bansync_members (
	list_id BIGINT NOT NULL REFERENCES bansync_lists(id) ON DELETE CASCADE,
	guild_id BIGINT NOT NULL,
	joined_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
	PRIMARY KEY (list_id, guild_id)
);
CREATE INDEX IF NOT EXISTS bansync_members_guild_idx ON bansync_members(guild_id);
CREATE TABLE IF NOT EXISTS bansync_entries (
	list_id BIGINT NOT NULL REFERENCES bansync_lists(id) ON DELETE CASCADE,
	user_id BIGINT NOT NULL,
	reason TEXT NOT NULL DEFAULT '',
	source_guild_id BIGINT NOT NULL DEFAULT 0,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
	PRIMARY KEY (list_id, user_id)
);
CREATE INDEX IF NOT EXISTS bansync_entries_user_idx ON bansync_entries(user_id);
CREATE TABLE IF NOT EXISTS bansync_guild_configs (
	guild_id BIGINT PRIMARY KEY,
	mode TEXT NOT NULL DEFAULT 'approval',
	scope TEXT NOT NULL DEFAULT 'members',
	approval_channel BIGINT NOT NULL DEFAULT 0,
	share_bans BOOLEAN NOT NULL DEFAULT true,
	share_unbans BOOLEAN NOT NULL DEFAULT true,
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS bansync_ignores (
	guild_id BIGINT NOT NULL,
	user_id BIGINT NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
	PRIMARY KEY (guild_id, user_id)
);
CREATE TABLE IF NOT EXISTS bansync_pending (
	guild_id BIGINT NOT NULL,
	user_id BIGINT NOT NULL,
	kind TEXT NOT NULL,
	list_id BIGINT NOT NULL,
	channel_id BIGINT NOT NULL DEFAULT 0,
	message_id BIGINT NOT NULL DEFAULT 0,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
	PRIMARY KEY (guild_id, user_id, kind)
);
-- Which bot acts for a server: Halo, or the standalone Ban Sync bot.
ALTER TABLE bansync_guild_configs ADD COLUMN IF NOT EXISTS handler TEXT NOT NULL DEFAULT 'halo';
ALTER TABLE bansync_guild_configs ADD COLUMN IF NOT EXISTS approver_roles BIGINT[] NOT NULL DEFAULT '{}';
ALTER TABLE bansync_entries ADD COLUMN IF NOT EXISTS moderator TEXT NOT NULL DEFAULT '';
ALTER TABLE bansync_guild_configs ADD COLUMN IF NOT EXISTS staff_guild BIGINT NOT NULL DEFAULT 0;
ALTER TABLE bansync_guild_configs ADD COLUMN IF NOT EXISTS staff_channel BIGINT NOT NULL DEFAULT 0;
ALTER TABLE bansync_guild_configs ADD COLUMN IF NOT EXISTS staff_roles BIGINT[] NOT NULL DEFAULT '{}';
ALTER TABLE bansync_guild_configs ADD COLUMN IF NOT EXISTS staff_ban_log BOOLEAN NOT NULL DEFAULT false;

-- Halo's record of servers it's in (bot/schema.go), used for server names.
CREATE TABLE IF NOT EXISTS joined_guilds (
	id BIGINT PRIMARY KEY, joined_at TIMESTAMPTZ NOT NULL DEFAULT now(), left_at TIMESTAMPTZ,
	member_count BIGINT NOT NULL DEFAULT 0, name TEXT NOT NULL, owner_id BIGINT NOT NULL DEFAULT 0,
	avatar TEXT NOT NULL DEFAULT ''
);
