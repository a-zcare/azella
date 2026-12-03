"""Idempotent three-way catalog bridge. Existing SQLite IDs and user relations survive."""
import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import uuid

from azella.studio.domain import validate_item


def encoded(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),default=str)


def clean(payload):
    return {k:v for k,v in payload.items() if not k.startswith('_studio')}


def checksum(row):
    from azella.studio.domain import strings
    payload={k:v for k,v in clean(json.loads(row['payload'])).items() if v not in ('',None,[],{})}
    payload.pop('category',None);payload.pop('title',None)
    if payload.get('tags'):payload['tags']=sorted(strings(payload['tags']))
    return hashlib.sha256(encoded([row['category'],row['title'],payload]).encode()).hexdigest()


def from_bot(row):
    payload=json.loads(row['payload'])
    original=payload.get('_studio_kind',row['category'])
    compatible={'anime':'movie','article':'book'}.get(original,original if original in ('movie','series','book','recipe','place') else 'book')
    kind=original if compatible==row['category'] else row['category']
    return validate_item(dict(kind=kind,title=row['title'],
        description=str(payload.get('description','')),attributes=clean(payload),tags=payload.get('tags',[]),
        sources=payload.get('_studio_sources',[])))


def reviewed(row):
    return row.get('lifecycle') in ('approved','published') and row.get('review_revision')==row['revision']


def to_bot(row,tags):
    kind={'anime':'movie','article':'book'}.get(row['kind'],row['kind'])
    if kind not in ('movie','series','book','place','recipe'):
        kind='book'
    payload=dict(row['attributes'],title=row['title'],description=row['description'],tags=tags)
    if row['kind']=='recipe' and isinstance(payload.get('steps'),list):
        payload['steps']='\n'.join(map(str,payload['steps']))
    # Established cards expect string values, while Studio keeps the structured originals.
    from azella_core.core import CARD_SCHEMAS
    for key,_ in CARD_SCHEMAS[kind]:
        value=payload.get(key)
        if isinstance(value,list):payload[key]=', '.join(map(str,value))
        elif isinstance(value,dict):payload[key]=encoded(value)
        elif value is None:payload[key]=''
        elif not isinstance(value,str):payload[key]=str(value)
    if kind=='recipe' and payload.get('ingredients'):
        from azella.recipes import normalize_recipe
        payload=normalize_recipe(payload)
    if row['attributes'].get('runtime_minutes') and not payload.get('runtime'):
        payload['runtime']=str(row['attributes']['runtime_minutes'])+' мин'
    payload.update(category=kind,_studio_id=row['id'],_studio_kind=row['kind'],
                   _studio_sources=row['sources'],_studio_archived=row['archived'])
    return dict(category=kind,title=row['title'],payload=encoded(payload))


def initialize(database):
    from azella.backup import backup,readonly
    with closing(readonly(database)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='studio_sync_meta'").fetchone():
            if db.execute("SELECT value FROM studio_sync_meta WHERE key='source'").fetchone():return
    path=Path(database)
    backup(path,path.parent/'backups'/('pre-studio-sync-'+uuid.uuid4().hex+'.sqlite3'))
    with closing(sqlite3.connect(path,timeout=5)) as db:
        with db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS studio_sync_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
            db.execute('INSERT OR IGNORE INTO studio_sync_meta VALUES(?,?)',('source',uuid.uuid4().hex))


def sync_once(repo,database):
    if not Path(database).is_file():
        return {'status':'no_sqlite','processed':0,'conflicts':0}
    initialize(database)
    with closing(sqlite3.connect(database,timeout=5)) as local,repo.connection() as db:
        local.row_factory=sqlite3.Row
        source=local.execute("SELECT value FROM studio_sync_meta WHERE key='source'").fetchone()[0]
        # Transaction-level mutex is shared by Studio and bot workers.
        if not db.execute('SELECT pg_try_advisory_xact_lock(1891700140) AS locked').fetchone()['locked']:
            return {'status':'busy','processed':0,'conflicts':0}
        links={r['sqlite_id']:r for r in db.execute('SELECT * FROM studio_sync_links WHERE source=%s',(source,))}
        sqlite_rows={r['id']:dict(r) for r in local.execute('SELECT * FROM items')}
        pg_rows={r['id']:r for r in db.execute('SELECT * FROM studio_items ORDER BY id')}
        legacy={r['legacy_id']:r for r in pg_rows.values() if r['legacy_id'] is not None}
        tags={}
        for r in db.execute('SELECT it.item_id,t.name FROM studio_item_tags it JOIN studio_tags t ON t.id=it.tag_id'):
            tags.setdefault(r['item_id'],[]).append(r['name'])
        managed_images={r['item_id']:r['digest'] for r in db.execute("SELECT DISTINCT ON (im.item_id) im.item_id,m.digest FROM studio_item_media im JOIN studio_media m ON m.id=im.media_id JOIN studio_items i ON i.id=im.item_id WHERE m.mime IN ('image/jpeg','image/png','image/webp') ORDER BY im.item_id,(m.id=i.primary_media_id) DESC NULLS LAST,m.id")}
        def project(remote,values):
            result=to_bot(remote,values);payload=json.loads(result['payload'])
            payload.pop('_studio_media_digest',None)
            if remote['id'] in managed_images:payload['_studio_media_digest']=managed_images[remote['id']]
            result['payload']=encoded(payload)
            return result

        report={'status':'ok','processed':0,'conflicts':0,'deleted_skipped':0}
        tombstones={r['sqlite_id'] for r in db.execute('SELECT sqlite_id FROM studio_sync_tombstones WHERE source=%s',(source,))}

        def conflict(localrow,remote,reason):
            db.execute('''INSERT INTO studio_sync_conflicts(source,sqlite_id,item_id,sqlite_hash,revision,details)
                VALUES(%s,%s,%s,%s,%s,%s::jsonb) ON CONFLICT(source,sqlite_id) DO UPDATE SET
                sqlite_hash=excluded.sqlite_hash,revision=excluded.revision,details=excluded.details,resolution=NULL''',
                (source,localrow['id'],remote['id'],checksum(localrow),remote['revision'],encoded({'reason':reason,'telegram':from_bot(localrow),'studio':remote})))
            report['conflicts']+=1

        for sqlite_id,localrow in sqlite_rows.items():
            if sqlite_id in tombstones:
                report['deleted_skipped']+=1;continue
            created_from_source=False
            link=links.get(sqlite_id)
            try:
                payload=json.loads(localrow['payload'])
                if not isinstance(payload,dict):raise ValueError('Not an object')
                if payload.get('_studio_group_trashed_at'):continue
            except (ValueError,TypeError):
                report['invalid_rows']=report.get('invalid_rows',0)+1
                continue
            remote=pg_rows.get(link['item_id'] if link else payload.get('_studio_id')) or legacy.get(sqlite_id)
            if link and remote and payload.get('_studio_id')==remote['id'] and checksum(localrow)==link['sqlite_hash'] and remote['revision']==link['revision'] and bool(payload.get('_studio_archived'))==bool(remote['archived']) and payload.get('_studio_media_digest')==managed_images.get(remote['id']):
                report['processed']+=1
                continue
            try:raw=from_bot(localrow)
            except (ValueError,TypeError):
                report['invalid_rows']=report.get('invalid_rows',0)+1;continue
            if remote is None:
                # A durable projection pointing at an absent Studio ID is a
                # deletion, never permission to resurrect a legacy card.
                if payload.get('_studio_id') is not None or link or db.execute('SELECT 1 FROM studio_deleted_identities WHERE identity=%s',(raw['identity'],)).fetchone():
                    db.execute("INSERT INTO studio_sync_tombstones(source,sqlite_id,item_id,identity,reason) VALUES(%s,%s,%s,%s,'missing_studio_projection') ON CONFLICT DO NOTHING",(source,sqlite_id,payload.get('_studio_id'),raw['identity']))
                    report['deleted_skipped']+=1;continue
                ident=repo._put(db,raw,legacy_id=sqlite_id,preserve_duplicates=False)
                created_from_source=ident is not None
                if created_from_source:
                    # SQLite items have already passed the bot's existing moderation.
                    db.execute("UPDATE studio_items SET lifecycle=CASE WHEN archived THEN 'archived' ELSE 'approved' END,review_revision=revision WHERE id=%s",(ident,))
                remote=db.execute('SELECT * FROM studio_items WHERE id=%s',(ident,)).fetchone() if ident else db.execute('SELECT * FROM studio_items WHERE identity=%s',(raw['identity'],)).fetchone()
                pg_rows[remote['id']]=remote;tags[remote['id']]=raw['tags']
            remote=db.execute('SELECT * FROM studio_items WHERE id=%s FOR UPDATE',(remote['id'],)).fetchone()
            tags[remote['id']]=[r['name'] for r in db.execute('SELECT t.name FROM studio_tags t JOIN studio_item_tags it ON it.tag_id=t.id WHERE it.item_id=%s',(remote['id'],))]
            projected=project(remote,tags.get(remote['id'],[]))
            local_hash=checksum(localrow)
            pg_hash=checksum(projected)
            if not link and local_hash==pg_hash and db.execute('SELECT 1 FROM studio_sync_links WHERE source=%s AND item_id=%s AND sqlite_id<>%s',(source,remote['id'],sqlite_id)).fetchone():
                db.execute("INSERT INTO studio_sync_tombstones(source,sqlite_id,item_id,identity,reason) VALUES(%s,%s,%s,%s,'duplicate_projection') ON CONFLICT DO NOTHING",(source,sqlite_id,remote['id'],raw['identity']))
                report['deleted_skipped']+=1;continue
            decision=None
            pending=db.execute('SELECT * FROM studio_sync_conflicts WHERE source=%s AND sqlite_id=%s',(source,sqlite_id)).fetchone()
            if pending and pending['sqlite_hash']==local_hash and pending['revision']==remote['revision']:
                decision=pending['resolution']
            local_changed=bool(link and local_hash!=link['sqlite_hash'])
            remote_changed=bool(link and remote['revision']!=link['revision'])
            if not link and local_hash!=pg_hash and remote['revision']>1 and not decision:
                conflict(localrow,remote,'initial_versions_differ');continue
            if link and local_changed and remote_changed and local_hash!=pg_hash and not decision:
                conflict(localrow,remote,'both_changed');continue
            if remote.get('trashed_at') is not None and (decision=='telegram' or (local_changed and not remote_changed)):
                conflict(localrow,remote,'recycle_requires_restore');continue
            # Studio drafts may be compared for conflicts, but must never replace
            # a previously approved Telegram card or create a new visible one.
            # Only an explicit admin resolution may choose a divergent bot copy.
            if not reviewed(remote) and not remote['archived'] and remote.get('trashed_at') is None and not created_from_source and decision!='telegram':
                if local_changed:conflict(localrow,remote,'review_required')
                report['awaiting_review']=report.get('awaiting_review',0)+1
                continue
            if decision=='telegram' or (local_changed and not remote_changed):
                # Preserve external provenance and Studio-only attributes when a bot card changes.
                attributes=dict(remote['attributes'])
                previous_projection=clean(json.loads(projected['payload']))
                for key,value in raw['attributes'].items():
                    if value!=previous_projection.get(key):attributes[key]=value
                for key,value in (('title',raw['title']),('description',raw['description'])):
                    if key in attributes:attributes[key]=value
                if link and decision != 'telegram' and remote['kind'] == raw['kind'] == 'recipe':
                    from azella.recipe_ui import CATEGORY_ALIASES

                    category_aliases = set().union(*CATEGORY_ALIASES.values())
                    studio_categories = {
                        tag for tag in tags[remote['id']]
                        if tag.lstrip('#').casefold() in category_aliases
                    }
                    raw['tags'] = sorted(set(raw['tags']) | studio_categories)
                from azella.studio.content_tools import snapshot
                db.execute('INSERT INTO studio_item_versions(item_id,revision,snapshot,user_id) VALUES(%s,%s,%s::jsonb,NULL)',(remote['id'],remote['revision'],json.dumps(snapshot(db,remote['id']),default=str)))
                candidate=validate_item(dict(raw,attributes=attributes))
                if db.execute('SELECT 1 FROM studio_items WHERE identity=%s AND id<>%s',(candidate['identity'],remote['id'])).fetchone():
                    from azella.studio.domain import separate_entry
                    candidate=separate_entry(candidate)
                attributes=candidate['attributes'];raw['identity']=candidate['identity']
                db.execute('''UPDATE studio_items SET kind=%s,title=%s,description=%s,attributes=%s::jsonb,
                    identity=%s,editorial_state='draft',revision=revision+1,updated_at=now() WHERE id=%s''',
                    (raw['kind'],raw['title'],raw['description'],encoded(attributes),raw['identity'],remote['id']))
                db.execute('DELETE FROM studio_item_tags WHERE item_id=%s',(remote['id'],))
                for tag in raw['tags']:
                    tag_id=db.execute('INSERT INTO studio_tags(name) VALUES(%s) ON CONFLICT(name) DO UPDATE SET name=excluded.name RETURNING id',(tag,)).fetchone()['id']
                    db.execute('INSERT INTO studio_item_tags VALUES(%s,%s)',(remote['id'],tag_id))
                tags[remote['id']]=raw['tags']
                db.execute("UPDATE studio_items SET lifecycle='approved',review_revision=revision,reviewed_by=NULL WHERE id=%s",(remote['id'],))
                remote=db.execute('SELECT * FROM studio_items WHERE id=%s',(remote['id'],)).fetchone()
                projected=project(remote,raw['tags'])
            elif not link and local_hash!=pg_hash and not decision and not created_from_source:
                # A new source must never silently merge a different same-name record.
                conflict(localrow,remote,'identity_collision');continue
            with local:
                changed=local.execute('UPDATE items SET category=?,title=?,payload=? WHERE id=? AND payload=? AND title=?',
                    (projected['category'],projected['title'],projected['payload'],sqlite_id,localrow['payload'],localrow['title'])).rowcount
            if not changed:
                # Retry on the next tick; SQLite editor won the compare-and-swap.
                continue
            if pending and decision:
                repo.audit(db,None,'sync_conflict_resolved',{'resolution':decision,'item_id':remote['id'],'preserved_versions':pending['details']})
            db.execute('''INSERT INTO studio_sync_links VALUES(%s,%s,%s,%s,%s)
                ON CONFLICT(source,sqlite_id) DO UPDATE SET item_id=excluded.item_id,sqlite_hash=excluded.sqlite_hash,revision=excluded.revision''',
                (source,sqlite_id,remote['id'],checksum(projected),remote['revision']))
            db.execute('DELETE FROM studio_sync_conflicts WHERE source=%s AND sqlite_id=%s',(source,sqlite_id))
            report['processed']+=1
        linked={r['item_id'] for r in db.execute('SELECT item_id FROM studio_sync_links WHERE source=%s',(source,))}
        # SQLite commits carry the Studio ID, so a crash before PostgreSQL commit is recoverable.
        represented=set()
        for r in sqlite_rows.values():
            try:
                value=json.loads(r['payload'])
                if isinstance(value,dict):represented.add(value.get('_studio_id'))
            except (ValueError,TypeError):pass
        for ident,remote in pg_rows.items():
            if ident in linked or ident in represented or remote['archived'] or remote.get('trashed_at') is not None or not reviewed(remote):
                continue
            projected=project(remote,tags.get(ident,[]))
            with local:
                cur=local.execute('INSERT INTO items(category,title,payload) VALUES(?,?,?)',(projected['category'],projected['title'],projected['payload']))
                sqlite_id=cur.lastrowid
            db.execute('INSERT INTO studio_sync_links VALUES(%s,%s,%s,%s,%s)',(source,sqlite_id,ident,checksum(projected),remote['revision']))
            report['processed']+=1
        db.execute('''INSERT INTO studio_operational_state(key,value) VALUES('sync',%s::jsonb)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()''',(encoded(report),))
        return report


async def sync_worker(repo,database,ensure_schema=True):
    import logging
    ready=not ensure_schema
    while True:
        try:
            if not ready:
                await asyncio.to_thread(repo.migrate)
                ready=True
            from azella.modules import enabled
            if await asyncio.to_thread(enabled,'sync',database):
                await asyncio.to_thread(sync_once,repo,database)
            from azella.studio.operations import heartbeat
            await asyncio.to_thread(heartbeat,repo,'sync')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.getLogger('studio').error('catalog_sync_failed %s',type(exc).__name__)
            def report_error():
                with repo.connection() as db:
                    db.execute("INSERT INTO studio_operational_state(key,value) VALUES('sync','{\"status\":\"error\"}') ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()")
            try:await asyncio.to_thread(report_error)
            except Exception:pass
        await asyncio.sleep(15)
