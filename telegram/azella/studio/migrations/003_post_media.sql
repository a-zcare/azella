ALTER TABLE studio_posts ADD COLUMN IF NOT EXISTS media_id BIGINT REFERENCES studio_media(id);
INSERT INTO studio_migrations(version) VALUES(3) ON CONFLICT DO NOTHING;
