CREATE TABLE IF NOT EXISTS studio_storage_previews(token TEXT PRIMARY KEY,actor BIGINT NOT NULL REFERENCES studio_users(id),document JSONB NOT NULL,expires_at TIMESTAMPTZ NOT NULL,used BOOLEAN NOT NULL DEFAULT false);
CREATE INDEX IF NOT EXISTS studio_storage_previews_expiry ON studio_storage_previews(expires_at);

INSERT INTO studio_migrations(version) VALUES(16) ON CONFLICT DO NOTHING;
