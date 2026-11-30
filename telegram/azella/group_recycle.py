"""Recoverable group deletion; no cascading removal of shared references."""
import asyncio
import hashlib
import json
import os
import time
from pathlib import Path
from azella_core.catalog import encoded
from azella_core.catalog_storage import reading, transaction
from azella import workspace_config as config

TRASHED = '_studio_group_trashed_at'
PREVIOUS = '_studio_group_previous_archived'

def fingerprint(payload):
    return hashlib.sha256(payload.encode()).hexdigest()

def record(row):
    value=dict(row)
    value['fingerprint']=fingerprint(value['payload'])
    return value

def change_in_transaction(db,actor,scope,ident,operation,expected,confirmed=False):
    if operation not in ('trash','restore') or confirmed is not True:
        raise ValueError('Подтверди удаление или восстановление')
    row=db.execute('SELECT * FROM items WHERE id=?',(ident,)).fetchone()
    if not row or fingerprint(row['payload'])!=expected:
        raise ValueError('Карточка изменилась. Обнови список.')
    payload=json.loads(row['payload'])
    if operation=='trash':
        if payload.get(TRASHED):raise ValueError('Карточка уже в корзине')
        payload[TRASHED]=time.time();payload[PREVIOUS]=bool(payload.get('_studio_archived'))
        payload['_studio_archived']=True
    else:
        if not payload.get(TRASHED):raise ValueError('Карточка не в корзине')
        payload['_studio_archived']=payload.pop(PREVIOUS,False);payload.pop(TRASHED)
    db.execute('INSERT INTO catalog_versions(item_id,category,title,payload,reason,actor_id) VALUES(?,?,?,?,?,?)',
        (ident,row['category'],row['title'],row['payload'],'studio_group_'+operation,actor))
    db.execute('UPDATE items SET payload=? WHERE id=?',(encoded(payload),ident))
    db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)',
        ('studio_group_'+operation,actor,encoded(dict(scope=scope,item_id=ident))))
    return dict(id=ident,operation=operation)

def change(path,actor,scope,ident,operation,expected,confirmed=False):
    with transaction(path) as db:
        return change_in_transaction(db,actor,scope,ident,operation,expected,confirmed)

def _jobs(control,scope,ident,operation):
    config.initialize(control)
    if operation=='trash':
        # Old jobs did not carry item IDs: do not guess which uncertain send is safe.
        if control.execute("SELECT 1 FROM workspace_jobs WHERE scope=? AND status IN ('attempted','uncertain') AND (item_id=? OR item_id IS NULL) LIMIT 1",(scope,ident)).fetchone():
            raise ValueError('Сначала сверь незавершённую публикацию в Telegram')

def managed_change(root,path,actor,scope,ident,operation,expected,confirmed=False):
    # Hold the control writer lock until item mutation and pending cancellation
    # finish. Delivery acquires this same lock before claiming a publication.
    with transaction(root) as control:
        _jobs(control,scope,ident,operation)
        if Path(root).resolve()==Path(path).resolve():
            value=change_in_transaction(control,actor,scope,ident,operation,expected,confirmed)
        else:
            value=change(path,actor,scope,ident,operation,expected,confirmed)
        if operation in ('trash','restore'):
            control.execute("UPDATE workspace_jobs SET status='cancelled' WHERE scope=? AND status IN ('draft','approved','expired') AND (item_id=? OR item_id IS NULL)",(scope,ident))
        return value

def listing(path,offset=0):
    if type(offset) is not int or not 0<=offset<=100000:raise ValueError('Неверная страница')
    with reading(path) as db:
        rows=db.execute("SELECT * FROM items WHERE json_valid(payload) AND json_extract(payload,'$._studio_group_trashed_at') IS NOT NULL ORDER BY id DESC LIMIT 101 OFFSET ?",(offset,)).fetchall()
    return dict(rows=[record(r) for r in rows[:100]],has_more=len(rows)>100,retention_days=30)

def history(path,ident):
    with reading(path) as db:
        current=db.execute('SELECT * FROM items WHERE id=?',(ident,)).fetchone()
        if not current:raise ValueError('Карточка не найдена')
        rows=db.execute('SELECT * FROM catalog_versions WHERE item_id=? ORDER BY id DESC LIMIT 100',(ident,)).fetchall()
        now=json.loads(current['payload'])
        return dict(item=record(current),versions=[dict(r,changes=[dict(field=k,before=json.loads(r['payload']).get(k),after=now.get(k)) for k in sorted(set(json.loads(r['payload']))|set(now)) if json.loads(r['payload']).get(k)!=now.get(k)]) for r in rows])

def restore_version(path,actor,scope,ident,version,expected,confirmed=False):
    if confirmed is not True:raise ValueError('Подтверди восстановление версии')
    with transaction(path) as db:
        current=db.execute('SELECT * FROM items WHERE id=?',(ident,)).fetchone()
        old=db.execute('SELECT * FROM catalog_versions WHERE id=? AND item_id=?',(version,ident)).fetchone()
        if not current or not old or fingerprint(current['payload'])!=expected:raise ValueError('Карточка изменилась')
        before=json.loads(current['payload']);payload=json.loads(old['payload'])
        # Version restore cannot resurrect trash or change bridge ownership.
        for key in set(before)|set(payload):
            if key.startswith('_studio'):
                if key in before:payload[key]=before[key]
                else:payload.pop(key,None)
        db.execute('INSERT INTO catalog_versions(item_id,category,title,payload,reason,actor_id) VALUES(?,?,?,?,?,?)',(ident,current['category'],current['title'],current['payload'],'studio_group_restore_version',actor))
        db.execute('UPDATE items SET category=?,title=?,payload=? WHERE id=?',(old['category'],payload.get('title',old['title']),encoded(payload),ident))
        db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)',('studio_group_restore_version',actor,encoded(dict(scope=scope,item_id=ident,version=version))))
    return dict(id=ident)

def purge(path,now=None,*,root=None,scope=None):
    if os.getenv('STUDIO_RECYCLE_PURGE_ENABLED','false').lower()!='true':return dict(deleted=0)
    now=now or time.time();deleted=0;pending=set()
    if root and Path(root).resolve()!=Path(path).resolve():
        with transaction(root) as control:
            config.initialize(control)
            jobs=control.execute("SELECT item_id FROM workspace_jobs WHERE scope=? AND status IN ('draft','approved','attempted','uncertain')",(scope,)).fetchall()
            if any(r['item_id'] is None for r in jobs):return dict(deleted=0)
            pending={r['item_id'] for r in jobs}
    with transaction(path) as db:
        rows=db.execute("SELECT * FROM items WHERE json_valid(payload) AND json_extract(payload,'$._studio_group_trashed_at')<? LIMIT 100",(now-30*86400,)).fetchall()
        tables=[r['name'] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for row in rows:
            payload=json.loads(row['payload'])
            if row['id'] in pending:continue
            if any(payload.get(k) for k in ('_studio_id','images','image_url','photo_file_id')):continue
            protected=False
            for table in tables:
                if table in ('items','catalog_versions'):continue
                # Only introspected SQLite identifiers are used in SQL.
                safe='"'+table.replace('"','""')+'"'
                columns={r['name'] for r in db.execute('PRAGMA table_info('+safe+')')}
                if 'item_id' in columns and db.execute('SELECT 1 FROM '+safe+' WHERE item_id=? LIMIT 1',(row['id'],)).fetchone():protected=True;break
                for fk in db.execute('PRAGMA foreign_key_list('+safe+')'):
                    if fk['table']=='items':
                        column='"'+fk['from'].replace('"','""')+'"'
                        if db.execute('SELECT 1 FROM '+safe+' WHERE '+column+'=? LIMIT 1',(row['id'],)).fetchone():protected=True;break
                if protected:break
            if protected:continue
            db.execute('DELETE FROM catalog_versions WHERE item_id=?',(row['id'],))
            db.execute('DELETE FROM items WHERE id=?',(row['id'],));deleted+=1
        if deleted:db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,NULL,?)',('studio_group_retention',encoded(dict(deleted=deleted))))
    return dict(deleted=deleted)

async def retention_worker(root,primary=0):
    from azella.group_workspaces import groups,database
    while True:
        try:
            for group in await asyncio.to_thread(groups,root,primary):
                path=database(root,group['scope'],primary)
                if Path(path).is_file():await asyncio.to_thread(purge,path,root=root,scope=group['scope'])
        except asyncio.CancelledError:raise
        except Exception:pass
        await asyncio.sleep(3600)
