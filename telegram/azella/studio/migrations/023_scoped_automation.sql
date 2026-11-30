-- Same durable enrichment queue; SQLite identities are never global item IDs.
ALTER TABLE studio_enrichment_jobs ALTER COLUMN item_id DROP NOT NULL;
ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS source JSONB;
ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS source_key TEXT;
ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS source_record_id BIGINT;
ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS source_revision JSONB;
ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS source_owner BIGINT;
ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS plan_token TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS studio_scoped_enrichment_pending ON studio_enrichment_jobs(user_id,source_key,source_record_id)
 WHERE source IS NOT NULL AND status IN ('queued','processing','proposed');
CREATE TABLE IF NOT EXISTS studio_scoped_policies(
 user_id BIGINT REFERENCES studio_users(id) ON DELETE CASCADE,source_key TEXT NOT NULL,kind TEXT NOT NULL,
 source JSONB NOT NULL,source_owner BIGINT,enabled BOOLEAN NOT NULL DEFAULT false,
 providers JSONB NOT NULL DEFAULT '[]',auto_apply BOOLEAN NOT NULL DEFAULT false,
 interval_hours INTEGER NOT NULL DEFAULT 24 CHECK(interval_hours BETWEEN 1 AND 8760),
 batch_limit INTEGER NOT NULL DEFAULT 20 CHECK(batch_limit BETWEEN 1 AND 100),
 daily_budget INTEGER NOT NULL DEFAULT 50 CHECK(daily_budget BETWEEN 1 AND 1000),
 used INTEGER NOT NULL DEFAULT 0,budget_day DATE NOT NULL DEFAULT current_date,
 cursor_id BIGINT NOT NULL DEFAULT 0,next_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 revision INTEGER NOT NULL DEFAULT 1,PRIMARY KEY(user_id,source_key,kind));
CREATE TABLE IF NOT EXISTS studio_table_views(
 user_id BIGINT REFERENCES studio_users(id) ON DELETE CASCADE,name TEXT NOT NULL,
 document JSONB NOT NULL,revision INTEGER NOT NULL DEFAULT 1,updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 PRIMARY KEY(user_id,name));
CREATE TABLE IF NOT EXISTS studio_notification_preferences(
 user_id BIGINT PRIMARY KEY REFERENCES studio_users(id) ON DELETE CASCADE,
 document JSONB NOT NULL DEFAULT '{}',revision INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS studio_action_tokens(
 token_hash TEXT PRIMARY KEY,user_id BIGINT REFERENCES studio_users(id) ON DELETE CASCADE,
 telegram_id BIGINT NOT NULL,document JSONB NOT NULL,expires_at TIMESTAMPTZ NOT NULL,
 used BOOLEAN NOT NULL DEFAULT false);
CREATE INDEX IF NOT EXISTS studio_action_expiry ON studio_action_tokens(expires_at);
CREATE INDEX IF NOT EXISTS studio_title_candidates ON studio_items(kind,lower(title) text_pattern_ops);
CREATE INDEX IF NOT EXISTS studio_original_candidates ON studio_items(kind,lower((attributes->>'original_title')) text_pattern_ops);
INSERT INTO studio_migrations(version) VALUES(23) ON CONFLICT DO NOTHING;

CREATE OR REPLACE FUNCTION studio_match_key(value TEXT) RETURNS TEXT LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
 SELECT regexp_replace(translate(lower(regexp_replace(coalesce(value,''),'[[:space:]]*[([](18|19|20|21)[0-9]{2}[])][[:space:]]*$','')),'абвгдеёзийклмнопрстуфыэьъ','abvgdeezijklmnoprstufye'), '[[:space:]]+', ' ', 'g')
$$;
CREATE INDEX IF NOT EXISTS studio_match_title ON studio_items(kind,studio_match_key(title) text_pattern_ops);
CREATE INDEX IF NOT EXISTS studio_match_original ON studio_items(kind,studio_match_key(attributes->>'original_title') text_pattern_ops);

ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS matched_provider TEXT;
ALTER TABLE studio_scoped_policies ADD COLUMN IF NOT EXISTS auto_images BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE studio_scoped_policies ADD COLUMN IF NOT EXISTS image_rights_basis TEXT NOT NULL DEFAULT '';
DO $$ BEGIN
 IF NOT EXISTS(SELECT 1 FROM pg_constraint WHERE conrelid='studio_enrichment_jobs'::regclass AND conname='studio_enrichment_source_reference') THEN
  ALTER TABLE studio_enrichment_jobs ADD CONSTRAINT studio_enrichment_source_reference CHECK(
   (source IS NULL AND item_id IS NOT NULL) OR
   (source IS NOT NULL AND item_id IS NULL AND source_key IS NOT NULL AND source_record_id IS NOT NULL AND source_revision IS NOT NULL AND source->>'kind' IN ('personal','group')));
 END IF;
END $$;
ALTER TABLE studio_transfers ADD COLUMN IF NOT EXISTS source_owner BIGINT;
ALTER TABLE studio_transfers ADD COLUMN IF NOT EXISTS target_owner BIGINT;

CREATE INDEX IF NOT EXISTS studio_scoped_enrichment_history ON studio_enrichment_jobs(updated_at) WHERE source IS NOT NULL;
