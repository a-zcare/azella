-- Search candidate-side aliases without a full-library pair comparison.
-- A hint never establishes identity and this migration changes no records/jobs.
-- Capture the installation schema: pg_restore builds indexes with an empty
-- search_path, so the nested key function must remain resolvable there.
CREATE OR REPLACE FUNCTION studio_alias_keys(attrs JSONB) RETURNS TEXT[]
LANGUAGE sql IMMUTABLE PARALLEL SAFE SET search_path FROM CURRENT AS $$
 SELECT coalesce(array_agg(DISTINCT studio_match_key(value)),ARRAY[]::text[])
 FROM jsonb_array_elements_text(CASE WHEN jsonb_typeof(attrs->'alternative_titles')='array'
   THEN attrs->'alternative_titles' ELSE '[]'::jsonb END) AS aliases(value)
 WHERE btrim(value)<>''
$$;
CREATE INDEX IF NOT EXISTS studio_match_aliases ON studio_items USING gin(studio_alias_keys(attributes));
INSERT INTO studio_migrations(version) VALUES(25) ON CONFLICT DO NOTHING;
