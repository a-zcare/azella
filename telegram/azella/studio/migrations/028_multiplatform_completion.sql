-- Additive completion of Core v1. Existing records, receipts and migrations stay intact.
ALTER TABLE azella_guilds ADD COLUMN IF NOT EXISTS subscription_required BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE azella_guilds ADD COLUMN IF NOT EXISTS ai_mentions BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE azella_guilds ADD COLUMN IF NOT EXISTS ai_channels JSONB NOT NULL DEFAULT '[]';
ALTER TABLE azella_guilds ADD COLUMN IF NOT EXISTS ai_library_tools BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE azella_guilds ADD COLUMN IF NOT EXISTS role_mappings JSONB NOT NULL DEFAULT '{}';
ALTER TABLE azella_account_links ADD COLUMN IF NOT EXISTS share_personal BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE azella_account_links ADD COLUMN IF NOT EXISTS share_favorites BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE azella_account_links ADD COLUMN IF NOT EXISTS share_preferences BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE azella_ai_policy ADD COLUMN IF NOT EXISTS rpm INTEGER NOT NULL DEFAULT 5 CHECK(rpm BETWEEN 1 AND 1000);
ALTER TABLE azella_ai_policy ADD COLUMN IF NOT EXISTS tpm INTEGER NOT NULL DEFAULT 20000 CHECK(tpm BETWEEN 1 AND 10000000);
ALTER TABLE azella_ai_policy ADD COLUMN IF NOT EXISTS concurrency INTEGER NOT NULL DEFAULT 1 CHECK(concurrency BETWEEN 1 AND 10);
ALTER TABLE azella_ai_policy ADD COLUMN IF NOT EXISTS input_price INTEGER NOT NULL DEFAULT 0 CHECK(input_price>=0);
ALTER TABLE azella_ai_policy ADD COLUMN IF NOT EXISTS output_price INTEGER NOT NULL DEFAULT 0 CHECK(output_price>=0);
ALTER TABLE azella_ai_policy ADD COLUMN IF NOT EXISTS daily_cost BIGINT NOT NULL DEFAULT 0 CHECK(daily_cost>=0);
ALTER TABLE azella_ai_policy ADD COLUMN IF NOT EXISTS default_requests INTEGER NOT NULL DEFAULT 3 CHECK(default_requests BETWEEN 0 AND 10000);
ALTER TABLE azella_ai_requests ADD COLUMN IF NOT EXISTS input_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE azella_ai_requests ADD COLUMN IF NOT EXISTS output_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE azella_ai_requests ADD COLUMN IF NOT EXISTS estimated_cost BIGINT NOT NULL DEFAULT 0;
ALTER TABLE azella_ai_requests ADD COLUMN IF NOT EXISTS error_code TEXT;
CREATE TABLE IF NOT EXISTS azella_ai_budgets(
 platform TEXT NOT NULL CHECK(platform IN ('telegram','discord')),scope TEXT NOT NULL DEFAULT '*',
 enabled BOOLEAN NOT NULL DEFAULT false,daily_requests INTEGER NOT NULL CHECK(daily_requests BETWEEN 0 AND 100000),
 daily_tokens INTEGER NOT NULL CHECK(daily_tokens BETWEEN 0 AND 100000000),expires_at TIMESTAMPTZ,
 PRIMARY KEY(platform,scope));
CREATE TABLE IF NOT EXISTS azella_ai_provider_state(
 singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK(singleton),failures INTEGER NOT NULL DEFAULT 0,
 open_until TIMESTAMPTZ NOT NULL DEFAULT now());
INSERT INTO azella_ai_provider_state(singleton) VALUES(true) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS azella_core_members(
 platform TEXT NOT NULL CHECK(platform IN ('telegram','discord')),user_id TEXT NOT NULL,scope TEXT NOT NULL DEFAULT 'dm',
 role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('user','moderator','guild_admin')),enabled BOOLEAN NOT NULL DEFAULT true,
 expires_at TIMESTAMPTZ,PRIMARY KEY(platform,user_id,scope));
CREATE TABLE IF NOT EXISTS azella_core_capabilities(
 platform TEXT NOT NULL CHECK(platform IN ('telegram','discord')),user_id TEXT NOT NULL,
 capability TEXT NOT NULL CHECK(capability IN ('library_write','shared_library','ai_dm')),
 studio_user_id BIGINT REFERENCES studio_users(id),enabled BOOLEAN NOT NULL DEFAULT false,
 PRIMARY KEY(platform,user_id,capability));
CREATE TABLE IF NOT EXISTS azella_conversations(
 platform TEXT NOT NULL,user_id TEXT NOT NULL,scope TEXT NOT NULL,channel_id TEXT NOT NULL DEFAULT 'dm',
 enabled BOOLEAN NOT NULL DEFAULT false,max_turns INTEGER NOT NULL DEFAULT 4 CHECK(max_turns BETWEEN 1 AND 10),
 retention_days INTEGER NOT NULL DEFAULT 1 CHECK(retention_days BETWEEN 1 AND 30),epoch INTEGER NOT NULL DEFAULT 1,
 PRIMARY KEY(platform,user_id,scope,channel_id));
CREATE TABLE IF NOT EXISTS azella_conversation_turns(
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,platform TEXT NOT NULL,user_id TEXT NOT NULL,scope TEXT NOT NULL,
 channel_id TEXT NOT NULL,encrypted_text TEXT NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS azella_conversation_context ON azella_conversation_turns(platform,user_id,scope,channel_id,id DESC);
ALTER TABLE azella_platform_deliveries ADD COLUMN IF NOT EXISTS presentation JSONB;
ALTER TABLE azella_platform_deliveries ADD COLUMN IF NOT EXISTS guild_revision INTEGER;
ALTER TABLE azella_platform_deliveries ADD COLUMN IF NOT EXISTS preflight_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS azella_delivery_receipts(
 delivery_id BIGINT PRIMARY KEY REFERENCES azella_platform_deliveries(id),guild_id TEXT NOT NULL,channel_id TEXT NOT NULL,
 message_id TEXT NOT NULL,revision INTEGER NOT NULL,presentation JSONB NOT NULL,
 outcome TEXT NOT NULL CHECK(outcome IN ('confirmed','reconciled')),created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 UNIQUE(channel_id,message_id));
CREATE OR REPLACE FUNCTION azella_immutable_evidence() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'Core evidence is immutable'; END $$;
DROP TRIGGER IF EXISTS azella_receipt_immutable ON azella_delivery_receipts;
CREATE TRIGGER azella_receipt_immutable BEFORE UPDATE OR DELETE ON azella_delivery_receipts FOR EACH ROW EXECUTE FUNCTION azella_immutable_evidence();
DROP TRIGGER IF EXISTS azella_receipt_no_truncate ON azella_delivery_receipts;
CREATE TRIGGER azella_receipt_no_truncate BEFORE TRUNCATE ON azella_delivery_receipts FOR EACH STATEMENT EXECUTE FUNCTION azella_immutable_evidence();
DROP TRIGGER IF EXISTS azella_attempt_immutable ON azella_delivery_attempts;
CREATE TRIGGER azella_attempt_immutable BEFORE UPDATE OR DELETE ON azella_delivery_attempts FOR EACH ROW EXECUTE FUNCTION azella_immutable_evidence();
DROP TRIGGER IF EXISTS azella_attempt_no_truncate ON azella_delivery_attempts;
CREATE TRIGGER azella_attempt_no_truncate BEFORE TRUNCATE ON azella_delivery_attempts FOR EACH STATEMENT EXECUTE FUNCTION azella_immutable_evidence();
INSERT INTO studio_migrations(version) VALUES(28) ON CONFLICT DO NOTHING;
ALTER TABLE azella_ai_requests ADD COLUMN IF NOT EXISTS reservation_digest TEXT;
ALTER TABLE azella_ai_requests ADD COLUMN IF NOT EXISTS provider_started BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE azella_ai_policy ADD COLUMN IF NOT EXISTS provider_rpd INTEGER NOT NULL DEFAULT 100 CHECK(provider_rpd BETWEEN 1 AND 100000);
CREATE INDEX IF NOT EXISTS azella_conversation_retention ON azella_conversation_turns(created_at);
ALTER TABLE azella_guilds ADD COLUMN IF NOT EXISTS known_channels JSONB NOT NULL DEFAULT '[]';
ALTER TABLE azella_ai_policy ADD COLUMN IF NOT EXISTS model TEXT NOT NULL DEFAULT '';
ALTER TABLE azella_platform_deliveries ADD COLUMN IF NOT EXISTS image_digest TEXT;

ALTER TABLE azella_ai_requests ALTER COLUMN day SET DEFAULT ((now() AT TIME ZONE 'UTC')::date);
CREATE TABLE IF NOT EXISTS azella_core_user_rates(
 platform TEXT NOT NULL,user_id TEXT NOT NULL,window_start TIMESTAMPTZ NOT NULL,hits INTEGER NOT NULL,
 PRIMARY KEY(platform,user_id,window_start));
ALTER TABLE azella_guilds ADD COLUMN IF NOT EXISTS member_count INTEGER CHECK(member_count BETWEEN 0 AND 1000000);
ALTER TABLE azella_guilds ADD COLUMN IF NOT EXISTS members_observed_at TIMESTAMPTZ;
