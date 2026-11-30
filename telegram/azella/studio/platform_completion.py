"""Bounded user-owned views, local proposals, recommendations and diagnostics."""
import json
import os
from pathlib import Path
from azella import modules
from azella.studio.library_transfers import resolve_library,public_selector,read_source,accessible_libraries
from azella.studio.library2 import key
from azella.studio.unified_search import search
from azella.studio.smart_filters import validate


def views(repo,user,data=None):
    if data is None:return repo.query('SELECT name,document,revision FROM studio_table_views WHERE user_id=%s ORDER BY name',(user['id'],))
    if not isinstance(data,dict) or set(data)-{'name','revision','document','delete'}:raise ValueError('Invalid view')
    name=data.get('name');document=data.get('document',{})
    if not isinstance(name,str) or not 1<=len(name.strip())<=100 or '\x00' in name:raise ValueError('View name: 1..100 characters')
    if not isinstance(document,dict) or set(document)-{'q','kind','sort','missing_cover','hiddenColumns','widths','filters','order'} or len(json.dumps(document))>16000:raise ValueError('Invalid view definition')
    validate(document.get('filters',{}))
    if not isinstance(document.get('q',''),str) or len(document.get('q',''))>200:raise ValueError('Query too long')
    columns=document.get('hiddenColumns',[]);widths=document.get('widths',{})
    if not isinstance(columns,list) or len(columns)>60 or any(not isinstance(c,str) or not c.replace('_','').isalnum() for c in columns):raise ValueError('Invalid columns')
    if not isinstance(widths,dict) or len(widths)>60 or any(not isinstance(c,str) or not c.replace('_','').isalnum() or type(w) is not int or not 60<=w<=1600 for c,w in widths.items()):raise ValueError('Widths: 60..1600')
    from azella.studio.unified_search import validate_order
    validate_order(document.get('order'))
    with repo.connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(%s)',(user['id'],))
        old=db.execute('SELECT revision FROM studio_table_views WHERE user_id=%s AND name=%s FOR UPDATE',(user['id'],name)).fetchone()
        if data.get('revision')!=(old['revision'] if old else 0):raise ValueError('View changed')
        if data.get('delete') is True:db.execute('DELETE FROM studio_table_views WHERE user_id=%s AND name=%s',(user['id'],name))
        else:
            if not old and db.execute('SELECT count(*) AS n FROM studio_table_views WHERE user_id=%s',(user['id'],)).fetchone()['n']>=50:raise ValueError('At most 50 views')
            db.execute('INSERT INTO studio_table_views(user_id,name,document) VALUES(%s,%s,%s::jsonb) ON CONFLICT(user_id,name) DO UPDATE SET document=excluded.document,revision=studio_table_views.revision+1,updated_at=now()', (user['id'],name,json.dumps(document)))
        repo.audit(db,user['id'],'library.view_saved',{'name':name})
    return {'ok':True}


def recommendations(repo,root,user,limit=30):
    if type(limit) is not int or not 1<=limit<=50:raise ValueError('Limit 1..50')
    if not user.get('telegram_id'):raise PermissionError('Link Telegram first')
    result=[];continuing=[];seen=set()
    from azella.studio.library2 import personal
    for selector in accessible_libraries(root,user):
        library=resolve_library(root,user,selector)
        if not modules.enabled('personal',root,library.get('group_id',0)):continue
        # Current ACLs filter every reference; old private metadata is never a grant.
        metadata=repo.query('SELECT record_id,document,updated_at FROM studio_record_personal WHERE telegram_id=%s AND library_key=%s ORDER BY updated_at DESC LIMIT 100',(user['telegram_id'],key(library)))
        preferences={m['record_id']:m['document'] for m in metadata}
        for m in metadata:
            if m['document'].get('status')!='in_progress':continue
            try:row=read_source(repo,root,library,m['record_id'])
            except (ValueError,PermissionError):continue
            continuing.append(dict(id=row['id'],title=row['payload']['title'],library=selector,progress=m['document'].get('progress',0),reason='Your unfinished record'))
        hits=search(repo,root,user,libraries=[selector],limit=100)['rows']
        for r in hits:
            p=preferences.get(r['id'],{});identity=(key(library),r['id'])
            if identity in seen or p.get('status') in ('completed','skipped'):continue
            seen.add(identity)
            rating=p.get('rating',0);rating=rating if type(rating) in (int,float) else 0
            score=(50 if p.get('status')=='in_progress' else 20 if p.get('status') in ('planned','watchlist','reading_list') else 0)+rating
            result.append(dict(r,score=score,reason='Continue your progress' if score>=50 else 'On your list or rated by you' if score else 'Available in your current library'))
    result.sort(key=lambda r:(-r['score'],r['title'],r['id']))
    return dict(recommendations=result[:limit],continue_items=continuing[:limit],bounded_candidates=True,paid_ai=False)


def preferences(repo,user,data=None):
    if not user.get('telegram_id'):raise PermissionError('Link Telegram first')
    rows=repo.query('SELECT document,revision FROM studio_notification_preferences WHERE user_id=%s',(user['id'],));old=rows[0] if rows else dict(document={},revision=0)
    if data is None:return old
    doc=data.get('document',{})
    if not isinstance(doc,dict) or set(doc)-{'saved_search_alerts','job_alerts'} or any(type(v) is not bool for v in doc.values()):raise ValueError('Boolean notification preferences required')
    with repo.connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(%s)',(user['id'],))
        current=db.execute('SELECT revision FROM studio_notification_preferences WHERE user_id=%s FOR UPDATE',(user['id'],)).fetchone()
        if data.get('revision')!=(current['revision'] if current else 0):raise ValueError('Preferences changed')
        db.execute('INSERT INTO studio_notification_preferences(user_id,document) VALUES(%s,%s::jsonb) ON CONFLICT(user_id) DO UPDATE SET document=excluded.document,revision=studio_notification_preferences.revision+1',(user['id'],json.dumps(doc)))
        repo.audit(db,user['id'],'personal.notification_preferences',{})
    return {'ok':True}


def proposals(repo,root,user,data):
    """Typed local proposals; neither imported text nor model output invokes tools."""
    if not isinstance(data,dict) or set(data)-{'tool','library','id','revision','question'}:raise ValueError('Invalid proposal request')
    tool=data.get('tool')
    if tool not in ('summary','tags','classification','missing','duplicates','enrichment'):raise ValueError('Unknown typed tool')
    library=resolve_library(root,user,data.get('library'));row=read_source(repo,root,library,data.get('id'))
    if row['revision']!=data.get('revision'):raise ValueError('Record changed')
    p=row['payload'];kind=p.get('_studio_kind',row['category'])
    item=dict(id=row['id'],kind=kind,title=p['title'],description=p.get('description',''),attributes=p,sources=p.get('sources',[]),tags=p.get('tags',[]),has_image=bool(row['media']))
    proposed={};notice='Local proposal only; no record or publishing job changed.'
    if tool=='summary':
        import re
        sentences=re.split(r'(?<=[.!?])\s+',p.get('description',''))
        proposed={'description':' '.join(sentences[:2])[:2000]}
    elif tool=='tags':proposed={'tags':list(dict.fromkeys(__import__('azella.studio.domain',fromlist=['strings']).strings(p.get('tags',[]))+__import__('azella.studio.domain',fromlist=['strings']).strings(p.get('genres',[]))))[:30]}
    elif tool=='classification':proposed={'category':kind,'reason':'Existing source category; no speculative reclassification'}
    elif tool=='missing':
        from azella.studio.quality import inspect_item,quality_score
        findings=inspect_item(item);proposed={'issues':findings,'score':quality_score(item,findings)}
    elif tool=='duplicates':
        if library['kind']=='global':proposed={'candidates':repo.matching_items(item)}
        else:
            from azella.studio.duplicates import candidates
            hits=search(repo,root,user,libraries=[public_selector(library)],kind=kind,limit=100)['rows'];others=[]
            for hit in hits:
                source=read_source(repo,root,library,hit['id']);others.append(dict(id=source['id'],kind=kind,title=source['payload']['title'],attributes=source['payload']))
            proposed={'candidates':candidates(item,others),'bounded':True}
    else:proposed={'next':'provider_lookup','library':public_selector(library),'id':row['id'],'requires_provider_consent':True}
    with repo.connection() as db:repo.audit(db,user['id'],'assistant.typed_proposal',{'tool':tool,'scope':library['kind']})
    return dict(tool=tool,proposed=proposed,revision=row['revision'],requires_confirmation=True,paid_ai=False,notice=notice)


def operations(repo,root,user):
    from azella.studio.accounts import allows
    if user['role']!='admin' or not allows(user,'library'):raise PermissionError('Administrator required')
    resolve_library(root,user,{'kind':'global'},write=True)
    # No personal job payloads, credentials, raw provider errors or full paths.
    specs=[('metadata','studio_enrichment_jobs',"source IS NULL"),('covers','studio_cover_jobs','true'),('imports','studio_imports','true'),('scheduled_imports','studio_source_runs','true'),('media_checks','studio_link_checks','true'),('publishing','studio_catalog_outbox','true')]
    queues=[];history=[]
    with repo.connection() as db:
        for name,table,predicate in specs:
            if not db.execute('SELECT to_regclass(%s) AS present',(table,)).fetchone()['present']:continue
            columns={r['column_name'] for r in db.execute('SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=%s',(table,))}
            if 'status' not in columns:continue
            counts=[dict(r) for r in db.execute('SELECT status,count(*) AS count FROM '+table+' WHERE '+predicate+' GROUP BY status')]
            queues.append(dict(family=name,counts=counts,controls='existing source-specific controls'))
            id_field='id' if 'id' in columns else 'item_id'
            time_field='updated_at' if 'updated_at' in columns else 'created_at' if 'created_at' in columns else None
            if time_field:
                for job in db.execute('SELECT '+id_field+' AS id,status,'+time_field+' AS timestamp FROM '+table+' WHERE '+predicate+' ORDER BY '+time_field+' DESC LIMIT 30'):
                    history.append(dict(job,family=name,progress=50 if job['status'] in ('processing','sending') else 0 if job['status']=='queued' else 100,error_code='requires_review' if job['status'] in ('error','failed','uncertain','stale') else None))
        workers=[dict(r) for r in db.execute("SELECT key,updated_at FROM studio_operational_state WHERE key LIKE 'worker_%%'")]
        security=[dict(r) for r in db.execute("SELECT action,created_at FROM studio_audit WHERE action LIKE 'security.%%' ORDER BY created_at DESC LIMIT 30")]
        indexes=[dict(r) for r in db.execute('SELECT c.relname AS name,i.indisvalid AS valid FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid WHERE i.indrelid=\'studio_items\'::regclass')]
    from azella.studio.media import inventory
    storage=inventory(repo,os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'))
    summary={k:storage[k] for k in ('files','bytes','registered','cleanup_performed')};summary.update(missing=len(storage['missing']),orphaned=len(storage['orphaned']),unexpected=len(storage['unexpected']))
    durable={}
    if str(user.get('telegram_id'))==os.getenv('OWNER_ID'):
        from azella.jobs import inspect_queue,queue_path
        durable=inspect_queue(os.getenv('AZELLA_JOB_DATABASE',str(queue_path(root))))
    return dict(history=sorted(history,key=lambda j:j['timestamp'],reverse=True)[:100],queues=queues,workers=workers,media=summary,search_indexes=indexes,security_events=security,durable_job_counts=durable,external_sending=False)


def alerts(repo,root,user):
    settings=preferences(repo,user)['document'];searches=[];jobs=[]
    if settings.get('saved_search_alerts'):
        for saved in repo.query('SELECT id,name,query,revision FROM studio_saved_searches WHERE user_id=%s ORDER BY id LIMIT 30',(user['id'],)):
            query=dict(saved['query']);query.pop('remember',None);query['limit']=5;query['offset']=0
            try:result=search(repo,root,user,**query)
            except (ValueError,PermissionError):continue
            searches.append(dict(id=saved['id'],name=saved['name'],count=result['total'],rows=result['rows'],revision=saved['revision']))
    if settings.get('job_alerts'):
        from azella.studio.scoped_enrichment import listing
        jobs=[j for j in listing(repo,root,user)['jobs'] if j['status'] in ('error','stale','proposed')]
    return dict(searches=searches,jobs=jobs,external_sending=False,notice='Current in-app results only; no Telegram/email notification was sent.')
