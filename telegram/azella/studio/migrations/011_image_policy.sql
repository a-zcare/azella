-- Additive image-reference guard. Existing records and files are retained.
CREATE OR REPLACE FUNCTION studio_limit_item_images() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE image_count INTEGER;
BEGIN
 IF NOT EXISTS(SELECT 1 FROM studio_media WHERE id=NEW.media_id
               AND mime IN ('image/jpeg','image/png','image/webp')) THEN
  RETURN NEW;
 END IF;
 -- Serialize concurrent links for the same record, including worker imports.
 PERFORM 1 FROM studio_items WHERE id=NEW.item_id FOR UPDATE;
 IF EXISTS(SELECT 1 FROM studio_item_media WHERE item_id=NEW.item_id AND media_id=NEW.media_id) THEN
  RETURN NEW;
 END IF;
 SELECT count(*) INTO image_count FROM studio_item_media im JOIN studio_media m ON m.id=im.media_id
  WHERE im.item_id=NEW.item_id AND m.mime IN ('image/jpeg','image/png','image/webp');
 IF TG_OP='UPDATE' AND OLD.item_id=NEW.item_id THEN
  IF EXISTS(SELECT 1 FROM studio_media WHERE id=OLD.media_id
            AND mime IN ('image/jpeg','image/png','image/webp')) THEN
   image_count=image_count-1;
  END IF;
 END IF;
 IF image_count>=5 THEN
  RAISE EXCEPTION 'A record supports at most five images' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS studio_item_image_limit ON studio_item_media;
CREATE TRIGGER studio_item_image_limit BEFORE INSERT OR UPDATE OF item_id,media_id ON studio_item_media
 FOR EACH ROW EXECUTE FUNCTION studio_limit_item_images();
INSERT INTO studio_migrations(version) VALUES(11) ON CONFLICT DO NOTHING;
