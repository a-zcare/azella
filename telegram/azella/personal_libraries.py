"""Personal catalogs use independent databases and the existing catalog schema.

The requesting identity is supplied by verified Telegram/Studio authentication,
never by a client-selected owner field. Existing shared catalogs remain intact.
"""
from pathlib import Path
import json
import os
import sqlite3
import time
from azella_core.catalog import normalize, encoded
from azella_core.catalog_storage import transaction, reading
from azella_core.core import CARD_SCHEMAS
from azella.studio.domain import validate_item, TYPES

DDL = '''CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY,category TEXT NOT NULL,title TEXT NOT NULL,payload TEXT NOT NULL,revision INTEGER NOT NULL DEFAULT 1,state TEXT NOT NULL DEFAULT 'draft',deleted_at REAL,created_at REAL NOT NULL,updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS versions(id INTEGER PRIMARY KEY,item_id INTEGER NOT NULL,revision INTEGER NOT NULL,category TEXT NOT NULL,payload TEXT NOT NULL,state TEXT NOT NULL,actor INTEGER NOT NULL,created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS personal_versions ON versions(item_id,revision);
CREATE INDEX IF NOT EXISTS personal_trash ON items(deleted_at);
CREATE TABLE IF NOT EXISTS actions(id INTEGER PRIMARY KEY,item_id INTEGER,action TEXT NOT NULL,actor INTEGER NOT NULL,created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(title,payload,content='items',content_rowid='id',tokenize='unicode61');
CREATE TRIGGER IF NOT EXISTS private_fts_insert AFTER INSERT ON items BEGIN INSERT INTO items_fts(rowid,title,payload) VALUES(new.id,new.title,new.payload); END;
CREATE TRIGGER IF NOT EXISTS private_fts_delete AFTER DELETE ON items BEGIN INSERT INTO items_fts(items_fts,rowid,title,payload) VALUES('delete',old.id,old.title,old.payload); END;
CREATE TRIGGER IF NOT EXISTS private_fts_update AFTER UPDATE OF title,payload ON items BEGIN INSERT INTO items_fts(items_fts,rowid,title,payload) VALUES('delete',old.id,old.title,old.payload); INSERT INTO items_fts(rowid,title,payload) VALUES(new.id,new.title,new.payload); END;'''


def database(root, user_id):
    if type(user_id) is not int or not 0 < user_id < 2**53: raise ValueError('Verified Telegram identity required')
    base = Path(root).resolve()
    folder = base.parent / (base.name + '.users')
    if folder.is_symlink(): raise ValueError('Unsafe library directory')
    target = folder / f'{user_id}.sqlite3'
    if target.is_symlink(): raise ValueError('Unsafe library database')
    return target


class PersonalLibrary:
    def __init__(self, root, user_id):
        self.root, self.user_id = str(root), user_id
        self.path = database(root, user_id)

    def initialize(self):
        if not Path(self.root).is_file(): raise ValueError('Connect the existing bot database first')
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # No shared long-lived connection or unbounded per-user worker cache.
        with sqlite3.connect(self.path) as db:
            db.row_factory=sqlite3.Row
            existing_meta=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
            if existing_meta:
                owner=db.execute("SELECT value FROM meta WHERE key='owner'").fetchone()
                if not owner or owner['value']!=str(self.user_id):
                    raise PermissionError('Library identity mismatch')
            elif db.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='items'").fetchone()[0]:
                raise PermissionError('Existing library has no verified owner')
            had_fts=db.execute("SELECT 1 FROM sqlite_master WHERE name='items_fts'").fetchone()
            db.executescript(DDL)
            from azella.private_media import DDL as MEDIA_DDL
            db.executescript(MEDIA_DDL)
            if not had_fts:db.execute("INSERT INTO items_fts(items_fts) VALUES('rebuild')")
            db.execute('INSERT OR IGNORE INTO meta VALUES(?,?)', ('owner', str(self.user_id)))
            if db.execute("SELECT value FROM meta WHERE key='owner'").fetchone()[0] != str(self.user_id):
                raise PermissionError('Library identity mismatch')
        self.path.chmod(0o600)

    @staticmethod
    def _row(row):
        return dict(row, payload=json.loads(row['payload']))

    def list(self, query='', category='', *, trash=False, offset=0, limit=60, year=None, tag=None, source=None, state=None):
        try:
            offset, limit = int(offset), int(limit)
        except (TypeError, ValueError, OverflowError):
            raise ValueError('Invalid page') from None
        if offset < 0 or offset > 1000000 or not 1 <= limit <= 100: raise ValueError('Invalid page')
        if category and category not in TYPES: raise ValueError('Invalid category')
        if state not in (None,'all','draft','pending_review','approved','published','archived'):raise ValueError('Invalid lifecycle state')
        if year is not None and (type(year) not in (str, int) or len(str(year))>8): raise ValueError('Invalid year')
        if any(value is not None and (not isinstance(value,str) or len(value)>200) for value in (tag,source)): raise ValueError('Invalid filter')
        if not isinstance(query,str):raise ValueError('Invalid search query')
        if len(query)>256:raise ValueError('Invalid search query: exceeds 256 characters')
        if not self.path.is_file(): return dict(rows=[], total=0, has_more=False)
        self.initialize()
        from azella_core.search import words
        clauses=['deleted_at IS NOT NULL' if trash else 'deleted_at IS NULL'];params=[]
        if state is None:clauses.append("state<>'archived'")
        elif state!='all':clauses.append('state=?');params.append(state)
        if category:clauses.append('category=?');params.append(category)
        if year is not None:clauses.append("CAST(json_extract(payload,'$.year') AS TEXT)=?");params.append(str(year))
        for key,value in (('tags',tag),('source',source)):
            if value:
                clauses.append("CAST(json_extract(payload,'$."+key+"') AS TEXT) LIKE ? ESCAPE '!'")
                escaped=value.replace('!','!!').replace('%','!%').replace('_','!_')
                params.append('%'+escaped+'%')
        if not isinstance(query,str):raise ValueError('Invalid search query')
        if len(query)>256:raise ValueError('Invalid search query: exceeds 256 characters')
        if query:
            terms=words(query)[:20]
            if not terms:return dict(rows=[],total=0,has_more=False)
            clauses.append('id IN (SELECT rowid FROM items_fts WHERE items_fts MATCH ?)')
            params.append(' AND '.join('"'+term.replace('"','""')+'"*' for term in terms))
        predicate=' AND '.join(clauses)
        with reading(self.path) as db:
            count=db.execute('SELECT count(*) FROM items WHERE '+predicate,params).fetchone()[0]
            rows=[self._row(r) for r in db.execute('SELECT * FROM items WHERE '+predicate+' ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?',(*params,limit,offset))]
        return dict(rows=rows,total=count,has_more=count>offset+limit)

    def get(self, ident):
        if not self.path.is_file():return None
        self.initialize()
        with reading(self.path) as db:
            row=db.execute('SELECT * FROM items WHERE id=?',(int(ident),)).fetchone()
            return self._row(row) if row else None

    @staticmethod
    def validate(category, raw):
        if category not in TYPES or not isinstance(raw,dict):raise ValueError('Invalid category or fields')
        if any(not isinstance(k,str) or k.startswith('_') for k in raw):raise ValueError('Internal fields cannot be supplied')
        if len(encoded(raw).encode())>65536:raise ValueError('Record exceeds 64 KiB')
        if not isinstance(raw.get('title'),str) or not raw['title'].strip() or len(raw['title'])>300:raise ValueError('Title is required (up to 300 characters)')
        if category in CARD_SCHEMAS:result=normalize(category,raw)
        else:
            item=validate_item(dict(raw,kind=category,attributes={k:v for k,v in raw.items() if k not in ('title','description','tags','sources')}))
            result=dict(item['attributes'],title=item['title'],description=item['description'],tags=item['tags'],sources=item['sources'])
        if not isinstance(result.get('title'),str) or not result['title'].strip() or len(result['title'])>300:raise ValueError('Title is required (up to 300 characters)')
        result['title']=result['title'].strip()
        if category in ('movie','series','anime'):
            try:year=int(result.get('year',''))
            except (ValueError,TypeError):raise ValueError('Year is required') from None
            if not 1800<=year<=2200:raise ValueError('Year must be 1800..2200')
        if category=='book' and not result.get('author'):raise ValueError('Author is required')
        return result

    def change(self,data):
        self.initialize()
        if not isinstance(data,dict):raise ValueError('Object required')
        operation=data.get('operation','create');now=time.time()
        if operation not in ('create','edit','trash','restore','restore_version','archive','unarchive'):raise ValueError('Invalid operation')
        with transaction(self.path) as db:
            row=None
            if operation!='create':
                row=db.execute('SELECT * FROM items WHERE id=?',(int(data['id']),)).fetchone()
                if not row or type(data.get('revision')) is not int or row['revision']!=data['revision']:raise ValueError('Record changed; reload it')
                if row['deleted_at'] and operation not in ('restore','restore_version'):raise ValueError('Restore the record first')
                if operation=='restore' and row['deleted_at'] is None:raise ValueError('Record is not in Recycle Bin')
                db.execute('INSERT INTO versions(item_id,revision,category,payload,state,actor,created_at) VALUES(?,?,?,?,?,?,?)',(row['id'],row['revision'],row['category'],row['payload'],row['state'],self.user_id,now))
            category=row['category'] if row else data.get('category')
            payload=json.loads(row['payload']) if row else {}
            deleted=row['deleted_at'] if row else None
            if operation in ('create','edit'):
                updates=data.get('payload',{})
                if not isinstance(updates,dict):raise ValueError('Record fields must be an object')
                payload=self.validate(category,dict(payload,**updates))
            if operation=='trash':deleted=now
            if operation=='restore':deleted=None
            if operation=='restore_version':
                version=db.execute('SELECT * FROM versions WHERE id=? AND item_id=?',(int(data['version']),row['id'])).fetchone()
                if not version:raise ValueError('Version not found')
                category=version['category'];payload=json.loads(version['payload']);deleted=None
                from azella.private_media import restore_references
                restore_references(db,version['id'],row['id'])
            if row:
                ident=row['id'];db.execute("UPDATE items SET category=?,title=?,payload=?,revision=revision+1,state=?,deleted_at=?,updated_at=? WHERE id=?",(category,payload['title'],encoded(payload),'archived' if operation=='archive' else 'draft',deleted,now,ident))
            else:
                maximum=max(1,min(100000,int(os.getenv('AZELLA_PERSONAL_RECORD_LIMIT','10000'))))
                if db.execute('SELECT count(*) FROM items').fetchone()[0]>=maximum:raise ValueError('Personal library safety limit reached')
                ident=db.execute('INSERT INTO items(category,title,payload,created_at,updated_at) VALUES(?,?,?,?,?)',(category,payload['title'],encoded(payload),now,now)).lastrowid
            db.execute('INSERT INTO actions(item_id,action,actor,created_at) VALUES(?,?,?,?)',(ident,operation,self.user_id,now))
            keep=max(1,min(1000,int(os.getenv('AZELLA_PERSONAL_VERSION_KEEP','50'))))
            db.execute('DELETE FROM versions WHERE item_id=? AND id NOT IN (SELECT id FROM versions WHERE item_id=? ORDER BY revision DESC,id DESC LIMIT ?)',(ident,ident,keep))
        return self.get(ident)

    def bulk_edit(self, entries):
        """Atomically edit up to 100 records with revision and owner checks."""
        if not isinstance(entries, list) or not 1 <= len(entries) <= 100:
            raise ValueError('Select 1 to 100 records')
        ids = []
        for entry in entries:
            if (not isinstance(entry, dict) or type(entry.get('id')) is not int
                    or entry['id'] <= 0 or type(entry.get('revision')) is not int
                    or entry['revision'] <= 0 or not isinstance(entry.get('payload'), dict)
                    or not entry['payload']):
                raise ValueError('Invalid edit selection')
            ids.append(entry['id'])
        if len(set(ids)) != len(ids):
            raise ValueError('Duplicate selection')
        self.initialize()
        now = time.time()
        with transaction(self.path) as db:
            updates = []
            for entry in entries:
                row = db.execute('SELECT * FROM items WHERE id=?', (entry['id'],)).fetchone()
                if not row or row['deleted_at'] is not None or row['revision'] != entry['revision']:
                    raise ValueError('Selection changed; reload before bulk editing')
                payload = self.validate(row['category'], dict(json.loads(row['payload']), **entry['payload']))
                updates.append((row, payload))
            keep = max(1, min(1000, int(os.getenv('AZELLA_PERSONAL_VERSION_KEEP', '50'))))
            for row, payload in updates:
                db.execute('INSERT INTO versions(item_id,revision,category,payload,state,actor,created_at) VALUES(?,?,?,?,?,?,?)',
                           (row['id'], row['revision'], row['category'], row['payload'], row['state'], self.user_id, now))
                db.execute('UPDATE items SET title=?,payload=?,revision=revision+1,state=?,updated_at=? WHERE id=?',
                           (payload['title'], encoded(payload), 'draft', now, row['id']))
                db.execute('INSERT INTO actions(item_id,action,actor,created_at) VALUES(?,?,?,?)',
                           (row['id'], 'bulk_edit', self.user_id, now))
                db.execute('DELETE FROM versions WHERE item_id=? AND id NOT IN (SELECT id FROM versions WHERE item_id=? ORDER BY revision DESC,id DESC LIMIT ?)',
                           (row['id'], row['id'], keep))
        return dict(updated=len(ids), ids=ids)

    def bulk_create(self, records):
        """Create a bounded spreadsheet-style batch atomically for this owner."""
        if not isinstance(records,list) or not 1 <= len(records) <= 100:
            raise ValueError('Select 1 to 100 records')
        prepared=[]
        for record in records:
            if not isinstance(record,dict) or not isinstance(record.get('payload'),dict):
                raise ValueError('Each record needs category and payload')
            category=record.get('category')
            prepared.append((category,self.validate(category,record['payload'])))
        self.initialize()
        now=time.time()
        ids=[]
        with transaction(self.path) as db:
            maximum=max(1,min(100000,int(os.getenv('AZELLA_PERSONAL_RECORD_LIMIT','10000'))))
            if db.execute('SELECT count(*) FROM items').fetchone()[0]+len(prepared)>maximum:
                raise ValueError('Personal library safety limit reached')
            for category,payload in prepared:
                ident=db.execute('INSERT INTO items(category,title,payload,created_at,updated_at) VALUES(?,?,?,?,?)',
                                 (category,payload['title'],encoded(payload),now,now)).lastrowid
                db.execute('INSERT INTO actions(item_id,action,actor,created_at) VALUES(?,?,?,?)',
                           (ident,'bulk_create',self.user_id,now))
                ids.append(ident)
        return dict(created=len(ids),ids=ids)

    def duplicate(self, ident, *, revision):
        """Copy a live record within the authenticated owner's own library."""
        if type(ident) is not int or ident <= 0 or type(revision) is not int or revision <= 0:
            raise ValueError('Invalid record identity or revision')
        self.initialize()
        now=time.time()
        with transaction(self.path) as db:
            row=db.execute('SELECT * FROM items WHERE id=?',(ident,)).fetchone()
            if not row or row['deleted_at'] is not None:raise ValueError('Record not found or in Recycle Bin')
            if row['revision']!=revision:raise ValueError('Record changed; reload it')
            maximum=max(1,min(100000,int(os.getenv('AZELLA_PERSONAL_RECORD_LIMIT','10000'))))
            if db.execute('SELECT count(*) FROM items').fetchone()[0]>=maximum:
                raise ValueError('Personal library safety limit reached')
            payload=json.loads(row['payload'])
            payload['title']=payload['title']+' (copy)'
            payload=self.validate(row['category'],payload)
            new_id=db.execute('INSERT INTO items(category,title,payload,created_at,updated_at) VALUES(?,?,?,?,?)',
                              (row['category'],payload['title'],encoded(payload),now,now)).lastrowid
            from azella.private_media import copy_references
            copy_references(db,ident,new_id)
            db.execute('INSERT INTO actions(item_id,action,actor,created_at) VALUES(?,?,?,?)',
                       (new_id,'duplicate',self.user_id,now))
        return self.get(new_id)

    def bulk_duplicate(self, entries):
        """Atomically copy selected live records in the verified owner's library."""
        if not isinstance(entries,list) or not 1<=len(entries)<=100:
            raise ValueError('Select 1 to 100 records')
        ids=[]
        for item in entries:
            if not isinstance(item,dict) or type(item.get('id')) is not int or item['id']<=0 or type(item.get('revision')) is not int or item['revision']<=0:
                raise ValueError('Invalid selection')
            ids.append(item['id'])
        if len(set(ids))!=len(ids):raise ValueError('Duplicate selection')
        self.initialize()
        now=time.time()
        created=[]
        with transaction(self.path) as db:
            maximum=max(1,min(100000,int(os.getenv('AZELLA_PERSONAL_RECORD_LIMIT','10000'))))
            if db.execute('SELECT count(*) FROM items').fetchone()[0]+len(entries)>maximum:
                raise ValueError('Personal library safety limit reached')
            originals=[]
            for item in entries:
                row=db.execute('SELECT * FROM items WHERE id=?',(item['id'],)).fetchone()
                if not row or row['deleted_at'] is not None or row['revision']!=item['revision']:
                    raise ValueError('Selection changed; reload before bulk duplication')
                payload=json.loads(row['payload'])
                payload['title']=payload['title']+' (copy)'
                originals.append((row['id'],row['category'],self.validate(row['category'],payload)))
            for original_id,category,payload in originals:
                ident=db.execute('INSERT INTO items(category,title,payload,created_at,updated_at) VALUES(?,?,?,?,?)',
                                 (category,payload['title'],encoded(payload),now,now)).lastrowid
                from azella.private_media import copy_references
                copy_references(db,original_id,ident)
                db.execute('INSERT INTO actions(item_id,action,actor,created_at) VALUES(?,?,?,?)',
                           (ident,'duplicate',self.user_id,now))
                created.append(ident)
        return dict(duplicated=len(created),ids=created)

    def bulk_trash(self, entries):
        """Atomically move a bounded, revision-checked selection to the owner's bin."""
        if not isinstance(entries,list) or not 1<=len(entries)<=100:
            raise ValueError('Select 1 to 100 records')
        ids=[]
        for item in entries:
            if not isinstance(item,dict) or type(item.get('id')) is not int or item['id']<=0 or type(item.get('revision')) is not int or item['revision']<=0:
                raise ValueError('Invalid selection')
            ids.append(item['id'])
        if len(set(ids))!=len(ids):raise ValueError('Duplicate selection')
        self.initialize()
        now=time.time()
        with transaction(self.path) as db:
            for item in entries:
                row=db.execute('SELECT revision,deleted_at FROM items WHERE id=?',(item['id'],)).fetchone()
                if not row or row['deleted_at'] is not None or row['revision']!=item['revision']:
                    raise ValueError('Selection changed; reload before bulk deletion')
            for item in entries:
                row=db.execute('SELECT category,payload,state FROM items WHERE id=?',(item['id'],)).fetchone()
                db.execute('INSERT INTO versions(item_id,revision,category,payload,state,actor,created_at) VALUES(?,?,?,?,?,?,?)',
                           (item['id'],item['revision'],row['category'],row['payload'],row['state'],self.user_id,now))
                db.execute("UPDATE items SET deleted_at=?,revision=revision+1,updated_at=? WHERE id=?",(now,now,item['id']))
                db.execute('INSERT INTO actions(item_id,action,actor,created_at) VALUES(?,?,?,?)',
                           (item['id'],'trash',self.user_id,now))
                keep=max(1,min(1000,int(os.getenv('AZELLA_PERSONAL_VERSION_KEEP','50'))))
                db.execute('DELETE FROM versions WHERE item_id=? AND id NOT IN (SELECT id FROM versions WHERE item_id=? ORDER BY revision DESC,id DESC LIMIT ?)',
                           (item['id'],item['id'],keep))
        return dict(trashed=len(entries),ids=ids)

    def bulk_restore(self, entries):
        """Restore selected trashed records atomically with revision checks."""
        if not isinstance(entries,list) or not 1<=len(entries)<=100:
            raise ValueError('Select 1 to 100 records')
        ids=[]
        for item in entries:
            if not isinstance(item,dict) or type(item.get('id')) is not int or item['id']<=0 or type(item.get('revision')) is not int or item['revision']<=0:
                raise ValueError('Invalid selection')
            ids.append(item['id'])
        if len(set(ids))!=len(ids):raise ValueError('Duplicate selection')
        self.initialize()
        now=time.time()
        with transaction(self.path) as db:
            for item in entries:
                row=db.execute('SELECT revision,deleted_at FROM items WHERE id=?',(item['id'],)).fetchone()
                if not row or row['deleted_at'] is None or row['revision']!=item['revision']:
                    raise ValueError('Selection changed; reload before bulk restoration')
            for item in entries:
                row=db.execute('SELECT category,payload,state FROM items WHERE id=?',(item['id'],)).fetchone()
                db.execute('INSERT INTO versions(item_id,revision,category,payload,state,actor,created_at) VALUES(?,?,?,?,?,?,?)',
                           (item['id'],item['revision'],row['category'],row['payload'],row['state'],self.user_id,now))
                db.execute("UPDATE items SET deleted_at=NULL,revision=revision+1,updated_at=? WHERE id=?",(now,item['id']))
                db.execute('INSERT INTO actions(item_id,action,actor,created_at) VALUES(?,?,?,?)',
                           (item['id'],'restore',self.user_id,now))
                keep=max(1,min(1000,int(os.getenv('AZELLA_PERSONAL_VERSION_KEEP','50'))))
                db.execute('DELETE FROM versions WHERE item_id=? AND id NOT IN (SELECT id FROM versions WHERE item_id=? ORDER BY revision DESC,id DESC LIMIT ?)',
                           (item['id'],item['id'],keep))
        return dict(restored=len(entries),ids=ids)

    def history(self,ident):
        if not self.get(ident):raise ValueError('Record not found')
        with reading(self.path) as db:
            return [dict(r,payload=json.loads(r['payload'])) for r in db.execute('SELECT * FROM versions WHERE item_id=? ORDER BY revision DESC LIMIT 100',(int(ident),))]

    def export(self):
        if not self.path.is_file():return []
        self.initialize()
        with reading(self.path) as db:return [self._row(r) for r in db.execute('SELECT * FROM items ORDER BY id')]

    def prune(self,now=None,retention_days=30):
        if type(retention_days) is not int or not 1<=retention_days<=3650:raise ValueError('Invalid retention')
        if not self.path.is_file():return 0
        self.initialize()
        cutoff=(time.time() if now is None else float(now))-retention_days*86400
        with transaction(self.path) as db:
            ids=[r[0] for r in db.execute('SELECT id FROM items WHERE deleted_at<?',(cutoff,))]
            for ident in ids:
                db.execute('DELETE FROM versions WHERE item_id=?',(ident,));db.execute('DELETE FROM items WHERE id=?',(ident,))
                db.execute('INSERT INTO actions(item_id,action,actor,created_at) VALUES(?,?,?,?)',(ident,'retention_purge',self.user_id,time.time()))
            return len(ids)


def export_personal_library(root,user_id):
    library=PersonalLibrary(root,user_id)
    value={'items':library.export(),'versions':[],'actions':[]}
    if library.path.is_file():
        library.initialize()
        with reading(library.path) as db:
            value['versions']=[dict(r,payload=json.loads(r['payload'])) for r in db.execute('SELECT * FROM versions ORDER BY id')]
            value['actions']=[dict(r) for r in db.execute('SELECT * FROM actions ORDER BY id')]
    return value



def export_personal_csv(root,user_id):
    """Export own active records as UTF-8 CSV with spreadsheet formula escaping."""
    import csv
    import io
    lib=PersonalLibrary(root,user_id)
    columns=('category','title','description','year','author','genres','tags','source')
    output=io.StringIO(newline='')
    writer=csv.writer(output)
    writer.writerow(columns)
    for row in lib.export():
        if row['deleted_at'] is not None:continue
        payload=row['payload']
        def cell(value):
            if isinstance(value,(list,dict)):value=json.dumps(value,ensure_ascii=False)
            if value is None:return ''
            value=str(value)
            if value.lstrip().startswith(('=','+','-','@',chr(9),chr(13))):
                return "'"+value
            return value
        writer.writerow([cell(row['category'])]+[cell(payload.get(key,'')) for key in columns[1:]])
    return chr(0xfeff)+output.getvalue()


def erase_personal_library(root,user_id):
    """Used only by the reauthenticated, audited account deletion workflow."""
    path=database(root,user_id)
    if not path.is_file():return 0
    # Connections are short-lived. Owner deletion revokes admission beforehand.
    with reading(path) as db:
        owner=db.execute("SELECT value FROM meta WHERE key='owner'").fetchone()
        if not owner or owner[0]!=str(user_id):raise PermissionError('Library identity mismatch')
        count=db.execute('SELECT count(*) FROM items').fetchone()[0]
        digests=[r[0] for r in db.execute('SELECT digest FROM private_media')] if db.execute("SELECT 1 FROM sqlite_master WHERE name='private_media'").fetchone() else []
    path.unlink()
    for suffix in ('-wal','-shm','-journal'):
        side=Path(str(path)+suffix)
        if side.is_symlink():raise ValueError('Unsafe SQLite sidecar')
        side.unlink(missing_ok=True)
    from azella.quota_context import release_storage
    for digest in digests:release_storage(root,f'personal:{user_id}:{digest}')
    return count


def preview_import(library,filename,source,*,mapping=None):
    from azella.private_import_jobs import preview
    return preview(library,filename,source,mapping=mapping)


def apply_import(library,token,*,confirmed=False):
    from azella.private_import_jobs import apply
    return apply(library,token,confirmed=confirmed)
