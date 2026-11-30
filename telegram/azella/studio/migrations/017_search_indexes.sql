-- Match the unified-search expression; the old title-only index is retained.
CREATE INDEX IF NOT EXISTS studio_accessible_content_search ON studio_items USING gin(to_tsvector('simple',title || ' ' || description || ' ' || attributes::text)) WHERE trashed_at IS NULL AND NOT archived;
CREATE INDEX IF NOT EXISTS studio_accessible_content_title ON studio_items(lower(title),id) WHERE trashed_at IS NULL AND NOT archived;
INSERT INTO studio_migrations(version) VALUES(17) ON CONFLICT DO NOTHING;
