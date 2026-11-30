CREATE TABLE IF NOT EXISTS studio_migrations(version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS studio_types(name TEXT PRIMARY KEY, fields JSONB NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS studio_items(
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 kind TEXT NOT NULL REFERENCES studio_types(name), title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
 attributes JSONB NOT NULL DEFAULT '{}', sources JSONB NOT NULL DEFAULT '[]',
 identity TEXT NOT NULL UNIQUE, legacy_id BIGINT UNIQUE,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS studio_attributes ON studio_items USING gin(attributes);
CREATE INDEX IF NOT EXISTS studio_title_search ON studio_items USING gin(to_tsvector('simple', title || ' ' || description));
CREATE TABLE IF NOT EXISTS studio_categories(id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 name TEXT NOT NULL UNIQUE, parent_id BIGINT REFERENCES studio_categories(id));
CREATE TABLE IF NOT EXISTS studio_item_categories(item_id BIGINT REFERENCES studio_items(id) ON DELETE CASCADE,
 category_id BIGINT REFERENCES studio_categories(id), PRIMARY KEY(item_id, category_id));
CREATE TABLE IF NOT EXISTS studio_tags(id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS studio_item_tags(item_id BIGINT REFERENCES studio_items(id) ON DELETE CASCADE,
 tag_id BIGINT REFERENCES studio_tags(id), PRIMARY KEY(item_id, tag_id));
CREATE TABLE IF NOT EXISTS studio_relations(source_id BIGINT REFERENCES studio_items(id) ON DELETE CASCADE,
 target_id BIGINT REFERENCES studio_items(id) ON DELETE CASCADE, relation TEXT NOT NULL,
 PRIMARY KEY(source_id, target_id, relation), CHECK(source_id != target_id));
CREATE TABLE IF NOT EXISTS studio_media(id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 digest TEXT NOT NULL UNIQUE, filename TEXT NOT NULL, mime TEXT NOT NULL, size BIGINT NOT NULL,
 attribution TEXT NOT NULL DEFAULT '', license TEXT NOT NULL DEFAULT '', source_url TEXT NOT NULL DEFAULT '',
 item_id BIGINT REFERENCES studio_items(id), created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS studio_users(id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 username TEXT NOT NULL UNIQUE, password TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','editor','viewer')));
CREATE TABLE IF NOT EXISTS studio_sessions(token TEXT PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES studio_users(id),
 csrf TEXT NOT NULL, expires_at TIMESTAMPTZ NOT NULL);
CREATE TABLE IF NOT EXISTS studio_imports(id TEXT PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES studio_users(id),
 rows JSONB NOT NULL, report JSONB NOT NULL, status TEXT NOT NULL DEFAULT 'preview',
 created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS studio_posts(id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 item_id BIGINT REFERENCES studio_items(id), body TEXT NOT NULL, channel TEXT NOT NULL CHECK(channel IN ('telegram','facebook')),
 destination TEXT NOT NULL, thread_id BIGINT, status TEXT NOT NULL DEFAULT 'draft'
 CHECK(status IN ('draft','approved','scheduled','sending','sent','failed','uncertain','cancelled')),
 scheduled_at TIMESTAMPTZ, created_by BIGINT REFERENCES studio_users(id), approved_by BIGINT REFERENCES studio_users(id),
 attempts INTEGER NOT NULL DEFAULT 0, remote_id TEXT, error TEXT, dedupe TEXT NOT NULL UNIQUE,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS studio_audit(id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 user_id BIGINT REFERENCES studio_users(id), action TEXT NOT NULL, details JSONB NOT NULL DEFAULT '{}',
 created_at TIMESTAMPTZ NOT NULL DEFAULT now());
INSERT INTO studio_migrations(version) VALUES(1) ON CONFLICT DO NOTHING;
