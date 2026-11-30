ALTER TABLE studio_quality_results ADD COLUMN IF NOT EXISTS template_revision INTEGER NOT NULL DEFAULT 0;
ALTER TABLE studio_items ADD COLUMN IF NOT EXISTS editorial_state TEXT NOT NULL DEFAULT 'draft'
 CHECK(editorial_state IN ('draft','needs_info','reviewed','ready'));
CREATE TABLE IF NOT EXISTS studio_templates(
 kind TEXT PRIMARY KEY REFERENCES studio_types(name), definition JSONB NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1, updated_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS studio_batches(
 id TEXT PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES studio_users(id),
 operation TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'preview'
 CHECK(status IN ('preview','applied','undone')),
 actions JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), applied_at TIMESTAMPTZ);
CREATE INDEX IF NOT EXISTS studio_batches_owner ON studio_batches(user_id,created_at DESC);
CREATE TABLE IF NOT EXISTS studio_enrichment_jobs(
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES studio_users(id),
 item_id BIGINT NOT NULL REFERENCES studio_items(id), revision INTEGER NOT NULL,
 status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','processing','proposed','empty','error','stale','applied','dismissed')),
 candidate JSONB, changes JSONB NOT NULL DEFAULT '[]', note TEXT NOT NULL DEFAULT '',
 attempts INTEGER NOT NULL DEFAULT 0, next_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE UNIQUE INDEX IF NOT EXISTS studio_enrichment_pending ON studio_enrichment_jobs(user_id,item_id)
 WHERE status IN ('queued','processing','proposed');
CREATE INDEX IF NOT EXISTS studio_enrichment_due ON studio_enrichment_jobs(next_at,id) WHERE status IN ('queued','processing');
INSERT INTO studio_migrations(version) VALUES(6) ON CONFLICT DO NOTHING;
