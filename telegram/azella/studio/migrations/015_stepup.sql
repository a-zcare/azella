CREATE TABLE IF NOT EXISTS studio_stepup(
 token TEXT PRIMARY KEY REFERENCES studio_sessions(token) ON DELETE CASCADE,
 fingerprint TEXT NOT NULL, expires_at TIMESTAMPTZ NOT NULL);
CREATE TABLE IF NOT EXISTS studio_stepup_attempts(
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 user_id BIGINT NOT NULL REFERENCES studio_users(id), created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS studio_stepup_attempt_user ON studio_stepup_attempts(user_id,created_at);
INSERT INTO studio_migrations(version) VALUES(15) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS studio_login_attempts(
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 address_hash TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS studio_login_attempt_address ON studio_login_attempts(address_hash,created_at);
