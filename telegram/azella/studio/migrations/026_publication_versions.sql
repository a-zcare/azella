-- Append-only evidence for new known deliveries. No fabricated backfill.
CREATE TABLE IF NOT EXISTS studio_catalog_versions(
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 item_id BIGINT NOT NULL REFERENCES studio_items(id),job_id BIGINT NOT NULL REFERENCES studio_catalog_outbox(id),
 source_revision INTEGER NOT NULL,caption_revision INTEGER NOT NULL,
 caption TEXT NOT NULL,hashtags JSONB NOT NULL,entities JSONB NOT NULL,
 image JSONB NOT NULL,destination BIGINT NOT NULL CHECK(destination<0) REFERENCES studio_catalog_publish_settings(destination),
 topic_id BIGINT NOT NULL CHECK(topic_id>0),message_id BIGINT NOT NULL CHECK(message_id>0),
 actor_id BIGINT REFERENCES studio_users(id),outcome TEXT NOT NULL CHECK(outcome IN ('confirmed','reconciled')),
 fingerprint TEXT NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 UNIQUE(job_id,fingerprint,caption_revision));
CREATE INDEX IF NOT EXISTS studio_catalog_versions_item ON studio_catalog_versions(item_id,id DESC);
CREATE INDEX IF NOT EXISTS studio_catalog_versions_time ON studio_catalog_versions(created_at);
CREATE OR REPLACE FUNCTION studio_catalog_versions_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'Publication versions are immutable'; END $$;
DROP TRIGGER IF EXISTS studio_catalog_versions_immutable ON studio_catalog_versions;
CREATE TRIGGER studio_catalog_versions_immutable BEFORE UPDATE OR DELETE ON studio_catalog_versions
 FOR EACH ROW EXECUTE FUNCTION studio_catalog_versions_immutable();
INSERT INTO studio_migrations(version) VALUES(26) ON CONFLICT DO NOTHING;
DROP TRIGGER IF EXISTS studio_catalog_versions_no_truncate ON studio_catalog_versions;
CREATE TRIGGER studio_catalog_versions_no_truncate BEFORE TRUNCATE ON studio_catalog_versions
 FOR EACH STATEMENT EXECUTE FUNCTION studio_catalog_versions_immutable();
CREATE INDEX IF NOT EXISTS studio_security_event_time ON studio_audit(created_at) WHERE action LIKE 'security.%';
CREATE INDEX IF NOT EXISTS studio_provider_failure_time ON studio_enrichment_jobs(updated_at) WHERE status='error';
ALTER TABLE studio_catalog_outbox ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ;
ALTER TABLE studio_catalog_versions ADD COLUMN IF NOT EXISTS attempt_ms BIGINT CHECK(attempt_ms>=0);
CREATE INDEX IF NOT EXISTS studio_shared_activity_time ON studio_audit(created_at) WHERE action IN ('item_created','item_updated','batch_applied');
