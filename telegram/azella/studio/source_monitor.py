"""Opt-in source monitoring creates durable review previews, never publishes or edits cards."""
import asyncio
import json
import hashlib
import logging
import secrets
import os
from azella.studio.accounts import allows
from azella.studio.domain import preview, text


def sources(repo,user):
    return repo.query('''SELECT s.id,s.name,s.url,s.kind,s.interval_minutes,s.enabled,s.target,s.duplicate_policy,s.moderation,s.metadata_enrichment,s.error_policy,s.next_at,s.created_at,(s.claim_token IS NOT NULL) AS processing,(SELECT jsonb_agg(r) FROM (SELECT id,import_id,status,note,transfer_tokens,created_at
        FROM studio_source_runs WHERE source_id=s.id ORDER BY id DESC LIMIT 10) r) AS runs
        FROM studio_sources s WHERE user_id=%s ORDER BY id DESC''',(user,))


def configure(repo,user,data):
    from azella.studio.source_import import checked_target
    operation=data.get('operation','create')
    policy=None
    if operation in ('create','policy') and ('target' in data or operation=='policy'):
        from azella.studio.library_transfers import resolve_library,public_selector
        account=repo.query('SELECT * FROM studio_users WHERE id=%s AND enabled',(user,))
        if not account:raise ValueError('Аккаунт недоступен')
        target=public_selector(resolve_library(os.getenv('DATABASE_PATH','data/azella.sqlite3'),account[0],data.get('target'),write=True))
        duplicate=data.get('duplicate_policy','skip');error=data.get('error_policy','retry')
        moderation=data.get('moderation',True);enrichment=data.get('metadata_enrichment',False)
        if duplicate not in ('skip','review') or error not in ('retry','pause') or type(moderation)is not bool or type(enrichment)is not bool:raise ValueError('Некорректная политика источника')
        if target['kind']=='global' and not moderation:raise ValueError('Импорт в общую библиотеку требует модерации')
        if enrichment and data.get('kind','article') not in ('article','place','recipe'):raise ValueError('Автоматические структурированные метаданные поддерживаются для статей, мест и рецептов')
        policy=(json.dumps(target),duplicate,moderation,enrichment,error)

    if operation=='create':
        url=text(data.get('url'),2000)
        checked_target(url)  # DNS is checked again, and pinned, on every fetch.
        if not repo.query('SELECT 1 FROM studio_types WHERE name=%s',(data.get('kind','article'),)):raise ValueError('Неизвестный тип записей')
        interval=int(data.get('interval_minutes',60))
        if not 15<=interval<=10080:raise ValueError('Интервал: 15–10080 минут')
        with repo.connection() as db:
            db.execute('SELECT id FROM studio_users WHERE id=%s FOR UPDATE',(user,))
            if db.execute('SELECT count(*) AS n FROM studio_sources WHERE user_id=%s',(user,)).fetchone()['n']>=50:
                raise ValueError('До 50 источников для одного аккаунта')
            row=db.execute('''INSERT INTO studio_sources(user_id,name,url,kind,interval_minutes)
                VALUES(%s,%s,%s,%s,%s) RETURNING id''',(user,text(data.get('name'),100),url,data.get('kind','article'),interval)).fetchone()
            if policy:db.execute('UPDATE studio_sources SET target=%s::jsonb,duplicate_policy=%s,moderation=%s,metadata_enrichment=%s,error_policy=%s,policy_configured=true WHERE id=%s',policy+(row['id'],))
            repo.audit(db,user,'source_created',{'id':row['id']})
            return row['id']
    with repo.connection() as db:
        row=db.execute('SELECT * FROM studio_sources WHERE id=%s AND user_id=%s FOR UPDATE',(int(data['id']),user)).fetchone()
        if not row:raise ValueError('Источник недоступен')
        if operation=='policy':
            db.execute('UPDATE studio_sources SET target=%s::jsonb,duplicate_policy=%s,moderation=%s,metadata_enrichment=%s,error_policy=%s,policy_configured=true,generation=generation+1,claim_token=NULL,claimed_at=NULL WHERE id=%s',policy+(row['id'],))
        elif operation=='toggle':
            enabled=data.get('enabled')
            if type(enabled)is not bool:raise ValueError('Укажи включить или выключить источник')
            db.execute('UPDATE studio_sources SET enabled=%s,generation=generation+1,claim_token=NULL,claimed_at=NULL,next_at=now() WHERE id=%s',(enabled,row['id']))
        elif operation in ('check','reset'):
            if operation=='reset':db.execute('DELETE FROM studio_source_seen WHERE source_id=%s',(row['id'],))
            db.execute('UPDATE studio_sources SET next_at=now() WHERE id=%s',(row['id'],))
        else:raise ValueError('Неизвестное действие')
        repo.audit(db,user,'source_'+operation,{'id':row['id']})
        return row['id']


def claim(repo):
    with repo.connection() as db:
        row=db.execute('''SELECT * FROM studio_sources WHERE enabled AND next_at<=now()
            AND (claim_token IS NULL OR claimed_at<now()-interval '10 minutes')
            ORDER BY next_at,id FOR UPDATE SKIP LOCKED LIMIT 1''').fetchone()
        if not row:return None
        user=db.execute('SELECT * FROM studio_users WHERE id=%s AND enabled',(row['user_id'],)).fetchone()
        if not user or not allows(user,'library'):
            db.execute('UPDATE studio_sources SET enabled=false,generation=generation+1 WHERE id=%s',(row['id'],));return None
        token=secrets.token_urlsafe(24)
        db.execute('UPDATE studio_sources SET claim_token=%s,claimed_at=now() WHERE id=%s',(token,row['id']))
        return dict(row,claim_token=token)


def known_identities(db,source_id,rows,*,catalog=False):
    """Probe indexed identities only for this bounded feed, never load the library."""
    from azella.studio.domain import validate_item, MAX_ROWS
    if not isinstance(rows,list) or len(rows)>MAX_ROWS:raise ValueError('Source batch exceeds the supported row limit')
    identities=set()
    for raw in rows:
        try:identities.add(validate_item(raw)['identity'])
        except (ValueError,TypeError,KeyError):continue  # Existing preview reports invalid rows.
    if not identities:return set()
    keys=sorted(identities)
    seen={r['identity'] for r in db.execute('SELECT identity FROM studio_source_seen WHERE source_id=%s AND identity=ANY(%s)',(source_id,keys))}
    if catalog:
        seen.update(r['identity'] for r in db.execute('SELECT identity FROM studio_items WHERE identity=ANY(%s)',(keys,)))
    return seen


def finish(repo,job,rows=None,error=False):
    from azella.studio.operations import user_work_allowed
    if not user_work_allowed(repo,job['user_id'],'import'):return None
    with repo.connection() as db:
        current=db.execute('SELECT * FROM studio_sources WHERE id=%s FOR UPDATE',(job['id'],)).fetchone()
        if not current or not current['enabled'] or current['generation']!=job['generation'] or current['claim_token']!=job['claim_token']:
            return None
        user=db.execute('SELECT * FROM studio_users WHERE id=%s AND enabled',(current['user_id'],)).fetchone()
        if not user or not allows(user,'library'):
            db.execute('UPDATE studio_sources SET enabled=false,claim_token=NULL,claimed_at=NULL WHERE id=%s',(current['id'],));return None
        status,note,ident='error','Источник недоступен или ответ не прошёл проверку',None
        transfer_tokens=[]
        if not error and current['policy_configured']:
            from azella.studio.library_transfers import prepare_import
            root=os.getenv('DATABASE_PATH','data/azella.sqlite3')
            rawrows=[]
            seen=known_identities(db,current['id'],rows)
            from azella.studio.domain import validate_item
            for raw in rows:
                entry=validate_item(raw)
                if entry['identity'] not in seen:rawrows.append(raw)
            for start in range(0,len(rawrows),100):
                plan=prepare_import(repo,root,user,current['target'],rawrows[start:start+100],duplicate_policy=current['duplicate_policy'],moderation=current['moderation'])
                if plan['token']:transfer_tokens.append(plan['token'])
            status='preview' if transfer_tokens else 'unchanged'
            note=f'Предпросмотров для целевой библиотеки: {len(transfer_tokens)}. Открой «Перенос записей» для сверки и подтверждения.'
            # A closed empty tracking receipt cannot be applied through the legacy global import endpoint.
            receipt=secrets.token_urlsafe(24)
            db.execute("INSERT INTO studio_imports(id,user_id,rows,report,status) VALUES(%s,%s,'[]','[]','applied')",(receipt,current['user_id']))
            # No library writes or paid metadata requests happen in the source worker.
            for raw in rawrows:
                entry=validate_item(raw)
                db.execute('INSERT INTO studio_source_seen VALUES(%s,%s,%s) ON CONFLICT DO NOTHING',(current['id'],entry['identity'],receipt))
        elif not error:
            db.execute("DELETE FROM studio_imports WHERE user_id=%s AND created_at<now()-interval '7 days'",(current['user_id'],))
            identified=[]
            for raw in rows:
                value=dict(raw,attributes=dict(raw.get('attributes',{})))
                urls=[source.get('url') for source in value.get('sources',[]) if isinstance(source,dict) and source.get('url')]
                source_key=value['attributes'].get('url') or (urls[0] if urls else json.dumps(raw,sort_keys=True,ensure_ascii=False))
                value['attributes']['_entry_key']=hashlib.sha256((str(current['id'])+':'+str(source_key)).encode()).hexdigest()
                identified.append(value)
            report=preview(identified,{},known_identities(db,current['id'],identified,catalog=True))
            ready=[r for r in report if r['status']=='ready']
            errors=sum(r['status']=='error' for r in report)
            status='preview' if ready or errors else 'unchanged'
            note=f'Новых: {len(ready)} · Пропущено: {len(report)-len(ready)-errors} · Ошибок: {errors}'
            if status=='preview':
                ident=secrets.token_urlsafe(24)
                db.execute('INSERT INTO studio_imports(id,user_id,rows,report) VALUES(%s,%s,%s::jsonb,%s::jsonb)',
                           (ident,current['user_id'],json.dumps(rows),json.dumps(report)))
                for entry in ready:
                    db.execute('INSERT INTO studio_source_seen VALUES(%s,%s,%s) ON CONFLICT DO NOTHING',(current['id'],entry['item']['identity'],ident))
        db.execute('INSERT INTO studio_source_runs(source_id,import_id,status,note,transfer_tokens) VALUES(%s,%s,%s,%s,%s::jsonb)',(current['id'],ident,status,note,json.dumps(transfer_tokens)))
        if error and current['error_policy']=='pause':db.execute('UPDATE studio_sources SET enabled=false,generation=generation+1 WHERE id=%s',(current['id'],))
        db.execute("UPDATE studio_sources SET claim_token=NULL,claimed_at=NULL,next_at=now()+interval_minutes*interval '1 minute' WHERE id=%s",(current['id'],))
        repo.audit(db,current['user_id'],'source_checked',{'id':current['id'],'status':status,'import_id':ident})
        return dict(status=status,import_id=ident,note=note)


def import_report(repo,user,ident):
    rows=repo.query('SELECT id,status,report,created_at FROM studio_imports WHERE id=%s AND user_id=%s',(ident,user))
    if not rows:raise ValueError('Предпросмотр истёк или недоступен. Проверь источник заново.')
    return rows[0]


async def process_one(repo):
    from azella.studio.operations import work_paused,user_work_allowed
    if await asyncio.to_thread(work_paused):return False
    from azella.studio.source_import import fetch,parse_source
    job=await asyncio.to_thread(claim,repo)
    if not job:return False
    if not await asyncio.to_thread(user_work_allowed,repo,job['user_id'],'import'):
        with repo.connection() as db:db.execute("UPDATE studio_sources SET claim_token=NULL,claimed_at=NULL,next_at=now()+interval '1 minute' WHERE id=%s AND claim_token=%s",(job['id'],job['claim_token']))
        return False
    try:
        body,content_type=await asyncio.to_thread(fetch,job['url'])
        rows=await asyncio.to_thread(parse_source,body,content_type,job['url'],job['kind'])
        if job.get('metadata_enrichment'):
            from azella.studio.metadata import source_lookup
            from azella.studio.domain import validate_item
            from azella.modules import enabled
            def lookup_seen():
                with repo.connection() as db:return known_identities(db,job['id'],rows)
            seen=await asyncio.to_thread(lookup_seen)
            rows=[r for r in rows if validate_item(r)['identity'] not in seen][:5]
            enriched=[]
            for raw in rows:
                if await asyncio.to_thread(work_paused) or not await asyncio.to_thread(user_work_allowed,repo,job['user_id'],'import'):raise ValueError('Source work paused')
                value=raw
                if await asyncio.to_thread(enabled,'enrichment'):
                    try:value=(await asyncio.wait_for(source_lookup(validate_item(raw)),timeout=15))['candidate']
                    except (ValueError,TimeoutError):pass
                enriched.append(value)
            rows=enriched
        await asyncio.to_thread(finish,repo,job,rows)
    except asyncio.CancelledError:raise
    except Exception as exc:
        logging.getLogger('studio').warning('source_check_failed %s',type(exc).__name__)
        await asyncio.to_thread(finish,repo,job,error=True)
    return True


async def worker(repo):
    from azella.studio.operations import heartbeat
    while True:
        try:
            from azella.modules import enabled
            active=await asyncio.to_thread(enabled,'sources')
            worked=await process_one(repo) if active else False
            await asyncio.to_thread(heartbeat,repo,'sources')
        except asyncio.CancelledError:raise
        except Exception as exc:
            logging.getLogger('studio').warning('source_worker_failed %s',type(exc).__name__);worked=False
        await asyncio.sleep(5 if worked else 15)
