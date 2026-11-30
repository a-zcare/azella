import json
import asyncio
import uuid
from azella_core.catalog import CATALOG_DDL, normalize
from azella_core import catalog_storage
from azella_core.search import SearchIndex, fold
from azella.cleanup_storage import DDL as CLEANUP_DDL
from azella.navigation import DDL as NAVIGATION_DDL
import aiosqlite
from azella.ai_runtime import AI_DDL
from azella.kitchen import DDL as KITCHEN_DDL
from azella.features import DDL as FEATURE_DDL
from azella.community import SCHEMA as COMMUNITY_DDL
from azella.companion_storage import DDL as COMPANION_DDL
from azella.permissions import DDL as PERMISSION_DDL
from azella.recipe_ui import DDL as RECIPE_UI_DDL
from azella.stickers import DDL as STICKER_DDL

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, category TEXT NOT NULL, title TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS recommendations (user_id INTEGER NOT NULL, item_id INTEGER NOT NULL, recommended_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(user_id,item_id));
CREATE TABLE IF NOT EXISTS favorites (user_id INTEGER NOT NULL, item_id INTEGER NOT NULL, PRIMARY KEY(user_id,item_id));
CREATE TABLE IF NOT EXISTS statuses (user_id INTEGER NOT NULL, item_id INTEGER NOT NULL, status TEXT NOT NULL, PRIMARY KEY(user_id,item_id));

CREATE TABLE IF NOT EXISTS submissions (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, category TEXT NOT NULL, payload TEXT NOT NULL, source_chat_id INTEGER NOT NULL, source_message_id INTEGER NOT NULL, topic_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(source_chat_id,source_message_id));
CREATE INDEX IF NOT EXISTS idx_submissions_daily ON submissions(user_id,category,created_at);
CREATE TABLE IF NOT EXISTS audit_log (id INTEGER PRIMARY KEY, action TEXT NOT NULL, actor_id INTEGER, details TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS trash (id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, actor_id INTEGER, content TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP, expires_at TEXT NOT NULL, UNIQUE(chat_id,message_id));
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS topic_bindings (category TEXT PRIMARY KEY, thread_id INTEGER NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS publication_sources (submission_id INTEGER PRIMARY KEY, source_text TEXT NOT NULL, source_user_id INTEGER, source_chat_id INTEGER, source_message_id INTEGER, published_message_id INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS user_limits (user_id INTEGER PRIMARY KEY, daily_limit INTEGER NOT NULL CHECK(daily_limit BETWEEN 0 AND 100));
CREATE TABLE IF NOT EXISTS publications (item_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, topic_id INTEGER, PRIMARY KEY(chat_id,message_id));
CREATE TABLE IF NOT EXISTS avatar_gallery (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, topic_id INTEGER NOT NULL, name TEXT NOT NULL, target TEXT NOT NULL, digest TEXT NOT NULL, expires_at REAL NOT NULL, confirm_action TEXT, last_click REAL NOT NULL DEFAULT 0);
"""
class Storage:
    def __init__(self, path):
        self.path = str(path)
        if self.path == ':memory:':
            self.path = f'file:azella-memory-{uuid.uuid4().hex}?mode=memory&cache=shared'
    async def connect(self):
        from azella.backup import before_rc_upgrade
        self.pre_upgrade_backup=await asyncio.to_thread(before_rc_upgrade,self.path)
        # Preserve the database's existing journal mode.  Async store writes
        # wait briefly for short catalog/sticker transactions instead of
        # silently switching the live database to WAL at startup.
        self.db = await aiosqlite.connect(self.path, uri=self.path.startswith('file:azella-memory-'), timeout=5)
        self.db.row_factory = aiosqlite.Row
        try:
            async with self.db.execute('PRAGMA busy_timeout=5000'):
                pass
            await self.atomic_schema(SCHEMA + ';\n'.join(CATALOG_DDL + CLEANUP_DDL) + ';'+NAVIGATION_DDL+';'+AI_DDL+COMMUNITY_DDL+KITCHEN_DDL+FEATURE_DDL+COMPANION_DDL+PERMISSION_DDL+RECIPE_UI_DDL+STICKER_DDL, required={
                'items': 'id,category,title,payload,created_at',
                'submissions': 'id,user_id,category,payload,source_chat_id,source_message_id,topic_id,status,created_at',
                'settings': 'key,value', 'publications': 'item_id,chat_id,message_id,topic_id',
                'imported_sources': 'chat_id,message_id,item_id',
                'favorites': 'user_id,item_id', 'statuses': 'user_id,item_id,status',
                'recommendations': 'user_id,item_id,recommended_at',
                'sticker_jobs': 'job_id,owner_id,archive_sha256,status,manifest_json,remote_base_count',
                'sticker_packs': 'name,title,owner_id,url,item_count',
                'sticker_assets': 'owner_id,pack_name,sha256,source_job_id,position',
            })
            # Idempotent locale migration: user-facing Azella UI is Russian-only.
            await self.db.execute("UPDATE companion_preferences SET language='ru', ai_language='ru' WHERE language!='ru' OR ai_language!='ru'")
            await self.db.execute("UPDATE settings SET value='ru' WHERE key GLOB 'language:*' AND value!='ru'")
            await self.db.commit()
        except BaseException:
            await self.db.close()
            raise

    async def atomic_schema(self, ddl, required=None):
        # executescript commits an existing transaction: BEGIN must be in the script.
        try:
            await self.db.executescript('BEGIN IMMEDIATE;\n' + ddl)
            for table, columns in (required or {}).items():
                await self.db.execute('SELECT ' + columns + ' FROM ' + table + ' LIMIT 0')
            async with self.db.execute('PRAGMA foreign_key_check') as cur:
                if await cur.fetchone():
                    raise ValueError('Existing database has foreign key violations')
            await self.db.commit()
        except BaseException:
            await self.db.rollback()
            raise
    async def close(self): await self.db.close()
    async def add(self, category, payload):
        return await asyncio.to_thread(catalog_storage.add_item, self.path, category, payload)
    async def add_from_source(self, actor_id, category, payload, chat_id, message_id, topic_id):
        return await asyncio.to_thread(catalog_storage.add_from_source, self.path, actor_id, category,
                                       payload, chat_id, message_id, topic_id)
    async def get(self, item_id):
        async with self.db.execute("SELECT * FROM items WHERE id=?", (item_id,)) as cur: row = await cur.fetchone()
        if not row:return None
        try:payload=json.loads(row['payload'])
        except (ValueError,TypeError):payload={}
        return None if isinstance(payload,dict) and payload.get('_studio_group_trashed_at') else dict(row)
    async def search(self, category=None, query="", limit=10, offset=0, *, categories=None, filters=None):
        allowed={'place','book','movie','series','recipe'}
        selected=set(categories) if categories else ({category} if category else allowed)
        if selected-allowed: raise ValueError('Invalid category')
        async with self.db.execute('PRAGMA data_version') as cur:
            version=(await cur.fetchone())[0]
        signature=(version,self.db.total_changes)
        if getattr(self,'_search_signature',None)!=signature:
            async with self.db.execute('SELECT id,category,title,payload,created_at FROM items') as cur:
                rows=[dict(r) for r in await cur.fetchall()]
            self._search_index=await asyncio.to_thread(SearchIndex,rows)
            self._search_signature=signature
        return await asyncio.to_thread(self._search_index.find,query,categories=selected,filters=filters,limit=limit,offset=offset)

    async def recipes_by_ingredients(self, available, limit=20, max_missing=None):
        from azella.recipes import find_by_ingredients
        await self.search(categories={'recipe'}, limit=0)
        index = self._search_index
        return await asyncio.to_thread(find_by_ingredients,
            (row for row, _, _, _, _ in index.entries), available,
            limit=limit, max_missing=max_missing)

    async def random(self, user_id, category):
        return await asyncio.to_thread(catalog_storage.random_item, self.path, user_id, category)
    async def favorite(self, user_id, item_id):
        await self.db.execute("INSERT OR IGNORE INTO favorites VALUES (?,?)", (user_id,item_id))
        await self.db.commit()
    async def status(self, user_id, item_id, status):
        await self.db.execute("INSERT INTO statuses VALUES (?,?,?) ON CONFLICT(user_id,item_id) DO UPDATE SET status=excluded.status", (user_id,item_id,status))
        await self.db.commit()
    async def list_user(self, table, user_id):
        if table not in ('favorites','recommendations','statuses'): raise ValueError('Invalid table')
        async with self.db.execute(f"SELECT i.* FROM {table} t JOIN items i ON i.id=t.item_id WHERE t.user_id=? ORDER BY i.id DESC LIMIT 20",(user_id,)) as cur:
            return [dict(x) for x in await cur.fetchall()]
    async def stats(self):
        async with self.db.execute("SELECT category,COUNT(*) AS n FROM items GROUP BY category") as cur:
            return {r['category']:r['n'] for r in await cur.fetchall()}

    async def is_duplicate(self, category, payload, exclude_submission_id=None, exclude_item_id=None):
        def check():
            with catalog_storage.reading(self.path) as db:
                return catalog_storage.is_duplicate(db, category, payload, exclude_item_id, exclude_submission_id)
        return await asyncio.to_thread(check)

    async def source_target(self, chat_id, message_id):
        return await asyncio.to_thread(catalog_storage.source_target, self.path, chat_id, message_id)

    async def queue_catalog_change(self, target, category, proposed, reason, **kwargs):
        return await asyncio.to_thread(catalog_storage.queue_change, self.path, target, category, proposed, reason, **kwargs)

    async def catalog_changes(self, limit=10):
        return await asyncio.to_thread(catalog_storage.list_changes, self.path, limit)

    async def decide_catalog_change(self, ident, approve, actor_id):
        return await asyncio.to_thread(catalog_storage.decide_change, self.path, ident, approve, actor_id)

    async def has_pending_catalog_changes(self, submission_id):
        return await asyncio.to_thread(catalog_storage.pending_changes_for_submission, self.path, submission_id)

    async def record_publication(self, ident, payload, chat_id, message_id, actor_id):
        return await asyncio.to_thread(catalog_storage.record_publication, self.path, ident, payload, chat_id, message_id, actor_id)

    async def submission_count_24h(self, user_id):
        async with self.db.execute("SELECT COUNT(*) AS n FROM submissions WHERE user_id=? AND status IN ('pending','review','published') AND created_at >= datetime('now','-24 hours')",(user_id,)) as cur:
            return (await cur.fetchone())['n']

    async def user_limit(self, user_id, default=1):
        async with self.db.execute('SELECT daily_limit FROM user_limits WHERE user_id=?',(user_id,)) as cur:
            row=await cur.fetchone()
        return row['daily_limit'] if row else default

    async def set_user_limit(self, user_id, limit):
        if not 0 <= limit <= 100: raise ValueError('Invalid limit')
        await self.db.execute('INSERT INTO user_limits(user_id,daily_limit) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET daily_limit=excluded.daily_limit',(user_id,limit))
        await self.db.commit()

    async def daily_media_count(self, user_id):
        async with self.db.execute("SELECT COUNT(*) AS n FROM submissions WHERE user_id=? AND category IN ('movie','series') AND status IN ('pending','published') AND created_at >= date('now')",(user_id,)) as cur:
            return (await cur.fetchone())['n']

    async def submit(self, user_id, category, payload, chat_id, message_id, topic_id):
        return await asyncio.to_thread(catalog_storage.submit, self.path, user_id, category, payload, chat_id, message_id, topic_id)

    async def pending(self, limit=20):
        async with self.db.execute("SELECT * FROM submissions WHERE status='pending' ORDER BY id LIMIT ?",(limit,)) as cur:
            return [dict(row) for row in await cur.fetchall()]

    async def user_submissions(self, user_id, limit=15):
        async with self.db.execute('SELECT * FROM submissions WHERE user_id=? ORDER BY id DESC LIMIT ?',(user_id,limit)) as cur:
            return [dict(row) for row in await cur.fetchall()]

    async def admin_update_submission(self, ident, payload):
        return await asyncio.to_thread(catalog_storage.replace_submission, self.path, ident, payload)

    async def claim_submission(self, ident, expected_payload=None):
        return await asyncio.to_thread(catalog_storage.claim_submission, self.path, ident, expected_payload)

    async def release_submission(self, ident):
        await self.db.execute("UPDATE submissions SET status='pending' WHERE id=? AND status='publishing'",(ident,))
        await self.db.commit()

    async def get_submission(self, submission_id):
        async with self.db.execute('SELECT * FROM submissions WHERE id=?',(submission_id,)) as cur:
            row=await cur.fetchone()
        return dict(row) if row else None

    async def update_submission(self, submission_id, user_id, payload):
        return await asyncio.to_thread(catalog_storage.replace_submission, self.path, submission_id, payload, user_id)

    async def set_submission_status(self, submission_id, status):
        if status not in ('pending','review','rejected','published'): raise ValueError('Invalid status')
        return await asyncio.to_thread(catalog_storage.set_submission_status, self.path, submission_id, status)

    async def audit(self, action, actor_id, details):
        await self.db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)',(action,actor_id,json.dumps(details,ensure_ascii=False)))
        await self.db.commit()

    async def trash_message(self, chat_id, message_id, actor_id, content, days=7):
        await self.db.execute("INSERT OR IGNORE INTO trash(chat_id,message_id,actor_id,content,expires_at) VALUES(?,?,?,?,datetime('now',?))",(chat_id,message_id,actor_id,content,f'+{days} days'))
        await self.db.commit()

    async def trash_list(self, limit=20):
        async with self.db.execute("SELECT * FROM trash WHERE expires_at > datetime('now') ORDER BY id DESC LIMIT ?",(limit,)) as cur:
            return [dict(x) for x in await cur.fetchall()]

    async def trash_get(self, trash_id):
        async with self.db.execute("SELECT * FROM trash WHERE id=? AND expires_at > datetime('now')",(trash_id,)) as cur:
            row=await cur.fetchone()
        return dict(row) if row else None

    async def purge_trash(self):
        await self.db.execute("DELETE FROM trash WHERE expires_at <= datetime('now')")
        await self.db.commit()

    async def forget_recommendations(self, user_id, category=None):
        if category is None:
            await self.db.execute('DELETE FROM recommendations WHERE user_id=?',(user_id,))
        else:
            await self.db.execute('DELETE FROM recommendations WHERE user_id=? AND item_id IN (SELECT id FROM items WHERE category=?)',(user_id,category))
        await self.db.commit()

    async def setting(self, key, default=None):
        from azella.modules import configuration_path
        root,_=configuration_path(self.path)
        if root!=self.path and key.startswith('ai_'):
            def read():
                with catalog_storage.reading(root) as db:
                    row=db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
                    return row[0] if row else default
            return await asyncio.to_thread(read)
        async with self.db.execute('SELECT value FROM settings WHERE key=?',(key,)) as cur:
            row=await cur.fetchone()
        return row['value'] if row else default

    async def set_setting(self, key, value):
        from azella.modules import configuration_path
        root,_=configuration_path(self.path)
        if root!=self.path and key.startswith('ai_'):
            def write():
                with catalog_storage.transaction(root) as db:db.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,value))
            return await asyncio.to_thread(write)
        await self.db.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,value))
        await self.db.commit()

    async def publication_for(self, item_id):
        async with self.db.execute('SELECT * FROM publications WHERE item_id=?',(item_id,)) as cur:
            row=await cur.fetchone()
        return dict(row) if row else None

    async def approve_submission(self, ident, item_id, chat_id, message_id, topic_id, actor_id):
        await self.db.execute('INSERT INTO publications(item_id,chat_id,message_id,topic_id) VALUES(?,?,?,?)',(item_id,chat_id,message_id,topic_id))
        await self.db.execute("UPDATE submissions SET status='published' WHERE id=? AND status='publishing'",(ident,))
        await self.db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)',('submission_published',actor_id,json.dumps({'submission_id':ident,'item_id':item_id,'chat_id':chat_id,'message_id':message_id})))
        await self.db.commit()

    async def audit_recent(self, limit=15):
        async with self.db.execute('SELECT * FROM audit_log ORDER BY id DESC LIMIT ?', (limit,)) as cur:
            return [dict(x) for x in await cur.fetchall()]

    async def topic_bindings(self):
        async with self.db.execute('SELECT category,thread_id FROM topic_bindings') as cur:
            return {r['thread_id']:r['category'] for r in await cur.fetchall()}

    async def bind_topic(self, category, thread_id):
        if category not in ('place','media','book','recipe') or thread_id <= 0: raise ValueError('Invalid topic')
        await asyncio.to_thread(catalog_storage.bind_topic, self.path, category, thread_id)

    async def filtered(self, categories, genre='', country='', year_min=None, year_max=None, free_only=False, sort='recent', limit=10, offset=0):
        if sort not in ('recent','title','year','rating'): raise ValueError('Invalid sort')
        allowed={'place','book','movie','series','recipe'}
        if not categories or set(categories)-allowed: raise ValueError('Invalid categories')
        placeholders=','.join('?' for _ in categories)
        async with self.db.execute(f'SELECT * FROM items WHERE category IN ({placeholders})',tuple(categories)) as cur:
            items=[dict(r) for r in await cur.fetchall()]
        results=[]
        for item in items:
            data=json.loads(item['payload'])
            if genre and fold(genre) not in fold(str(data.get('genres') or '')+' '+str(data.get('type') or '')): continue
            if country and fold(country) not in fold(data.get('country','')): continue
            try: year=int(str(data.get('year',''))[:4])
            except ValueError: year=0
            if year_min is not None and year < year_min: continue
            if year_max is not None and year > year_max: continue
            if free_only and str(data.get('price','')).strip().casefold() not in ('бесплатно','free','0','0 €','0 eur'): continue
            item['metadata']=data
            results.append(item)
        if sort=='title': results.sort(key=lambda x:x['title'].casefold())
        elif sort=='year': results.sort(key=lambda x:int(str(x['metadata'].get('year','0'))[:4]) if str(x['metadata'].get('year','0'))[:4].isdigit() else 0,reverse=True)
        elif sort=='rating': results.sort(key=lambda x:float(__import__('re').search(r'\d+(?:\.\d+)?',str(x['metadata'].get('rating','0'))).group()) if __import__('re').search(r'\d+(?:\.\d+)?',str(x['metadata'].get('rating','0'))) else 0,reverse=True)
        else: results.sort(key=lambda x:x['id'],reverse=True)
        return results[offset:offset+limit]

    async def save_source(self, submission_id, text, user_id, chat_id, message_id, published_message_id):
        await self.db.execute('INSERT OR IGNORE INTO publication_sources(submission_id,source_text,source_user_id,source_chat_id,source_message_id,published_message_id) VALUES(?,?,?,?,?,?)',(submission_id,text,user_id,chat_id,message_id,published_message_id))
        await self.db.commit()

    async def init_v7(self):
        await self.atomic_schema('''
        CREATE TABLE IF NOT EXISTS warnings (id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, admin_id INTEGER NOT NULL, reason TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE INDEX IF NOT EXISTS idx_warnings_user ON warnings(chat_id,user_id);
        CREATE TABLE IF NOT EXISTS scheduled_posts (id INTEGER PRIMARY KEY, category TEXT NOT NULL, chat_id INTEGER NOT NULL, thread_id INTEGER NOT NULL, next_at TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, created_by INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS flood_events (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, event TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        ''')
        await self.db.commit()

    async def add_warning(self, chat_id, user_id, admin_id, reason):
        await self.db.execute('INSERT INTO warnings(chat_id,user_id,admin_id,reason) VALUES (?,?,?,?)',(chat_id,user_id,admin_id,reason[:300]))
        await self.db.commit()
        async with self.db.execute("SELECT COUNT(*) n FROM warnings WHERE chat_id=? AND user_id=? AND created_at >= datetime('now','-30 days')",(chat_id,user_id)) as cur:
            return (await cur.fetchone())['n']

    async def clear_warnings(self, chat_id, user_id):
        await self.db.execute('DELETE FROM warnings WHERE chat_id=? AND user_id=?',(chat_id,user_id))
        await self.db.commit()

    async def user_statistics(self, user_id):
        result={}
        for key,sql in {
            'submissions':'SELECT COUNT(*) n FROM submissions WHERE user_id=?',
            'favorites':'SELECT COUNT(*) n FROM favorites WHERE user_id=?',
            'recommendations':'SELECT COUNT(*) n FROM recommendations WHERE user_id=?',
            'warnings':'SELECT COUNT(*) n FROM warnings WHERE user_id=?'
        }.items():
            async with self.db.execute(sql,(user_id,)) as cur: result[key]=(await cur.fetchone())['n']
        return result

    async def schedule_post(self, category, chat_id, thread_id, when_utc, actor_id):
        cur=await self.db.execute('INSERT INTO scheduled_posts(category,chat_id,thread_id,next_at,created_by) VALUES(?,?,?,?,?)',(category,chat_id,thread_id,when_utc,actor_id))
        await self.db.commit()
        return cur.lastrowid

    async def due_posts(self):
        async with self.db.execute("SELECT * FROM scheduled_posts WHERE enabled=1 AND next_at <= datetime('now') ORDER BY id LIMIT 10") as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def finish_post(self, ident):
        await asyncio.to_thread(catalog_storage.finish_scheduled_post, self.path, ident)

    async def claim_post(self, ident):
        return await asyncio.to_thread(catalog_storage.claim_scheduled_post, self.path, ident)
