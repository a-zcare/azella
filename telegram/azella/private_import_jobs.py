"""Reviewed private imports: bounded batches, durable leases and row receipts."""
import asyncio
import hashlib
import json
import secrets
import sqlite3
import time
from pathlib import Path

from azella_core.catalog import encoded
from azella_core.catalog_storage import transaction, reading
from azella.jobs import JobQueue, queue_path, worker
from azella.personal_libraries import PersonalLibrary

KIND='private-library-import'
MAX_ROWS=2000
MAX_BYTES=12*1024*1024
BATCH=50
DDL='''CREATE TABLE IF NOT EXISTS private_import_plans(
 token TEXT PRIMARY KEY,created REAL NOT NULL,report TEXT NOT NULL,job_id INTEGER,
 accepted REAL,cursor INTEGER NOT NULL DEFAULT 0);
 CREATE TABLE IF NOT EXISTS private_import_rows(
 token TEXT NOT NULL,row_no INTEGER NOT NULL,result TEXT NOT NULL,PRIMARY KEY(token,row_no));'''


def initialize(library):
    library.initialize()
    with sqlite3.connect(library.path) as db:db.executescript(DDL)


def _identity(category,payload):
    from azella.studio.domain import normalized
    return category,normalized(payload.get('title','')),str(payload.get('year') or ''),normalized(payload.get('author') or '')


def _known(db):
    # Read only duplicate keys: descriptions can be large on a 1 GB VM.
    return {_identity(r['category'],dict(title=r['title'],year=r['year'],author=r['author']))
            for r in db.execute("SELECT category,title,json_extract(payload,'$.year') AS year,json_extract(payload,'$.author') AS author FROM items")}


def preview(library,filename,source,*,mapping=None):
    from azella.studio.domain import read_import
    if not isinstance(filename,str) or Path(filename).suffix.lower() not in ('.csv','.json'):raise ValueError('CSV or JSON required')
    if not isinstance(source,bytes):raise ValueError('Import content must be bytes')
    if not 0<len(source)<=MAX_BYTES:raise ValueError('Private import: maximum 12 MiB')
    if mapping is not None and (not isinstance(mapping,dict) or len(mapping)>30 or any(not isinstance(k,str) or not isinstance(v,str) or len(k)>100 or len(v)>100 for k,v in mapping.items())):raise ValueError('Invalid field mapping')
    if filename.lower().endswith('.json'):
        parsed=json.loads(source.decode('utf-8-sig'))
        if isinstance(parsed,dict):
            if parsed.get('schema')!='azella.personal.v1':raise ValueError('Unsupported personal library export schema')
            records=parsed.get('records')
            if not isinstance(records,list) or len(records)>MAX_ROWS:raise ValueError('Private import: maximum 2000 records')
            converted=[]
            for record in records:
                if not isinstance(record,dict) or not isinstance(record.get('payload'),dict):raise ValueError('Invalid exported record')
                converted.append(dict(record['payload'],category=record.get('category')))
            source=json.dumps(converted).encode()
    rows=read_import(filename,source)
    initialize(library)
    with reading(library.path) as db:known=_known(db)
    report=[]
    for index,raw in enumerate(rows):
        try:
            row={**raw,**{destination:raw.get(origin,'') for destination,origin in (mapping or {}).items()}}
            category=row.get('category',row.get('kind',''))
            payload=row.get('payload') or row
            if not isinstance(payload,dict):raise ValueError('Object required')
            attrs=payload.get('attributes',{})
            if isinstance(attrs,str):attrs=json.loads(attrs or '{}')
            if not isinstance(attrs,dict):raise ValueError('Invalid category attributes')
            payload={**attrs,**{k:v for k,v in payload.items() if k not in ('kind','category','attributes','identity','id','revision','created_at','updated_at','state','deleted_at')}}
            value=library.validate(category,payload)
            key=_identity(category,value)
            report.append(dict(row=index+1,status='probable_duplicate' if key in known else 'ready',category=category,payload=value))
            known.add(key)
        except (ValueError,TypeError,KeyError) as exc:
            report.append(dict(row=index+1,status='error',error=str(exc)[:200]))
    token=secrets.token_urlsafe(24)
    with transaction(library.path) as db:
        expired=[r[0] for r in db.execute('SELECT token FROM private_import_plans WHERE accepted IS NULL AND created<?',(time.time()-900,))]
        for old in expired:
            db.execute('DELETE FROM private_import_rows WHERE token=?',(old,))
            db.execute('DELETE FROM private_import_plans WHERE token=?',(old,))
        db.execute('INSERT INTO private_import_plans(token,created,report) VALUES(?,?,?)',(token,time.time(),json.dumps(report)))
    return preview_page(library,token)


def _token(token):
    if not isinstance(token,str) or not 16<=len(token)<=128:raise ValueError('Invalid import token')


def preview_page(library,token,*,offset=0,limit=100):
    _token(token)
    if type(offset) is not int or type(limit) is not int or not 0<=offset<=MAX_ROWS or not 1<=limit<=200:raise ValueError('Invalid preview page')
    initialize(library)
    with reading(library.path) as db:
        row=db.execute('SELECT * FROM private_import_plans WHERE token=?',(token,)).fetchone()
        if not row or row['accepted'] is None and row['created']<time.time()-900:raise ValueError('Preview expired or not found')
        rows=json.loads(row['report'])
    # Preserve all rows on the historical <=200-row synchronous interface.
    if len(rows)<=200 and offset==0:limit=200
    return dict(token=token,rows=rows[offset:offset+limit],total=len(rows),offset=offset,has_more=offset+limit<len(rows),background_required=len(rows)>200,expires_seconds=max(0,int(row['created']+900-time.time())),job_id=row['job_id'])


def _admit(library):
    from azella import modules
    from azella.platform_access import AccessEngine,enabled
    if not modules.enabled('library',library.root) or not modules.enabled('imports',library.root):raise PermissionError('Library imports disabled')
    if not enabled():return
    engine=AccessEngine(library.root)
    engine.initialize()
    decision=engine.authorize(library.user_id,'studio_add',module_override='imports')
    if not decision.allowed:raise PermissionError(decision.reason)


def apply_batch(library,token,*,background=False):
    _token(token)
    _admit(library)
    initialize(library)
    from azella.quota_context import reserve
    now=time.time()
    with transaction(library.path) as db:
        plan=db.execute('SELECT * FROM private_import_plans WHERE token=?',(token,)).fetchone()
        if not plan or not background and plan['accepted'] is None and plan['created']<now-900:raise ValueError('Preview expired or not found')
        if background and plan['accepted'] is None:raise ValueError('Import has not been confirmed')
        rows=json.loads(plan['report'])
        start=plan['cursor'];batch=rows[start:start+BATCH]
        if not batch:return dict(done=True,processed=start,total=len(rows))
        existing=_known(db)
        count=db.execute('SELECT count(*) FROM items').fetchone()[0]
        import os
        maximum=max(1,min(100000,int(os.getenv('AZELLA_PERSONAL_RECORD_LIMIT','10000'))))
        prepared=[]
        for row in batch:
            value=dict(row)
            if row['status']=='error':pass
            elif _identity(row['category'],row['payload']) in existing:value=dict(row=row['row'],status='probable_duplicate')
            elif count>=maximum:value=dict(row=row['row'],status='error',error='Personal library safety limit reached')
            else:
                value=dict(row=row['row'],status='ready',category=row['category'],payload=row['payload'])
                existing.add(_identity(row['category'],row['payload']));count+=1
            prepared.append(value)
        amount=sum(r['status']=='ready' for r in prepared)
        reservation=reserve(library.root,library.user_id,'studio_add',f'private-import:{library.user_id}:{token}:{start}',imports=amount,module='imports')
        if reservation.replayed:raise ValueError('Import receipt mismatch; review the operation')
        try:
            for row in prepared:
                if row['status']=='ready':
                    ident=db.execute('INSERT INTO items(category,title,payload,created_at,updated_at) VALUES(?,?,?,?,?)',(row['category'],row['payload']['title'],encoded(row['payload']),now,now)).lastrowid
                    db.execute('INSERT INTO actions(item_id,action,actor,created_at) VALUES(?,?,?,?)',(ident,'import',library.user_id,now))
                    result=dict(row=row['row'],status='imported',id=ident)
                else:result=row
                db.execute('INSERT INTO private_import_rows VALUES(?,?,?)',(token,row['row'],json.dumps(result)))
            cursor=start+len(batch)
            db.execute('UPDATE private_import_plans SET cursor=? WHERE token=?',(cursor,token))
        except BaseException:
            reservation.complete(success=False)
            raise
    # The SQLite receipt is committed first. Pending quota reservations continue
    # consuming capacity if a process dies before completion, rather than bypassing it.
    reservation.complete(success=True)
    return dict(done=cursor>=len(rows),processed=cursor,total=len(rows))


def report(library,token):
    _token(token)
    initialize(library)
    with reading(library.path) as db:
        plan=db.execute('SELECT * FROM private_import_plans WHERE token=?',(token,)).fetchone()
        if not plan:raise ValueError('Preview not found')
        rows=[json.loads(r[0]) for r in db.execute('SELECT result FROM private_import_rows WHERE token=? ORDER BY row_no',(token,))]
        counts={}
        for row in rows:counts[row['status']]=counts.get(row['status'],0)+1
        return dict(rows=rows,processed=plan['cursor'],total=len(json.loads(plan['report'])),counts=counts)


def apply(library,token,*,confirmed=False):
    if confirmed is not True:raise ValueError('Review and confirm the import preview first')
    page=preview_page(library,token)
    if page['background_required']:
        queue=JobQueue(queue_path(library.root))
        ident=queue.enqueue(KIND,f'private:{library.user_id}:{token}',dict(user_id=library.user_id,token=token),retry_safe=True,max_attempts=5)
        with transaction(library.path) as db:db.execute('UPDATE private_import_plans SET accepted=COALESCE(accepted,?),job_id=? WHERE token=?',(time.time(),ident,token))
        return dict(queued=True,job_id=ident,total=page['total'])
    previous=report(library,token)['processed']
    while not apply_batch(library,token)['done']:pass
    result=report(library,token)
    if previous:
        for row in result['rows']:
            if row['status']=='imported':row['status']='already_imported'
    return result


def own_job(library,ident):
    if type(ident) is not int or ident<=0:raise ValueError('Invalid job')
    job=JobQueue(queue_path(library.root)).get(ident)
    if not job or job['kind']!=KIND or job['payload'].get('user_id')!=library.user_id:raise PermissionError('Job unavailable')
    return job


def status(library,ident):
    job=own_job(library,ident)
    value=report(library,job['payload']['token'])
    return dict(value,id=job['id'],status=job['status'],attempts=job['attempts'],cancel_requested=bool(job['cancel_requested']),error=job['error'])


def cancel(library,ident):
    own_job(library,ident)
    return dict(cancel_requested=JobQueue(queue_path(library.root)).cancel(ident))


async def process(root,job):
    library=PersonalLibrary(root,job['payload']['user_id'])
    if not library.path.is_file():raise ValueError('Private library removed')
    queue=JobQueue(queue_path(root))
    from azella.quota_context import finish
    with reading(library.path) as db:
        state=db.execute('SELECT cursor FROM private_import_plans WHERE token=?',(job['payload']['token'],)).fetchone()
    if state:
        for start in range(0,state['cursor'],BATCH):
            await asyncio.to_thread(finish,root,f"private-import:{library.user_id}:{job['payload']['token']}:{start}",success=True)
    while True:
        if await asyncio.to_thread(queue.cancellation_requested,job['id'],job['lease_token']):raise RuntimeError('Import cancelled')
        try:await asyncio.to_thread(_admit,library)
        except PermissionError:
            await asyncio.to_thread(queue.defer,job['id'],job['lease_token'],60)
            return dict(paused=True)
        result=await asyncio.to_thread(apply_batch,library,job['payload']['token'],background=True)
        if result['done']:
            value=await asyncio.to_thread(report,library,job['payload']['token'])
            return {k:v for k,v in value.items() if k!='rows'}
        await asyncio.sleep(0)


async def run(root):
    queue=JobQueue(queue_path(root))
    async def handle(job):return await process(root,job)
    await worker(queue,{KIND:handle},concurrency=1,interval=2)


def list_own(library):
    queue=JobQueue(queue_path(library.root))
    with queue._db() as db:
        rows=db.execute("SELECT id,status,created,updated FROM durable_jobs WHERE kind=? AND json_extract(payload,'$.user_id')=? ORDER BY id DESC LIMIT 50",(KIND,library.user_id)).fetchall()
        return dict(rows=[dict(row) for row in rows])
