"""Fixed SQL predicates for public facts in the shared Studio catalog."""
VISIBLE_POST="""(p.item_id IS NULL OR EXISTS(SELECT 1 FROM studio_items i WHERE i.id=p.item_id AND i.trashed_at IS NULL AND NOT i.archived AND i.lifecycle IN ('approved','published')))"""
# Build the readable ID set once rather than scanning every item for every asset.
# Legacy direct item links and independently published post assets remain supported.
MEDIA_VISIBLE="""m.id IN (
 SELECT im.media_id FROM studio_item_media im JOIN studio_items i ON i.id=im.item_id
 WHERE i.trashed_at IS NULL AND NOT i.archived AND i.lifecycle IN ('approved','published')
 UNION
 SELECT legacy.id FROM studio_media legacy JOIN studio_items i ON i.id=legacy.item_id
 WHERE i.trashed_at IS NULL AND NOT i.archived AND i.lifecycle IN ('approved','published')
 UNION
 SELECT p.media_id FROM studio_posts p WHERE p.status='sent' AND p.media_id IS NOT NULL
 AND (p.item_id IS NULL OR EXISTS(SELECT 1 FROM studio_items i WHERE i.id=p.item_id AND i.trashed_at IS NULL AND NOT i.archived AND i.lifecycle IN ('approved','published')))
 UNION
 SELECT pm.media_id FROM studio_post_media pm JOIN studio_posts p ON p.id=pm.post_id
 WHERE p.status='sent' AND (p.item_id IS NULL OR EXISTS(SELECT 1 FROM studio_items i WHERE i.id=p.item_id AND i.trashed_at IS NULL AND NOT i.archived AND i.lifecycle IN ('approved','published'))))"""
