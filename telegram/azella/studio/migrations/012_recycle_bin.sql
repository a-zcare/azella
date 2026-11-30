-- Additive, non-destructive recycle bin; archive remains a separate state.
ALTER TABLE studio_items ADD COLUMN IF NOT EXISTS trashed_at TIMESTAMPTZ;
ALTER TABLE studio_items ADD COLUMN IF NOT EXISTS trash_previous_archived BOOLEAN;
ALTER TABLE studio_categories ADD COLUMN IF NOT EXISTS trashed_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS studio_items_trash ON studio_items(trashed_at) WHERE trashed_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS studio_categories_trash ON studio_categories(trashed_at) WHERE trashed_at IS NOT NULL;
CREATE OR REPLACE FUNCTION studio_protect_trashed_item() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF OLD.trashed_at IS NOT NULL AND NEW.trashed_at IS NOT NULL AND
    (to_jsonb(OLD)-'updated_at') IS DISTINCT FROM (to_jsonb(NEW)-'updated_at') THEN
  RAISE EXCEPTION 'Restore this record from the recycle bin before editing' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS studio_trashed_item_guard ON studio_items;
CREATE TRIGGER studio_trashed_item_guard BEFORE UPDATE ON studio_items
 FOR EACH ROW EXECUTE FUNCTION studio_protect_trashed_item();
CREATE OR REPLACE FUNCTION studio_prevent_trashed_publication() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.item_id IS NOT NULL AND NEW.status IN ('draft','approved','scheduled','sending') THEN
  PERFORM 1 FROM studio_items WHERE id=NEW.item_id FOR SHARE;
  IF EXISTS(SELECT 1 FROM studio_items WHERE id=NEW.item_id AND trashed_at IS NOT NULL) THEN
   RAISE EXCEPTION 'A recycled record cannot be published' USING ERRCODE='23514';
  END IF;
 END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS studio_trashed_publication_guard ON studio_posts;
CREATE TRIGGER studio_trashed_publication_guard BEFORE INSERT OR UPDATE ON studio_posts
 FOR EACH ROW EXECUTE FUNCTION studio_prevent_trashed_publication();
CREATE OR REPLACE FUNCTION studio_protect_recycled_category() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.trashed_at IS NULL AND NEW.parent_id IS NOT NULL THEN
  PERFORM 1 FROM studio_categories WHERE id=NEW.parent_id FOR SHARE;
  IF EXISTS(SELECT 1 FROM studio_categories WHERE id=NEW.parent_id AND trashed_at IS NOT NULL) THEN
   RAISE EXCEPTION 'Restore the parent category first' USING ERRCODE='23514';
  END IF;
 END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS studio_recycled_category_guard ON studio_categories;
CREATE TRIGGER studio_recycled_category_guard BEFORE INSERT OR UPDATE ON studio_categories
 FOR EACH ROW EXECUTE FUNCTION studio_protect_recycled_category();
INSERT INTO studio_migrations(version) VALUES(12) ON CONFLICT DO NOTHING;
