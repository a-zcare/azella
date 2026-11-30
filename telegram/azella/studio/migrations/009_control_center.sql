ALTER TABLE studio_users DROP CONSTRAINT IF EXISTS studio_users_role_check;
ALTER TABLE studio_users ADD CONSTRAINT studio_users_role_check CHECK(role IN ('admin','group_admin','editor','viewer'));
ALTER TABLE studio_users ADD COLUMN IF NOT EXISTS group_scopes JSONB NOT NULL DEFAULT '[]';
ALTER TABLE studio_sessions ADD COLUMN IF NOT EXISTS id BIGINT GENERATED ALWAYS AS IDENTITY;
CREATE UNIQUE INDEX IF NOT EXISTS studio_session_id ON studio_sessions(id);
ALTER TABLE studio_sessions ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS studio_diagnostics(
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,user_id BIGINT NOT NULL REFERENCES studio_users(id),
 kind TEXT NOT NULL,request_key TEXT NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 completed_at TIMESTAMPTZ,result JSONB NOT NULL DEFAULT '{"status":"running"}',UNIQUE(user_id,request_key));
CREATE INDEX IF NOT EXISTS studio_diagnostics_history ON studio_diagnostics(user_id,id DESC);
CREATE TABLE IF NOT EXISTS studio_duplicate_decisions(
 user_id BIGINT REFERENCES studio_users(id),first_id BIGINT REFERENCES studio_items(id),second_id BIGINT REFERENCES studio_items(id),
 first_revision INTEGER NOT NULL,second_revision INTEGER NOT NULL,decision TEXT NOT NULL CHECK(decision='keep_both'),
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),PRIMARY KEY(user_id,first_id,second_id),CHECK(first_id<second_id));
INSERT INTO studio_migrations(version) VALUES(9) ON CONFLICT DO NOTHING;
