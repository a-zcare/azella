CREATE TABLE IF NOT EXISTS studio_post_media (
 post_id BIGINT NOT NULL REFERENCES studio_posts(id) ON DELETE CASCADE,
 media_id BIGINT NOT NULL REFERENCES studio_media(id),
 position SMALLINT NOT NULL CHECK(position BETWEEN 0 AND 9),
 PRIMARY KEY(post_id,position), UNIQUE(post_id,media_id)
);
CREATE TABLE IF NOT EXISTS studio_sources (
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 user_id BIGINT NOT NULL REFERENCES studio_users(id),
 name TEXT NOT NULL, url TEXT NOT NULL, kind TEXT NOT NULL REFERENCES studio_types(name),
 interval_minutes INTEGER NOT NULL CHECK(interval_minutes BETWEEN 15 AND 10080),
 enabled BOOLEAN NOT NULL DEFAULT true, next_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 claim_token TEXT, claimed_at TIMESTAMPTZ, generation INTEGER NOT NULL DEFAULT 1,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(), UNIQUE(user_id,url,kind)
);
CREATE TABLE IF NOT EXISTS studio_source_runs (
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 source_id BIGINT NOT NULL REFERENCES studio_sources(id),
 import_id TEXT REFERENCES studio_imports(id) ON DELETE SET NULL,
 status TEXT NOT NULL CHECK(status IN ('preview','unchanged','error','cancelled')),
 note TEXT NOT NULL DEFAULT '', created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS studio_sources_due ON studio_sources(next_at) WHERE enabled;
INSERT INTO studio_migrations(version) VALUES(8) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS studio_source_seen (
 source_id BIGINT NOT NULL REFERENCES studio_sources(id),
 identity TEXT NOT NULL, import_id TEXT NOT NULL REFERENCES studio_imports(id) ON DELETE CASCADE,
 PRIMARY KEY(source_id,identity)
);

CREATE INDEX IF NOT EXISTS studio_source_runs_history ON studio_source_runs(source_id,id DESC);
CREATE INDEX IF NOT EXISTS studio_source_seen_import ON studio_source_seen(import_id);
