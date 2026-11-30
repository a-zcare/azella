CREATE TABLE IF NOT EXISTS studio_recommendations(actor TEXT NOT NULL,item_id BIGINT NOT NULL REFERENCES studio_items(id),recommended_at TIMESTAMPTZ NOT NULL DEFAULT now(),PRIMARY KEY(actor,item_id));
INSERT INTO studio_migrations(version) VALUES(5) ON CONFLICT DO NOTHING;
