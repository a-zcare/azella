CREATE TABLE IF NOT EXISTS studio_transfers(
 token TEXT PRIMARY KEY,user_id BIGINT NOT NULL REFERENCES studio_users(id),
 source JSONB NOT NULL,target JSONB NOT NULL,operation TEXT NOT NULL CHECK(operation IN ('copy','move')),
 snapshots JSONB NOT NULL,status TEXT NOT NULL CHECK(status IN ('preview','pending_review','approved','rejected','partial','completed')),
 reviewed_by BIGINT REFERENCES studio_users(id),results JSONB NOT NULL DEFAULT '[]',created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS studio_transfers_actor ON studio_transfers(user_id,created_at DESC);
CREATE TABLE IF NOT EXISTS studio_transfer_receipts(receipt TEXT PRIMARY KEY,item_id BIGINT NOT NULL REFERENCES studio_items(id),provenance JSONB NOT NULL);
INSERT INTO studio_migrations(version) VALUES(13) ON CONFLICT DO NOTHING;
CREATE INDEX IF NOT EXISTS studio_full_library_search ON studio_items USING gin(to_tsvector('simple',title || ' ' || description || ' ' || attributes::text));
