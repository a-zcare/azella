CREATE TABLE IF NOT EXISTS studio_library_profiles (
 id UUID PRIMARY KEY, library_key TEXT NOT NULL UNIQUE, selector JSONB NOT NULL,
 owner_id BIGINT REFERENCES studio_users(id) ON DELETE SET NULL,
 name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
 visibility TEXT NOT NULL DEFAULT 'private' CHECK(visibility IN ('private','shared','discoverable')),
 categories JSONB NOT NULL DEFAULT '[]', cover_media_id BIGINT REFERENCES studio_media(id) ON DELETE SET NULL,
 revision INTEGER NOT NULL DEFAULT 1,created_at TIMESTAMPTZ NOT NULL DEFAULT now(),updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE studio_collections ADD COLUMN IF NOT EXISTS description TEXT NOT NULL DEFAULT '';
ALTER TABLE studio_collections ADD COLUMN IF NOT EXISTS library JSONB NOT NULL DEFAULT '{"kind":"global"}';
ALTER TABLE studio_collections ADD COLUMN IF NOT EXISTS library_key TEXT NOT NULL DEFAULT 'global';
ALTER TABLE studio_collections ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'manual';
ALTER TABLE studio_collections ADD COLUMN IF NOT EXISTS filters JSONB NOT NULL DEFAULT '{}';
ALTER TABLE studio_collections ADD COLUMN IF NOT EXISTS sort TEXT NOT NULL DEFAULT 'title';
ALTER TABLE studio_collections ADD COLUMN IF NOT EXISTS parent_id BIGINT REFERENCES studio_collections(id);
ALTER TABLE studio_collections ADD COLUMN IF NOT EXISTS visibility TEXT NOT NULL DEFAULT 'private';
ALTER TABLE studio_collections ADD COLUMN IF NOT EXISTS revision INTEGER NOT NULL DEFAULT 1;
ALTER TABLE studio_collections ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT now();
ALTER TABLE studio_collections ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now();
ALTER TABLE studio_collection_items ADD COLUMN IF NOT EXISTS position INTEGER NOT NULL DEFAULT 0;
ALTER TABLE studio_collection_items ADD COLUMN IF NOT EXISTS pinned BOOLEAN NOT NULL DEFAULT false;
CREATE TABLE IF NOT EXISTS studio_collection_members (
 collection_id BIGINT REFERENCES studio_collections(id) ON DELETE CASCADE,
 user_id BIGINT REFERENCES studio_users(id) ON DELETE CASCADE,
 role TEXT NOT NULL CHECK(role IN ('viewer','editor')), PRIMARY KEY(collection_id,user_id)
);
CREATE TABLE IF NOT EXISTS studio_collection_refs (
 collection_id BIGINT REFERENCES studio_collections(id) ON DELETE CASCADE,
 library_key TEXT NOT NULL, record_id BIGINT NOT NULL, position INTEGER NOT NULL DEFAULT 0,pinned BOOLEAN NOT NULL DEFAULT false,
 PRIMARY KEY(collection_id,library_key,record_id)
);
CREATE TABLE IF NOT EXISTS studio_record_personal (
 telegram_id BIGINT NOT NULL,library_key TEXT NOT NULL,record_id BIGINT NOT NULL,
 document JSONB NOT NULL DEFAULT '{}',revision INTEGER NOT NULL DEFAULT 1,
 viewed_at TIMESTAMPTZ,updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 PRIMARY KEY(telegram_id,library_key,record_id)
);
CREATE TABLE IF NOT EXISTS studio_saved_searches (
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,user_id BIGINT REFERENCES studio_users(id) ON DELETE CASCADE,
 name TEXT NOT NULL,query JSONB NOT NULL,revision INTEGER NOT NULL DEFAULT 1,
 UNIQUE(user_id,name)
);
CREATE TABLE IF NOT EXISTS studio_search_history (
 user_id BIGINT REFERENCES studio_users(id) ON DELETE CASCADE,query TEXT NOT NULL,updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 PRIMARY KEY(user_id,query)
);
CREATE INDEX IF NOT EXISTS studio_full_catalog_search ON studio_items USING gin(to_tsvector('simple',title || ' ' || description || ' ' || attributes::text));
CREATE INDEX IF NOT EXISTS studio_personal_recent ON studio_record_personal(telegram_id,viewed_at DESC);
INSERT INTO studio_migrations(version) VALUES(21) ON CONFLICT DO NOTHING;
