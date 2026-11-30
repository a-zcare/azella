-- Opt-in policies extend the existing enrichment/cover queues, not publishing.
CREATE TABLE IF NOT EXISTS studio_metadata_providers(
 name TEXT PRIMARY KEY,enabled BOOLEAN NOT NULL DEFAULT false,
 terms_acknowledged BOOLEAN NOT NULL DEFAULT false,revision INTEGER NOT NULL DEFAULT 1,
 next_request_at TIMESTAMPTZ NOT NULL DEFAULT now(),updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO studio_metadata_providers(name,enabled,terms_acknowledged) VALUES
 ('tmdb',true,true),('openlibrary',true,true),('source',true,true),
 ('anilist',false,false),('googlebooks',false,false),('nominatim',false,false)
 ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS studio_metadata_cache(
 key TEXT PRIMARY KEY,provider TEXT NOT NULL REFERENCES studio_metadata_providers(name),
 document JSONB NOT NULL,expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS studio_metadata_cache_expiry ON studio_metadata_cache(expires_at);
CREATE TABLE IF NOT EXISTS studio_automation_policies(
 kind TEXT PRIMARY KEY REFERENCES studio_types(name),user_id BIGINT REFERENCES studio_users(id),
 enabled BOOLEAN NOT NULL DEFAULT false,on_create BOOLEAN NOT NULL DEFAULT false,
 auto_apply BOOLEAN NOT NULL DEFAULT false,providers JSONB NOT NULL DEFAULT '[]',
 interval_hours INTEGER NOT NULL DEFAULT 24 CHECK(interval_hours BETWEEN 1 AND 8760),
 batch_limit INTEGER NOT NULL DEFAULT 20 CHECK(batch_limit BETWEEN 1 AND 100),
 recheck_complete BOOLEAN NOT NULL DEFAULT false,next_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 revision INTEGER NOT NULL DEFAULT 1,updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS provider TEXT;
ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS auto_apply BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS policy_revision INTEGER;
ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS purpose TEXT NOT NULL DEFAULT 'metadata';
ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS images JSONB NOT NULL DEFAULT '[]';
ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS confidence DOUBLE PRECISION;
ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS paused BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE studio_cover_jobs ADD COLUMN IF NOT EXISTS paused BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE studio_cover_settings ADD COLUMN IF NOT EXISTS rights_confirmed BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE studio_cover_settings ADD COLUMN IF NOT EXISTS rights_basis TEXT NOT NULL DEFAULT '';
ALTER TABLE studio_quality_results ADD COLUMN IF NOT EXISTS score INTEGER;
ALTER TABLE studio_library_repairs ADD COLUMN IF NOT EXISTS purpose TEXT NOT NULL DEFAULT 'repair';
ALTER TABLE studio_batches ADD COLUMN IF NOT EXISTS context JSONB NOT NULL DEFAULT '{}';
CREATE INDEX IF NOT EXISTS studio_external_identity ON studio_items((attributes->>'external_id')) WHERE trashed_at IS NULL;
INSERT INTO studio_migrations(version) VALUES(22) ON CONFLICT DO NOTHING;

ALTER TABLE studio_enrichment_jobs ADD COLUMN IF NOT EXISTS generation BIGINT NOT NULL DEFAULT 0;
ALTER TABLE studio_cover_jobs ADD COLUMN IF NOT EXISTS generation BIGINT NOT NULL DEFAULT 0;
