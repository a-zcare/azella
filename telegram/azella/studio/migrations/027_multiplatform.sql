-- Additive. No content copies and no live publishing/payment activation.
CREATE TABLE IF NOT EXISTS azella_core_nonces(
 key_id TEXT NOT NULL,nonce TEXT NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 PRIMARY KEY(key_id,nonce));
CREATE INDEX IF NOT EXISTS azella_core_nonce_time ON azella_core_nonces(created_at);
CREATE TABLE IF NOT EXISTS azella_guilds(
 id TEXT PRIMARY KEY CHECK(id ~ '^[1-9][0-9]{0,19}$'),
 name TEXT NOT NULL DEFAULT '',state TEXT NOT NULL DEFAULT 'pending'
 CHECK(state IN ('pending','approved','rejected','suspended','removed')),
 library_enabled BOOLEAN NOT NULL DEFAULT false,commands JSONB NOT NULL DEFAULT '["help","menu","search","random","library"]',
 channels JSONB NOT NULL DEFAULT '{}',revision INTEGER NOT NULL DEFAULT 1,
 discovered_at TIMESTAMPTZ NOT NULL DEFAULT now(),updated_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS azella_runtime_health(
 platform TEXT PRIMARY KEY CHECK(platform IN ('telegram','discord')),connected BOOLEAN NOT NULL,
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS azella_account_links(
 telegram_id TEXT PRIMARY KEY,discord_id TEXT NOT NULL UNIQUE,created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS azella_link_challenges(
 digest TEXT PRIMARY KEY,platform TEXT NOT NULL CHECK(platform IN ('telegram','discord')),
 user_id TEXT NOT NULL,expires_at TIMESTAMPTZ NOT NULL DEFAULT now()+interval '5 minutes');
CREATE TABLE IF NOT EXISTS azella_ai_grants(
 platform TEXT NOT NULL CHECK(platform IN ('telegram','discord')),user_id TEXT NOT NULL,
 scope TEXT NOT NULL DEFAULT 'dm',enabled BOOLEAN NOT NULL DEFAULT false,
 daily_requests INTEGER NOT NULL DEFAULT 3 CHECK(daily_requests BETWEEN 0 AND 10000),
 daily_tokens INTEGER NOT NULL DEFAULT 12000 CHECK(daily_tokens BETWEEN 0 AND 10000000),
 expires_at TIMESTAMPTZ,PRIMARY KEY(platform,user_id,scope));
CREATE TABLE IF NOT EXISTS azella_ai_requests(
 platform TEXT NOT NULL,user_id TEXT NOT NULL,scope TEXT NOT NULL,request_id TEXT NOT NULL,
 day DATE NOT NULL DEFAULT current_date,status TEXT NOT NULL CHECK(status IN ('reserved','success','failed','uncertain')),
 reserved_tokens INTEGER NOT NULL,actual_tokens INTEGER NOT NULL DEFAULT 0,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),PRIMARY KEY(platform,request_id));
CREATE INDEX IF NOT EXISTS azella_ai_daily ON azella_ai_requests(day,platform,user_id,scope);
CREATE TABLE IF NOT EXISTS azella_ai_policy(
 singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK(singleton),enabled BOOLEAN NOT NULL DEFAULT false,
 daily_requests INTEGER NOT NULL DEFAULT 100 CHECK(daily_requests BETWEEN 0 AND 100000),
 daily_tokens INTEGER NOT NULL DEFAULT 200000 CHECK(daily_tokens BETWEEN 0 AND 100000000));
INSERT INTO azella_ai_policy(singleton) VALUES(true) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS azella_platform_deliveries(
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,item_id BIGINT NOT NULL REFERENCES studio_items(id),
 revision INTEGER NOT NULL,platform TEXT NOT NULL CHECK(platform='discord'),guild_id TEXT NOT NULL REFERENCES azella_guilds(id),
 channel_id TEXT NOT NULL,actor_id BIGINT NOT NULL REFERENCES studio_users(id),
 state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','sending','sent','uncertain','failed','cancelled','stale')),
 claim_token TEXT,receipt TEXT,attempts INTEGER NOT NULL DEFAULT 0,error TEXT,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 UNIQUE(item_id,revision,platform,guild_id,channel_id));
CREATE TABLE IF NOT EXISTS azella_delivery_attempts(
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,delivery_id BIGINT NOT NULL REFERENCES azella_platform_deliveries(id),
 outcome TEXT NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT now());
INSERT INTO studio_migrations(version) VALUES(27) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS azella_discord_delivery_policy(
 singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK(singleton),enabled BOOLEAN NOT NULL DEFAULT false,
 paused BOOLEAN NOT NULL DEFAULT true,next_at TIMESTAMPTZ NOT NULL DEFAULT now());
INSERT INTO azella_discord_delivery_policy(singleton) VALUES(true) ON CONFLICT DO NOTHING;
