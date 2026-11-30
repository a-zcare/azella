-- Additive: retain legacy media ownership, files, cards and personal references.
CREATE TABLE IF NOT EXISTS studio_item_media (
 item_id BIGINT NOT NULL REFERENCES studio_items(id) ON DELETE CASCADE,
 media_id BIGINT NOT NULL REFERENCES studio_media(id) ON DELETE CASCADE,
 PRIMARY KEY(item_id,media_id)
);
INSERT INTO studio_item_media(item_id,media_id)
 SELECT item_id,id FROM studio_media WHERE item_id IS NOT NULL
 ON CONFLICT DO NOTHING;
CREATE INDEX IF NOT EXISTS studio_item_media_media ON studio_item_media(media_id);
CREATE TABLE IF NOT EXISTS studio_cover_settings (
 id INTEGER PRIMARY KEY CHECK(id=1), enabled BOOLEAN NOT NULL DEFAULT false,
 user_id BIGINT REFERENCES studio_users(id), updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO studio_cover_settings(id) VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS studio_cover_jobs (
 item_id BIGINT PRIMARY KEY REFERENCES studio_items(id) ON DELETE CASCADE,
 revision INTEGER NOT NULL,
 status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','processing','added','unmatched','needs_info','needs_setup','error','stale','skipped')),
 attempts INTEGER NOT NULL DEFAULT 0,
 next_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 note TEXT NOT NULL DEFAULT '', updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS studio_cover_jobs_due ON studio_cover_jobs(status,next_at);
INSERT INTO studio_migrations(version) VALUES(7) ON CONFLICT DO NOTHING;
