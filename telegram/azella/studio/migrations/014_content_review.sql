-- Additive lifecycle and bounded, explicit source-link diagnostics.
ALTER TABLE studio_items ADD COLUMN IF NOT EXISTS lifecycle TEXT NOT NULL DEFAULT 'draft'
 CHECK(lifecycle IN ('draft','pending_review','approved','published','archived'));
ALTER TABLE studio_items ADD COLUMN IF NOT EXISTS review_revision INTEGER;
ALTER TABLE studio_items ADD COLUMN IF NOT EXISTS reviewed_by BIGINT REFERENCES studio_users(id);
ALTER TABLE studio_posts ADD COLUMN IF NOT EXISTS item_revision INTEGER;
CREATE INDEX IF NOT EXISTS studio_items_lifecycle ON studio_items(lifecycle,id) WHERE trashed_at IS NULL;
CREATE TABLE IF NOT EXISTS studio_content_reviews(
 id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,item_id BIGINT REFERENCES studio_items(id),
 revision INTEGER NOT NULL,user_id BIGINT REFERENCES studio_users(id),action TEXT NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS studio_link_checks(
 id TEXT PRIMARY KEY,user_id BIGINT NOT NULL REFERENCES studio_users(id),
 item_id BIGINT NOT NULL REFERENCES studio_items(id),revision INTEGER NOT NULL,urls JSONB NOT NULL,
 status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','processing','done','cancelled')),
 attempts INTEGER NOT NULL DEFAULT 0,result JSONB NOT NULL DEFAULT '[]',
 claimed_at TIMESTAMPTZ,next_at TIMESTAMPTZ NOT NULL DEFAULT now(),created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS studio_link_checks_due ON studio_link_checks(next_at) WHERE status IN ('queued','processing');
CREATE OR REPLACE FUNCTION studio_lifecycle_edit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.archived THEN NEW.lifecycle='archived';
 ELSIF OLD.archived AND NOT NEW.archived THEN NEW.lifecycle='draft';NEW.review_revision=NULL;NEW.reviewed_by=NULL;
 ELSIF NEW.revision<>OLD.revision OR (NEW.title,NEW.kind,NEW.description,NEW.attributes,NEW.sources) IS DISTINCT FROM
       (OLD.title,OLD.kind,OLD.description,OLD.attributes,OLD.sources) THEN
   NEW.lifecycle='draft';NEW.review_revision=NULL;NEW.reviewed_by=NULL;
 END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS studio_lifecycle_edit_guard ON studio_items;
CREATE TRIGGER studio_lifecycle_edit_guard BEFORE UPDATE ON studio_items FOR EACH ROW EXECUTE FUNCTION studio_lifecycle_edit();
CREATE OR REPLACE FUNCTION studio_post_review_revision() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE item studio_items%ROWTYPE;
BEGIN
 IF NEW.item_id IS NULL THEN RETURN NEW;END IF;
 SELECT * INTO item FROM studio_items WHERE id=NEW.item_id FOR UPDATE;
 IF TG_OP='INSERT' THEN NEW.item_revision=item.revision;
 ELSIF NEW.status='approved' AND OLD.status='draft' THEN
   NEW.item_revision=item.revision;
   UPDATE studio_items SET lifecycle='approved',review_revision=revision,reviewed_by=NEW.approved_by WHERE id=NEW.item_id;
 ELSIF NEW.status IN ('scheduled','sending') AND (NEW.item_revision IS DISTINCT FROM item.revision OR item.lifecycle NOT IN ('approved','published') OR item.archived) THEN
   RAISE EXCEPTION 'Content changed after publication review; create and approve a new draft' USING ERRCODE='23514';
 ELSIF NEW.status='sent' AND NEW.remote_id IS NOT NULL AND NEW.item_revision=item.revision AND item.trashed_at IS NULL AND NOT item.archived THEN
   UPDATE studio_items SET lifecycle='published' WHERE id=NEW.item_id;
 END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS studio_post_review_revision_guard ON studio_posts;
CREATE TRIGGER studio_post_review_revision_guard BEFORE INSERT OR UPDATE ON studio_posts FOR EACH ROW EXECUTE FUNCTION studio_post_review_revision();
INSERT INTO studio_migrations(version) VALUES(14) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS studio_library_audits(
 user_id BIGINT NOT NULL REFERENCES studio_users(id),selector TEXT NOT NULL,report JSONB NOT NULL,
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),PRIMARY KEY(user_id,selector));
CREATE TABLE IF NOT EXISTS studio_library_repairs(
 token TEXT PRIMARY KEY,user_id BIGINT NOT NULL REFERENCES studio_users(id),selector JSONB NOT NULL,
 actions JSONB NOT NULL,status TEXT NOT NULL DEFAULT 'preview',created_at TIMESTAMPTZ NOT NULL DEFAULT now());
ALTER TABLE studio_sources ADD COLUMN IF NOT EXISTS target JSONB NOT NULL DEFAULT '{"kind":"global"}';
ALTER TABLE studio_sources ADD COLUMN IF NOT EXISTS duplicate_policy TEXT NOT NULL DEFAULT 'skip' CHECK(duplicate_policy IN ('skip','review'));
ALTER TABLE studio_sources ADD COLUMN IF NOT EXISTS moderation BOOLEAN NOT NULL DEFAULT true;
ALTER TABLE studio_sources ADD COLUMN IF NOT EXISTS metadata_enrichment BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE studio_sources ADD COLUMN IF NOT EXISTS error_policy TEXT NOT NULL DEFAULT 'retry' CHECK(error_policy IN ('retry','pause'));
ALTER TABLE studio_sources ADD COLUMN IF NOT EXISTS policy_configured BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE studio_source_runs ADD COLUMN IF NOT EXISTS transfer_tokens JSONB NOT NULL DEFAULT '[]';
