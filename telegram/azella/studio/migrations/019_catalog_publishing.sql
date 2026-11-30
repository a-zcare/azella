-- One shared catalog outbox. Installing this migration sends nothing.
CREATE TABLE IF NOT EXISTS studio_catalog_publish_settings(
 singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK(singleton),
 destination BIGINT NOT NULL DEFAULT 0 UNIQUE CHECK(destination<=0),
 enabled BOOLEAN NOT NULL DEFAULT false,paused BOOLEAN NOT NULL DEFAULT true,
 interval_seconds INTEGER NOT NULL DEFAULT 3 CHECK(interval_seconds BETWEEN 2 AND 60),
 next_send_at TIMESTAMPTZ NOT NULL DEFAULT now());
INSERT INTO studio_catalog_publish_settings(singleton) VALUES(true) ON CONFLICT DO NOTHING;
CREATE OR REPLACE FUNCTION studio_catalog_destination() RETURNS BIGINT LANGUAGE sql STABLE AS $$
 SELECT destination FROM studio_catalog_publish_settings WHERE singleton
$$;
CREATE TABLE IF NOT EXISTS studio_catalog_publish_policy(
 category TEXT PRIMARY KEY REFERENCES studio_types(name),auto_enabled BOOLEAN NOT NULL DEFAULT false,
 topic_id BIGINT CHECK(topic_id>0 AND topic_id<2147483648));
INSERT INTO studio_catalog_publish_policy(category,topic_id)
 SELECT name,NULL FROM studio_types
 ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS studio_catalog_publications(
 item_id BIGINT PRIMARY KEY REFERENCES studio_items(id),
 destination BIGINT NOT NULL DEFAULT studio_catalog_destination() CHECK(destination<0) REFERENCES studio_catalog_publish_settings(destination),
 topic_id BIGINT NOT NULL CHECK(topic_id>0),revision INTEGER NOT NULL DEFAULT 0,
 messages JSONB NOT NULL DEFAULT '[]',updated_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS studio_catalog_outbox(
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,item_id BIGINT NOT NULL REFERENCES studio_items(id),
 revision INTEGER NOT NULL,actor_id BIGINT REFERENCES studio_users(id),
 destination BIGINT NOT NULL DEFAULT studio_catalog_destination() CHECK(destination<0) REFERENCES studio_catalog_publish_settings(destination),
 status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','sending','sent','failed','uncertain','stale','cancelled')),
 origin TEXT NOT NULL DEFAULT 'auto',attempts INTEGER NOT NULL DEFAULT 0,
 next_at TIMESTAMPTZ NOT NULL DEFAULT now(),created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),error TEXT,progress JSONB NOT NULL DEFAULT '[]',
 inflight JSONB,plan JSONB,UNIQUE(item_id,revision));
CREATE INDEX IF NOT EXISTS studio_catalog_outbox_due ON studio_catalog_outbox(next_at,id) WHERE status='queued';
CREATE TABLE IF NOT EXISTS studio_catalog_messages(
 destination BIGINT NOT NULL DEFAULT studio_catalog_destination() CHECK(destination<0) REFERENCES studio_catalog_publish_settings(destination),
 message_id BIGINT NOT NULL CHECK(message_id>0),item_id BIGINT NOT NULL REFERENCES studio_items(id),
 position INTEGER NOT NULL CHECK(position>=0),kind TEXT NOT NULL CHECK(kind IN ('text','photo')),
 revision INTEGER NOT NULL,PRIMARY KEY(destination,message_id),UNIQUE(item_id,position));
CREATE TABLE IF NOT EXISTS studio_catalog_publish_log(
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,job_id BIGINT REFERENCES studio_catalog_outbox(id),
 actor_id BIGINT REFERENCES studio_users(id),action TEXT NOT NULL,details JSONB NOT NULL DEFAULT '{}',
 created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS studio_catalog_publish_previews(
 token TEXT PRIMARY KEY,actor_id BIGINT NOT NULL REFERENCES studio_users(id),rows JSONB NOT NULL,
 mode TEXT NOT NULL,used BOOLEAN NOT NULL DEFAULT false,
 expires_at TIMESTAMPTZ NOT NULL DEFAULT now()+interval '5 minutes');
CREATE OR REPLACE FUNCTION studio_catalog_outbox_approval() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 -- Only a new approval transition creates work; touching an old approved row
 -- after enabling a policy is not an implicit historical backfill.
 IF TG_OP='UPDATE' AND OLD.lifecycle IN ('approved','published')
 AND OLD.review_revision IS NOT DISTINCT FROM NEW.review_revision
 AND OLD.revision=NEW.revision THEN RETURN NEW; END IF;
 IF NEW.lifecycle IN ('approved','published') AND NEW.review_revision=NEW.revision AND NEW.reviewed_by IS NOT NULL
 AND NOT NEW.archived AND NEW.trashed_at IS NULL
 AND studio_catalog_destination()<0
 AND EXISTS(SELECT 1 FROM studio_catalog_publish_policy p WHERE p.category=NEW.kind AND p.auto_enabled) THEN
  INSERT INTO studio_catalog_outbox(item_id,revision,actor_id)
   VALUES(NEW.id,NEW.revision,NEW.reviewed_by) ON CONFLICT(item_id,revision) DO NOTHING;
 END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS studio_catalog_outbox_approval ON studio_items;
CREATE TRIGGER studio_catalog_outbox_approval AFTER INSERT OR UPDATE ON studio_items
 FOR EACH ROW EXECUTE FUNCTION studio_catalog_outbox_approval();
-- A changed image is reviewed content too. Only publishing-managed approved
-- records are affected; installation does not touch existing records or media.
CREATE OR REPLACE FUNCTION studio_catalog_media_review() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE ident BIGINT;
BEGIN
 IF TG_OP='UPDATE' AND (NEW.item_id,NEW.media_id) IS NOT DISTINCT FROM (OLD.item_id,OLD.media_id) THEN RETURN NULL; END IF;
 FOR ident IN SELECT DISTINCT v FROM unnest(CASE TG_OP WHEN 'DELETE' THEN ARRAY[OLD.item_id]
     WHEN 'INSERT' THEN ARRAY[NEW.item_id] ELSE ARRAY[OLD.item_id,NEW.item_id] END) u(v) ORDER BY v LOOP
 UPDATE studio_items i SET revision=revision+1
 WHERE i.id=ident AND i.lifecycle IN ('approved','published')
 AND (EXISTS(SELECT 1 FROM studio_catalog_outbox q WHERE q.item_id=i.id)
      OR EXISTS(SELECT 1 FROM studio_catalog_publications p WHERE p.item_id=i.id)
      OR EXISTS(SELECT 1 FROM studio_catalog_publish_policy p WHERE p.category=i.kind AND p.auto_enabled));
 END LOOP;
 RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS studio_catalog_media_review ON studio_item_media;
CREATE TRIGGER studio_catalog_media_review AFTER INSERT OR DELETE OR UPDATE ON studio_item_media
 FOR EACH ROW EXECUTE FUNCTION studio_catalog_media_review();
INSERT INTO studio_migrations(version) VALUES(19) ON CONFLICT DO NOTHING;
