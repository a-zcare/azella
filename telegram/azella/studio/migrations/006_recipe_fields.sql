UPDATE studio_types SET fields=fields||'["dietary"]'::jsonb WHERE name='recipe' AND NOT (fields ? 'dietary');
INSERT INTO studio_migrations(version) VALUES(6) ON CONFLICT DO NOTHING;
