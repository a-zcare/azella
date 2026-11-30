-- Tombstones intentionally have no item FK: deletion must not erase the guard.
CREATE TABLE IF NOT EXISTS studio_sync_tombstones (
 source TEXT NOT NULL, sqlite_id BIGINT NOT NULL, item_id BIGINT,
 identity TEXT, reason TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 PRIMARY KEY(source,sqlite_id)
);
CREATE TABLE IF NOT EXISTS studio_deleted_identities (
 identity TEXT PRIMARY KEY, item_id BIGINT, legacy_id BIGINT, kind TEXT NOT NULL,
 title TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE OR REPLACE FUNCTION studio_remember_deleted_item() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 INSERT INTO studio_deleted_identities(identity,item_id,legacy_id,kind,title)
 VALUES(OLD.identity,OLD.id,OLD.legacy_id,OLD.kind,OLD.title) ON CONFLICT(identity) DO NOTHING;
 INSERT INTO studio_sync_tombstones(source,sqlite_id,item_id,identity,reason)
 SELECT source,sqlite_id,OLD.id,OLD.identity,'studio_deleted' FROM studio_sync_links WHERE item_id=OLD.id
 ON CONFLICT(source,sqlite_id) DO NOTHING;
 RETURN OLD;
END $$;
DROP TRIGGER IF EXISTS studio_remember_deleted_item ON studio_items;
CREATE TRIGGER studio_remember_deleted_item BEFORE DELETE ON studio_items
 FOR EACH ROW EXECUTE FUNCTION studio_remember_deleted_item();
INSERT INTO studio_migrations(version) VALUES(20) ON CONFLICT DO NOTHING;
ALTER TABLE studio_items ADD COLUMN IF NOT EXISTS primary_media_id BIGINT REFERENCES studio_media(id) ON DELETE SET NULL;
