-- Preserve cards already exposed through the legacy bridge on first upgrade.
-- Unlinked Studio-only drafts and explicit review decisions remain private.
DO $$
BEGIN
 IF NOT EXISTS(SELECT 1 FROM studio_migrations WHERE version=18) THEN
  UPDATE studio_items i SET lifecycle='approved',review_revision=i.revision
  WHERE i.lifecycle='draft' AND NOT i.archived AND i.trashed_at IS NULL
   AND (i.legacy_id IS NOT NULL OR EXISTS(SELECT 1 FROM studio_sync_links l WHERE l.item_id=i.id))
   AND NOT EXISTS(SELECT 1 FROM studio_content_reviews r WHERE r.item_id=i.id);
  INSERT INTO studio_migrations(version) VALUES(18);
 END IF;
END $$;
