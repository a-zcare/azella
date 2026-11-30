-- Publication copy is independent of complete catalog records. No backfill/send.
CREATE TABLE IF NOT EXISTS studio_catalog_caption_overrides(
 item_id BIGINT PRIMARY KEY REFERENCES studio_items(id),body TEXT NOT NULL,
 hashtags JSONB,revision INTEGER NOT NULL DEFAULT 1,source_revision INTEGER NOT NULL,
 reviewed_by BIGINT NOT NULL REFERENCES studio_users(id),reviewed_at TIMESTAMPTZ NOT NULL DEFAULT now());
ALTER TABLE studio_catalog_publish_policy ADD COLUMN IF NOT EXISTS caption_policy JSONB NOT NULL DEFAULT '{}';
CREATE TABLE IF NOT EXISTS studio_catalog_route_verification(
 singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK(singleton),
 destination BIGINT NOT NULL CHECK(destination<0) REFERENCES studio_catalog_publish_settings(destination),
 chat_type TEXT NOT NULL CHECK(chat_type='supergroup'),is_forum BOOLEAN NOT NULL CHECK(is_forum),
 verified_by BIGINT NOT NULL REFERENCES studio_users(id),evidence TEXT NOT NULL,
 verified_at TIMESTAMPTZ NOT NULL DEFAULT now());
INSERT INTO studio_migrations(version) VALUES(24) ON CONFLICT DO NOTHING;

CREATE INDEX IF NOT EXISTS studio_item_isbn_match ON studio_items ((regexp_replace(upper(attributes->>'isbn'),'[^0-9X]','','g'))) WHERE NOT archived AND trashed_at IS NULL;
