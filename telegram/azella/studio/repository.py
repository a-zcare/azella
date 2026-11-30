"""PostgreSQL transactions, normalized taxonomy, durable publication queue."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import re
from pathlib import Path
import secrets

from azella.studio.auth import digest, password_hash
from azella.studio.domain import TYPES, normalized, slug, text, validate_item
from azella.studio.accounts import Accounts
from azella.studio.editorial import Editorial


class Repository(Accounts,Editorial):
    def __init__(self, dsn):
        if not dsn:
            raise ValueError('Set STUDIO_DATABASE_URL')
        self.dsn = dsn

    @contextmanager
    def connection(self):
        import psycopg
        from psycopg.rows import dict_row
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=5) as db:
            db.execute("SET statement_timeout='15s'")
            yield db

    def migrate(self):
        with self.connection() as db:
            db.execute('SELECT pg_advisory_xact_lock(1891700123)')
            for migration in sorted(Path(__file__).with_name('migrations').glob('*.sql')):
                db.execute(migration.read_text())
            from azella.catalog_publishing import configured_destination
            destination = configured_destination()
            if destination:
                db.execute('UPDATE studio_catalog_publish_settings SET destination=%s WHERE destination=0', (destination,))
                pinned = db.execute('SELECT destination FROM studio_catalog_publish_settings').fetchone()['destination']
                if pinned != destination:
                    raise ValueError('Catalog destination differs from the destination pinned to this database')
            for kind, fields in TYPES.items():
                db.execute('INSERT INTO studio_types(name,fields) VALUES(%s,%s::jsonb) ON CONFLICT DO NOTHING', (kind, json.dumps(fields)))
            from azella.studio.catalog_upgrade import upgrade
            upgrade(db)

    def query(self, sql, params=()):
        with self.connection() as db:
            return db.execute(sql, params).fetchall()

    def audit(self, db, user, action, details=None):
        db.execute('INSERT INTO studio_audit(user_id,action,details) VALUES(%s,%s,%s::jsonb)',
                   (user, action, json.dumps(details or {})))

    def create_user(self, username, password, role='admin', group_scopes=None):
        if role not in ('admin','group_admin','editor','viewer'):
            raise ValueError('Invalid role')
        from azella.studio.accounts import scopes
        groups=scopes(group_scopes or [])
        if role=='group_admin' and not groups:raise ValueError('Назначь хотя бы одну группу')
        with self.connection() as db:
            return db.execute('INSERT INTO studio_users(username,password,role,group_scopes) VALUES(%s,%s,%s,%s::jsonb) RETURNING id',
                              (text(username, 80), password_hash(password), role,json.dumps(groups))).fetchone()['id']

    def user(self, username):
        rows = self.query('SELECT * FROM studio_users WHERE username=%s AND enabled', (username,))
        return rows[0] if rows else None

    def login(self, user):
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.connection() as db:
            # Password verification is deliberately outside this transaction.
            # Lock and recheck its snapshot before minting a session, so a reset
            # cannot revoke old sessions then lose a race to an old-password login.
            from azella.studio.reauth import fingerprint
            current=db.execute('SELECT * FROM studio_users WHERE id=%s AND enabled FOR SHARE',(user['id'],)).fetchone()
            if not current or fingerprint(current)!=fingerprint(user):raise PermissionError('Credentials changed; sign in again')
            db.execute('DELETE FROM studio_sessions WHERE expires_at<now()')
            db.execute('INSERT INTO studio_sessions(token,user_id,csrf,expires_at,created_at) VALUES(%s,%s,%s,%s,now())',
                       (digest(token), user['id'], csrf, datetime.now(timezone.utc) + timedelta(hours=8)))
            self.audit(db, user['id'], 'login')
        return token, csrf

    def session(self, token):
        rows = self.query('''SELECT u.id,u.username,u.role,u.capabilities,u.telegram_id,u.group_scopes,s.csrf FROM studio_sessions s JOIN studio_users u
            ON u.id=s.user_id WHERE s.token=%s AND s.expires_at>now() AND u.enabled''', (digest(token),))
        return rows[0] if rows else None

    def logout(self, token):
        with self.connection() as db:
            db.execute('DELETE FROM studio_sessions WHERE token=%s', (digest(token),))

    def identities(self):
        from azella.studio.domain import item_identity
        return {item_identity(r['kind'],r['title'],{k:v for k,v in r['attributes'].items() if k!='_entry_key'})
                for r in self.query('SELECT kind,title,attributes FROM studio_items')}

    def matching_items(self,raw):
        from azella.studio.duplicates import candidates
        item=validate_item(raw)
        attrs=item['attributes'];names=[item['title'],attrs.get('original_title',''),*attrs.get('alternative_titles',[])]
        names=[str(n) for n in names if n][:22]
        rows=self.query('''SELECT id,kind,title,left(description,2000) AS description,attributes FROM studio_items
          WHERE kind=%s AND NOT archived AND trashed_at IS NULL AND (
           regexp_replace(upper(attributes->>'isbn'),'[^0-9X]','','g')=nullif(%s,'') OR
           attributes->>'external_id'=nullif(%s,'') OR
           studio_match_key(title)=ANY(ARRAY(SELECT studio_match_key(v) FROM unnest(%s::text[]) v)) OR
           studio_match_key(attributes->>'original_title')=ANY(ARRAY(SELECT studio_match_key(v) FROM unnest(%s::text[]) v)) OR
           studio_alias_keys(attributes) && ARRAY(SELECT studio_match_key(v) FROM unnest(%s::text[]) v) OR
           studio_match_key(title) LIKE left(studio_match_key(%s),8)||'%%')
          ORDER BY (attributes->>'external_id'=nullif(%s,'')) DESC NULLS LAST,
          (studio_match_key(title)=studio_match_key(%s)) DESC,id LIMIT 250''',
          (item['kind'],re.sub(r'[^0-9X]','',str(attrs.get('isbn','')).upper()),attrs.get('external_id',''),names,names,names,item['title'],attrs.get('external_id',''),item['title']))
        return candidates(item,rows)

    def _put(self, db, raw, legacy_id=None, *, preserve_duplicates=False):
        item = validate_item(raw)
        row = db.execute('''INSERT INTO studio_items(kind,title,description,attributes,sources,identity,legacy_id)
            VALUES(%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s) ON CONFLICT(identity) DO NOTHING RETURNING id''',
            (item['kind'], item['title'], item['description'], json.dumps(item['attributes']),
             json.dumps(item['sources']), item['identity'], legacy_id)).fetchone()
        if not row:
            if preserve_duplicates:
                from azella.studio.domain import separate_entry
                return self._put(db,separate_entry(item),legacy_id=legacy_id)
            return None
        for tag in item['tags']:
            tag_id = db.execute('''INSERT INTO studio_tags(name) VALUES(%s) ON CONFLICT(name)
                DO UPDATE SET name=excluded.name RETURNING id''', (tag,)).fetchone()['id']
            db.execute('INSERT INTO studio_item_tags VALUES(%s,%s)', (row['id'], tag_id))
        return row['id']

    def put(self, raw, user):
        with self.connection() as db:
            ident = self._put(db, raw, preserve_duplicates=True)
            self.audit(db, user, 'item_created' if ident else 'duplicate_skipped', {'id': ident})
            from azella.studio.platform_automation import on_create
            on_create(db,ident)
            return ident

    def create_reviewed(self,raw,user):
        """Serialize repeated Studio creates; separate copies require a review reason.

        Low-level import/transfer put() retains its existing receipt semantics.
        """
        from copy import deepcopy
        clean=deepcopy(raw)
        if isinstance(clean.get('attributes'),dict):clean['attributes'].pop('_entry_key',None)
        item=validate_item(clean)
        explicit=raw.get('duplicate_decision')=='create_separately'
        with self.connection() as db:
            # Exact identity locking closes the concurrent-preflight race without
            # changing catalog identities or claiming semantic uniqueness.
            db.execute('SELECT pg_advisory_xact_lock(%s)',(int(item['identity'][:16],16)-(1<<63),))
            stored=db.execute('SELECT id,title,archived,trashed_at FROM studio_items WHERE identity=%s',(item['identity'],)).fetchone()
            if stored and (stored['archived'] or stored['trashed_at']):
                raise ValueError('This record already exists in the archive/recycle bin; review or restore it first')
            matches=self.matching_items(item)
            if stored and not any(m['id']==stored['id'] for m in matches):
                matches.insert(0,dict(id=stored['id'],title=stored['title'],score=.75,reason='same_storage_identity',reasons=['same_storage_identity'],requires_review=True,automatic=False))
            if matches and not explicit:return dict(requires_duplicate_review=True,possible_duplicates=matches)
            if explicit and len(str(raw.get('duplicate_reason','')).strip())<8:
                raise ValueError('Explain why this is a separate record (at least 8 characters)')
            ident=self._put(db,item,preserve_duplicates=explicit)
            if not ident:raise ValueError('Record already exists; review the existing entry before creating a separate copy')
            self.audit(db,user,'item_created',{'id':ident})
            if matches:self.audit(db,user,'duplicate.create_separately',{'id':ident,'candidate_ids':[r['id'] for r in matches],'reason':str(raw['duplicate_reason'])[:500]})
            from azella.studio.platform_automation import on_create
            on_create(db,ident)
            return dict(id=ident,possible_duplicates=matches)

    def items(self, query='', kind='', tags=None, attributes=None, category=None, limit=60, offset=0, random=False, include_archived=False, constraints=None, excluded_ids=None, actor=None, editorial_state=None, reviewed_only=False, missing_cover=False, sort='newest'):
        # Every predicate uses parameters; custom attributes use JSON containment.
        clauses, params = ['i.trashed_at IS NULL', 'true' if include_archived else 'NOT i.archived'], []
        if reviewed_only:clauses.append("i.lifecycle IN ('approved','published')");clauses.append('NOT i.archived')
        if editorial_state:
            from azella.studio.content_tools import STATES
            if editorial_state not in STATES:raise ValueError('Неизвестный статус')
            clauses.append('i.editorial_state=%s');params.append(editorial_state)
        if missing_cover:clauses.append("NOT EXISTS(SELECT 1 FROM studio_item_media im JOIN studio_media m ON m.id=im.media_id WHERE im.item_id=i.id AND m.mime IN ('image/jpeg','image/png','image/webp'))")
        if query:
            clauses.append("(i.title ILIKE %s OR i.description ILIKE %s OR i.attributes::text ILIKE %s)")
            params.extend(['%' + query[:256] + '%'] * 3)
        if kind:
            clauses.append('i.kind=%s'); params.append(kind)
        if attributes:
            clauses.append('i.attributes @> %s::jsonb'); params.append(json.dumps(attributes))
        constraints=constraints or {}
        if constraints.get('genre'):
            genre=str(constraints['genre'])[:100]
            aliases={'драм':['драм','drama'],'ужас':['ужас','horror'],'комеди':['комеди','comedy'],'фантаст':['фантаст','sci-fi','science fiction'],'триллер':['триллер','thriller'],'детектив':['детектив','mystery']}
            clauses.append("i.attributes->>'genres' ILIKE ANY(%s)");params.append(['%'+v+'%' for v in aliases.get(genre,[genre])])
        for constraint,field in (('max_minutes','preparation_minutes'),('max_runtime','runtime_minutes')):
            if constraint in constraints:
                value=int(constraints[constraint])
                if not 1<=value<=10080:raise ValueError('Некорректное ограничение времени')
                clauses.append("CASE WHEN (i.attributes->>%s) ~ '^[0-9]{1,6}$' THEN (i.attributes->>%s)::integer BETWEEN 1 AND %s ELSE false END")
                params.extend([field,field,value])
                if field=='preparation_minutes':clauses.append("COALESCE(i.attributes->>'preparation_minutes_known','true')!='false'")
        for feature,value in constraints.get('max_distances',{}).items():
            if feature not in ('sea','forest','shop') or not 0<=int(value)<=100000:raise ValueError('Неверное расстояние')
            clauses.append("CASE WHEN (i.attributes->'distances'->>%s) ~ '^[0-9]+([.][0-9]+)?$' THEN (i.attributes->'distances'->>%s)::numeric<=%s ELSE false END")
            params.extend([feature,feature,int(value)])
        if excluded_ids:
            clauses.append('i.id != ALL(%s)');params.append(list(excluded_ids))
        if actor:
            clauses.append('NOT EXISTS(SELECT 1 FROM studio_recommendations r WHERE r.item_id=i.id AND r.actor=%s)');params.append(actor)
        for tag in (t for t in (tags or []) if normalized(t)):
            clauses.append('''EXISTS(SELECT 1 FROM studio_item_tags it JOIN studio_tags t ON t.id=it.tag_id
                WHERE it.item_id=i.id AND t.name=%s)'''); params.append(normalized(tag))
        if category:
            clauses.append('''EXISTS(WITH RECURSIVE descendants AS (
                SELECT id FROM studio_categories WHERE id=%s AND trashed_at IS NULL UNION ALL
                SELECT c.id FROM studio_categories c JOIN descendants d ON c.parent_id=d.id WHERE c.trashed_at IS NULL)
                SELECT 1 FROM studio_item_categories ic WHERE ic.item_id=i.id AND ic.category_id IN(SELECT id FROM descendants))''')
            params.append(int(category))
        orders={'newest':'i.id DESC','oldest':'i.id ASC','title':'lower(i.title),i.id','year':"CASE WHEN i.attributes->>'year' ~ '^[0-9]{4}$' THEN (i.attributes->>'year')::int END DESC NULLS LAST,i.id DESC"}
        if sort not in orders:raise ValueError('Неизвестный порядок сортировки')
        params.extend([max(1, min(int(limit), 2000)), max(0, int(offset))])
        return self.query('''SELECT i.*,(SELECT definition->>'post_template' FROM studio_templates WHERE kind=i.kind) AS publication_template,(SELECT id FROM studio_media m WHERE EXISTS(SELECT 1 FROM studio_item_media im WHERE im.item_id=i.id AND im.media_id=m.id) AND m.mime IN ('image/jpeg','image/png','image/webp') ORDER BY (m.id=i.primary_media_id) DESC NULLS LAST,m.id LIMIT 1) AS cover_media_id, COALESCE((SELECT jsonb_agg(t.name ORDER BY t.name) FROM studio_item_tags it
            JOIN studio_tags t ON t.id=it.tag_id WHERE it.item_id=i.id),'[]'::jsonb) AS tags
            FROM studio_items i WHERE ''' + ' AND '.join(clauses) +
            (' ORDER BY random()' if random else ' ORDER BY '+orders[sort]) + ' LIMIT %s OFFSET %s', params)

    def item(self, ident, reviewed_only=False):
        clause=" AND NOT archived AND lifecycle IN ('approved','published')" if reviewed_only else ''
        rows = self.query('SELECT * FROM studio_items WHERE id=%s AND trashed_at IS NULL'+clause, (ident,))
        return rows[0] if rows else None

    def remember_recommendation(self,actor,item):
        with self.connection() as db:
            db.execute('INSERT INTO studio_recommendations(actor,item_id) VALUES(%s,%s) ON CONFLICT(actor,item_id) DO UPDATE SET recommended_at=now()',(actor,item))

    def update(self, ident, raw, revision, user, archive=False):
        from azella.studio.content_tools import snapshot, write_snapshot
        with self.connection() as db:
            original=snapshot(db,ident,lock=True)
            if original['revision']!=int(revision):raise ValueError('Запись изменилась. Открой её заново перед сохранением.')
            candidate=dict(original) if archive else original|raw
            candidate['editorial_state']=original['editorial_state']
            if archive:candidate['archived']=True
            write_snapshot(self,db,original,candidate,user)

    def taxonomy(self, reviewed_only=False):
        if reviewed_only:
            return dict(types=self.query('SELECT * FROM studio_types ORDER BY name'),
                categories=self.query('SELECT * FROM studio_categories WHERE trashed_at IS NULL ORDER BY name'),
                tags=self.query("SELECT t.*,count(*) AS count FROM studio_tags t JOIN studio_item_tags it ON it.tag_id=t.id JOIN studio_items i ON i.id=it.item_id WHERE i.trashed_at IS NULL AND NOT i.archived AND i.lifecycle IN ('approved','published') GROUP BY t.id ORDER BY t.name"))
        return dict(types=self.query('SELECT * FROM studio_types ORDER BY name'),
                    categories=self.query('SELECT * FROM studio_categories WHERE trashed_at IS NULL ORDER BY name'),
                    tags=self.query('SELECT t.*,COUNT(it.item_id) AS count FROM studio_tags t LEFT JOIN studio_item_tags it ON it.tag_id=t.id AND EXISTS(SELECT 1 FROM studio_items i WHERE i.id=it.item_id AND i.trashed_at IS NULL) GROUP BY t.id ORDER BY t.name'))

    def create_type(self, name, fields, user):
        from azella.studio.domain import strings
        with self.connection() as db:
            db.execute('INSERT INTO studio_types(name,fields) VALUES(%s,%s::jsonb)', (slug(name), json.dumps(strings(fields))))
            self.audit(db, user, 'type_created', {'name': name})

    def category(self, name, parent, user):
        with self.connection() as db:
            ident = db.execute('INSERT INTO studio_categories(name,parent_id) VALUES(%s,%s) RETURNING id',
                               (text(name, 100), int(parent) if parent else None)).fetchone()['id']
            self.audit(db, user, 'category_created', {'id': ident})
            return ident

    def link(self, source, target, relation, user):
        with self.connection() as db:
            db.execute('INSERT INTO studio_relations VALUES(%s,%s,%s) ON CONFLICT DO NOTHING',
                       (int(source), int(target), text(relation, 80)))
            self.audit(db, user, 'items_linked', {'source': source, 'target': target})

    def categorize(self, item, category, user):
        from azella.studio.content_tools import snapshot, write_snapshot
        with self.connection() as db:
            original=snapshot(db,item,lock=True)
            candidate=original|{'category_ids':sorted(set(original['category_ids'])|{int(category)})}
            write_snapshot(self,db,original,candidate,user)

    def save_preview(self, rows, report, user):
        ident = secrets.token_urlsafe(24)
        with self.connection() as db:
            db.execute('DELETE FROM studio_imports WHERE created_at<now()-interval \'7 days\'')
            db.execute('INSERT INTO studio_imports(id,user_id,rows,report) VALUES(%s,%s,%s::jsonb,%s::jsonb)',
                       (ident, user, json.dumps(rows), json.dumps(report)))
        return ident

    def commit_import(self, ident, user, *, details=False):
        with self.connection() as db:
            db.execute('SELECT pg_advisory_xact_lock(1891700142)')
            job = db.execute('SELECT * FROM studio_imports WHERE id=%s AND user_id=%s FOR UPDATE', (ident, user)).fetchone()
            if not job or job['status'] != 'preview':
                raise ValueError('Импорт уже выполнен или недоступен')
            from azella.studio.telegram_import import fill_blanks, source_key
            from azella.studio.content_tools import snapshot, write_snapshot
            # Check all revisions before writing; a stale preview applies nothing.
            targets = {}
            for entry in sorted(job['report'], key=lambda r: r.get('existing_id', 0)):
                if entry['status'] == 'update':
                    original = snapshot(db, entry['existing_id'], lock=True)
                    if original['revision'] != entry['revision'] or original['archived']:
                        raise ValueError('Карточка изменилась после предпросмотра. Повтори сверку Telegram.')
                    targets[original['id']] = original
            count = 0
            created = []
            media_linked = media_skipped = 0
            for entry in job['report']:
                media_target = entry.get('existing_id')
                if entry['status'] == 'ready':
                    key = source_key(entry['item'].get('attributes', {}))
                    if key and db.execute("""SELECT 1 FROM studio_items
                            WHERE attributes->>'source_chat_id'=%s
                            AND attributes->>'source_message_id'=%s LIMIT 1""",
                            (key[0], str(key[1]))).fetchone():
                        continue
                    if db.execute('SELECT 1 FROM studio_deleted_identities WHERE identity=%s',(entry['item']['identity'],)).fetchone():
                        continue
                    inserted = self._put(db, entry['item'], preserve_duplicates=entry.get('duplicate_mode')=='create')
                    if inserted is not None:
                        count += 1
                        media_target = inserted
                        created.append({'row': entry['row'], 'id': inserted})
                elif entry['status'] == 'update':
                    original = targets[entry['existing_id']]
                    candidate, changes = fill_blanks(original, entry['item'])
                    if entry.get('import_mode')=='merge':
                        from azella.studio.domain import strings
                        merged=sorted(set(original['tags'])|set(strings(entry['item'].get('tags',[]))))
                        if merged!=original['tags']:candidate['tags']=merged;changes.append('tags')
                    if changes:
                        candidate['editorial_state'] = 'needs_info'
                        write_snapshot(self, db, original, candidate, user, exact_state=True)
                        count += 1
                assets=entry.get('staged_media_assets') or ([entry['staged_media']] if entry.get('staged_media') else [])
                if assets and media_target:
                    db.execute('SELECT id FROM studio_items WHERE id=%s FOR UPDATE',(media_target,))
                    existing=db.execute("SELECT m.digest FROM studio_item_media im JOIN studio_media m ON m.id=im.media_id WHERE im.item_id=%s AND m.mime IN ('image/jpeg','image/png','image/webp')",(media_target,)).fetchall()
                    # Imported updates never replace an existing cover or append unreviewed photos.
                    if existing:media_skipped+=len(assets)
                    else:
                        if len(assets)>5:raise ValueError('At most five imported images')
                        if entry['status']=='update' and not changes:
                            # A media-only import is a real edit, even without an outbox job.
                            original=targets[entry['existing_id']]
                            write_snapshot(self,db,original,dict(original,editorial_state='needs_info'),user,exact_state=True)
                            count+=1
                        primary=None
                        for asset in assets:
                            media=db.execute("INSERT INTO studio_media(digest,filename,mime,size,source_url,license,attribution,item_id) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(digest) DO UPDATE SET digest=excluded.digest RETURNING id",(asset['digest'],asset['filename'],asset['mime'],asset['size'],asset.get('source_url',''),asset.get('license',''),asset.get('attribution',''),media_target)).fetchone()
                            db.execute('INSERT INTO studio_item_media VALUES(%s,%s) ON CONFLICT DO NOTHING',(media_target,media['id']))
                            media_linked+=1
                            primary=primary or media['id']
                        if primary:db.execute('UPDATE studio_items SET primary_media_id=coalesce(primary_media_id,%s) WHERE id=%s',(primary,media_target))
            db.execute("UPDATE studio_imports SET status='committed' WHERE id=%s", (ident,))
            self.audit(db, user, 'import_committed', {'id': ident, 'count': count})
            return {'count': count, 'created': created, 'media_linked': media_linked, 'media_skipped': media_skipped} if details else count

    def dashboard(self, reviewed_only=False):
        if reviewed_only:
            from azella.studio.visibility import MEDIA_VISIBLE
            return dict(counts=self.query("SELECT kind,count(*) AS count FROM studio_items i WHERE i.trashed_at IS NULL AND NOT i.archived AND i.lifecycle IN ('approved','published') GROUP BY kind"),
                media=self.query('SELECT count(*) AS count FROM studio_media m WHERE '+MEDIA_VISIBLE)[0]['count'],activity=[],queue=[])
        return dict(counts=self.query('SELECT kind,COUNT(*) AS count FROM studio_items WHERE trashed_at IS NULL GROUP BY kind'),
                    media=self.query('SELECT COUNT(*) AS count FROM studio_media')[0]['count'],
                    activity=self.query('SELECT id,action,created_at FROM studio_audit ORDER BY id DESC LIMIT 15'),
                    queue=self.query("SELECT * FROM studio_posts WHERE status!='sent' ORDER BY id DESC LIMIT 15"))

    def post(self, raw, user):
        import hashlib
        body, destination = text(raw.get('body'), 4000), text(raw.get('destination'), 100)
        channel = raw.get('channel', 'telegram')
        if channel not in ('telegram', 'facebook'):
            raise ValueError('Неизвестный канал')
        album=raw.get('media_ids',[])
        if not isinstance(album,list) or len(album)>10 or any(type(i)is not int or i<=0 for i in album) or len(set(album))!=len(album):
            raise ValueError('Выбери до 10 разных фотографий')
        if album and raw.get('media_id'):raise ValueError('Выбери одно вложение или альбом')
        media_id=album[0] if album else int(raw['media_id']) if raw.get('media_id') else None
        if len(album)==1:album=[]
        if len(body.encode('utf-16-le'))//2>(1000 if media_id else 4000):raise ValueError('Текст превышает лимит Telegram с учётом эмодзи')
        if media_id and (channel != 'telegram' or len(body) > 1000):
            raise ValueError('Вложения: только Telegram, подпись до 1000 символов')
        from azella.studio.publications import post_key
        key=post_key(channel,destination,int(raw['thread_id']) if raw.get('thread_id') else None,media_id,body,album)
        with self.connection() as db:
            if album:
                assets=db.execute('SELECT id,mime,size FROM studio_media WHERE id=ANY(%s)',(album,)).fetchall()
                if len(assets)!=len(album) or any(m['mime'] not in ('image/jpeg', 'image/png', 'image/webp') or m['size']>10*1024*1024 for m in assets) or sum(m['size'] for m in assets)>30*1024*1024:
                    raise ValueError('Альбом: 2–10 фото, до 10 МБ на фото и 30 МБ суммарно')
            row = db.execute('''INSERT INTO studio_posts(item_id,body,channel,destination,thread_id,created_by,dedupe,media_id)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(dedupe) DO NOTHING RETURNING id''',
                (raw.get('item_id'), body, channel, destination, int(raw['thread_id']) if raw.get('thread_id') else None, user, key, media_id)).fetchone()
            if row and album:
                for position,ident in enumerate(album):
                    db.execute('INSERT INTO studio_post_media VALUES(%s,%s,%s)',(row['id'],ident,position))
            self.audit(db, user, 'post_drafted', {'id': row['id'] if row else None})
            return row['id'] if row else None

    def transition(self, ident, action, user, when=None):
        with self.connection() as db:
            row = db.execute('SELECT * FROM studio_posts WHERE id=%s FOR UPDATE', (ident,)).fetchone()
            if not row:
                raise ValueError('Публикация не найдена')
            if action == 'approve' and row['status'] == 'draft':
                db.execute("UPDATE studio_posts SET status='approved',approved_by=%s WHERE id=%s", (user, ident))
            elif action == 'schedule' and row['status'] == 'approved':
                date = datetime.fromisoformat(when)
                if date.tzinfo is None or not datetime.now(timezone.utc) <= date <= datetime.now(timezone.utc) + timedelta(days=366):
                    raise ValueError('Нужна будущая дата с часовым поясом, до года вперёд')
                db.execute("UPDATE studio_posts SET status='scheduled',scheduled_at=%s WHERE id=%s", (date, ident))
            elif action == 'cancel' and row['status'] in ('draft', 'approved', 'scheduled', 'failed'):
                db.execute("UPDATE studio_posts SET status='cancelled' WHERE id=%s", (ident,))
            else:
                raise ValueError('Недопустимый переход статуса')
            self.audit(db, user, 'post_' + action, {'id': ident})

    def claim(self):
        with self.connection() as db:
            from azella.modules import enabled,blocked_groups
            if not enabled('publishing'):return None
            excluded=blocked_groups('publishing')
            candidate=db.execute("SELECT * FROM studio_posts WHERE status='scheduled' AND scheduled_at<=now() AND attempts<5 AND (item_id IS NULL OR EXISTS(SELECT 1 FROM studio_items i WHERE i.id=studio_posts.item_id AND i.trashed_at IS NULL AND NOT i.archived AND i.revision=studio_posts.item_revision AND i.lifecycle IN ('approved','published'))) AND NOT(channel='telegram' AND destination=ANY(%s)) ORDER BY scheduled_at FOR UPDATE SKIP LOCKED LIMIT 1",(excluded,)).fetchone()
            row=None
            if candidate and candidate['item_id'] and candidate['channel']=='telegram':
                from azella.catalog_publishing import route_legacy_post
                if route_legacy_post(db,candidate):return None
            if candidate:
                raw=str(candidate['destination'])
                scope=int(raw) if candidate['channel']=='telegram' and raw.startswith('-') and raw[1:].isascii() and raw[1:].isdecimal() else 0
                if enabled('publishing',scope=scope):row=db.execute("UPDATE studio_posts SET status='sending',attempts=attempts+1 WHERE id=%s RETURNING *",(candidate['id'],)).fetchone()
            if row:
                row['album']=db.execute('''SELECT m.digest,m.mime,m.filename FROM studio_post_media pm
                    JOIN studio_media m ON m.id=pm.media_id WHERE pm.post_id=%s ORDER BY pm.position''',(row['id'],)).fetchall()
            if row and row['media_id'] and not row['album']:
                media = db.execute('SELECT digest,mime,filename FROM studio_media WHERE id=%s', (row['media_id'],)).fetchone()
                row.update(media_digest=media['digest'], media_mime=media['mime'], media_filename=media['filename'])
            return row

    def finish(self, ident, status, remote_id=None, error=None, retry_after=60):
        with self.connection() as db:
            db.execute('''UPDATE studio_posts SET status=%s,remote_id=%s,error=%s,
                scheduled_at=CASE WHEN %s='scheduled' THEN now()+(%s * interval '1 second') ELSE scheduled_at END
                WHERE id=%s AND status='sending' ''', (status, remote_id, error, status, retry_after, ident))
            self.audit(db, None, 'publication_' + status, {'id': ident, 'error': error})

    def reconcile(self, ident, user, remote_id=None):
        with self.connection() as db:
            row = db.execute('SELECT * FROM studio_posts WHERE id=%s FOR UPDATE', (ident,)).fetchone()
            if not row or row['status'] not in ('sending','uncertain'):
                raise ValueError('Сверка доступна только для неподтверждённой отправки')
            # No resend action: a human records confirmed delivery or explicitly cancels.
            if remote_id:
                remote_id = text(remote_id, 300)
            status = 'sent' if remote_id else 'cancelled'
            db.execute('UPDATE studio_posts SET status=%s,remote_id=%s,error=NULL WHERE id=%s', (status, remote_id, ident))
            self.audit(db, user, 'publication_reconciled', {'id': ident, 'status': status, 'remote_id': remote_id})

    def media(self, digest_, filename, mime, size, metadata, user):
        with self.connection() as db:
            if metadata.get('item_id') and mime in ('image/jpeg', 'image/png', 'image/webp'):
                ident = int(metadata['item_id'])
                target=db.execute('SELECT id,revision FROM studio_items WHERE id=%s AND trashed_at IS NULL FOR UPDATE', (ident,)).fetchone()
                if not target:raise ValueError('Карточка недоступна')
                if 'revision' in metadata and target['revision']!=metadata['revision']:raise ValueError('Карточка изменилась во время скачивания')
                existing = db.execute("SELECT 1 FROM studio_item_media im JOIN studio_media m ON m.id=im.media_id WHERE im.item_id=%s AND m.digest=%s", (ident, digest_)).fetchone()
                if not existing:
                    count = db.execute("SELECT count(*) AS count FROM studio_item_media im JOIN studio_media m ON m.id=im.media_id WHERE im.item_id=%s AND m.mime IN ('image/jpeg','image/png','image/webp')", (ident,)).fetchone()['count']
                    if count >= 5:
                        raise ValueError('К записи можно прикрепить не более пяти изображений')
            row = db.execute('''INSERT INTO studio_media(digest,filename,mime,size,attribution,license,source_url,item_id)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(digest) DO UPDATE SET
                item_id=COALESCE(studio_media.item_id,excluded.item_id) RETURNING id''',
                (digest_, filename, mime, size, metadata.get('attribution','')[:2000], metadata.get('license','')[:1000],
                 metadata.get('source_url','')[:2000], int(metadata['item_id']) if metadata.get('item_id') else None)).fetchone()
            self.audit(db, user, 'media_added', {'id': row['id']})
            if metadata.get('item_id'):
                db.execute('INSERT INTO studio_item_media(item_id,media_id) VALUES(%s,%s) ON CONFLICT DO NOTHING',
                           (int(metadata['item_id']), row['id']))
            return row['id']
