"""Opt-in policy scheduling and controls over existing durable Studio queues."""
import asyncio
import json
import os
from datetime import datetime,timezone
from azella.studio.accounts import allows
from azella.studio.content_tools import snapshot
from azella.studio.metadata_discovery import PROVIDERS


def administrator(user):
    if user.get('role')!='admin' or not allows(user,'library'):raise PermissionError('Administrative library permission required')


def settings(repo,user):
    if not allows(user,'library'):raise PermissionError('Library editing permission required')
    providers=repo.query('SELECT name,enabled,terms_acknowledged,revision,next_request_at FROM studio_metadata_providers ORDER BY name')
    providers=[row for row in providers if row['name'] in PROVIDERS]
    for row in providers:
        config=PROVIDERS[row['name']];row.update(kinds=config['kinds'],automatic=config['automatic'],credential=config['key'],configured=not config['key'] or config['key']=='GOOGLE_BOOKS_API_KEY' or bool(os.getenv(config['key'])))
    return dict(providers=providers,policies=repo.query('SELECT * FROM studio_automation_policies ORDER BY kind'),editable=user['role']=='admin')


def configure_provider(repo,user,data):
    administrator(user);name=data.get('name')
    if name not in PROVIDERS or type(data.get('enabled')) is not bool or type(data.get('terms_acknowledged')) is not bool:raise ValueError('Invalid provider configuration')
    if data['enabled'] and not data['terms_acknowledged']:raise ValueError('Review provider terms before enabling')
    with repo.connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(1891700225)')
        if data.get('revision')==0 and not db.execute('SELECT 1 FROM studio_metadata_providers WHERE name=%s',(name,)).fetchone():
            db.execute('INSERT INTO studio_metadata_providers(name,revision) VALUES(%s,0)',(name,))
        row=db.execute('UPDATE studio_metadata_providers SET enabled=%s,terms_acknowledged=%s,revision=revision+1,updated_at=now() WHERE name=%s AND revision=%s RETURNING revision',(data['enabled'],data['terms_acknowledged'],name,data.get('revision'))).fetchone()
        if not row:raise ValueError('Provider configuration changed')
        repo.audit(db,user['id'],'metadata.provider_configured',{'provider':name,'enabled':data['enabled'],'terms_acknowledged':data['terms_acknowledged']})
    return row


def configure_policy(repo,user,data):
    administrator(user);kind=data.get('kind')
    if not repo.query('SELECT name FROM studio_types WHERE name=%s',(kind,)):raise ValueError('Unknown category')
    providers=data.get('providers',[])
    if not isinstance(providers,list) or len(providers)>6 or any(p not in PROVIDERS or kind not in PROVIDERS[p]['kinds'] or not PROVIDERS[p]['automatic'] for p in providers):raise ValueError('Choose automatic providers supported for this category; public geocoding/source pages are manual only')
    for field in ('enabled','on_create','auto_apply','recheck_complete'):
        if type(data.get(field,False)) is not bool:raise ValueError('Boolean policy required')
    hours=data.get('interval_hours',24);limit=data.get('batch_limit',20)
    if type(hours) is not int or not 1<=hours<=8760 or type(limit) is not int or not 1<=limit<=100:raise ValueError('Policy interval 1..8760 hours; batch 1..100')
    if data.get('enabled') and (not providers or data.get('consent') is not True):raise ValueError('Explicit provider disclosure consent and at least one automatic provider required')
    with repo.connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(1891700224)')
        old=db.execute('SELECT * FROM studio_automation_policies WHERE kind=%s FOR UPDATE',(kind,)).fetchone()
        if data.get('revision')!=(old['revision'] if old else 0):raise ValueError('Automation policy changed')
        db.execute('''INSERT INTO studio_automation_policies(kind,user_id,enabled,on_create,auto_apply,providers,interval_hours,batch_limit,recheck_complete)
          VALUES(%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s) ON CONFLICT(kind) DO UPDATE SET user_id=excluded.user_id,enabled=excluded.enabled,
          on_create=excluded.on_create,auto_apply=excluded.auto_apply,providers=excluded.providers,interval_hours=excluded.interval_hours,
          batch_limit=excluded.batch_limit,recheck_complete=excluded.recheck_complete,revision=studio_automation_policies.revision+1,updated_at=now(),next_at=now()''',
          (kind,user['id'],data.get('enabled',False),data.get('on_create',False),data.get('auto_apply',False),json.dumps(providers),hours,limit,data.get('recheck_complete',False)))
        repo.audit(db,user['id'],'automation.policy_configured',{'kind':kind,'enabled':data.get('enabled',False),'auto_apply':data.get('auto_apply',False)})
    return {'ok':True}


def enqueue(db,policy,ident,revision):
    return bool(db.execute('''INSERT INTO studio_enrichment_jobs(user_id,item_id,revision,provider,auto_apply,policy_revision)
       VALUES(%s,%s,%s,'auto',%s,%s) ON CONFLICT DO NOTHING RETURNING id''',(policy['user_id'],ident,revision,policy['auto_apply'],policy['revision'])).fetchone())


def on_create(db,ident):
    if not ident:return
    item=db.execute('SELECT id,kind,revision FROM studio_items WHERE id=%s',(ident,)).fetchone()
    policy=db.execute('''SELECT p.* FROM studio_automation_policies p JOIN studio_users u ON u.id=p.user_id
        WHERE p.kind=%s AND p.enabled AND p.on_create AND u.enabled AND u.role='admin' ''',(item['kind'],)).fetchone()
    if policy and db.execute("SELECT count(*) AS n FROM studio_enrichment_jobs WHERE status IN ('queued','processing','proposed')").fetchone()['n']<1000:enqueue(db,policy,ident,item['revision'])


def schedule(repo):
    from azella.studio.operations import work_paused,user_work_allowed
    from azella import modules
    if work_paused() or not modules.enabled('enrichment'):return 0
    with repo.connection() as db:
        policy=db.execute("SELECT p.* FROM studio_automation_policies p JOIN studio_users u ON u.id=p.user_id WHERE p.enabled AND p.next_at<=now() AND u.enabled AND u.role='admin' ORDER BY p.next_at FOR UPDATE OF p SKIP LOCKED LIMIT 1").fetchone()
        if not policy:return 0
        if not user_work_allowed(repo,policy['user_id'],'enrichment'):return 0
        pending=db.execute("SELECT count(*) AS n FROM studio_enrichment_jobs WHERE status IN ('queued','processing','proposed')").fetchone()['n']
        capacity=min(policy['batch_limit'],max(0,1000-pending));queued=0
        rows=db.execute('''SELECT i.id,i.revision FROM studio_items i WHERE i.kind=%s AND i.trashed_at IS NULL AND NOT i.archived
          AND (%s OR btrim(i.description)='' OR i.attributes='{}' OR (i.kind IN ('movie','series','anime','book') AND (coalesce(i.attributes->>'year','')='' OR coalesce(i.attributes->>'genres','')='')))
          AND NOT EXISTS(SELECT 1 FROM studio_enrichment_jobs j WHERE j.item_id=i.id AND (j.status IN ('queued','processing','proposed') OR j.updated_at>now()-(%s*interval '1 hour')))
          ORDER BY i.id LIMIT %s''',(policy['kind'],policy['recheck_complete'],policy['interval_hours'],capacity)).fetchall()
        for row in rows:queued+=enqueue(db,policy,row['id'],row['revision'])
        db.execute("UPDATE studio_automation_policies SET next_at=now()+(interval_hours*interval '1 hour') WHERE kind=%s",(policy['kind'],))
        repo.audit(db,policy['user_id'],'automation.scheduled',{'kind':policy['kind'],'queued':queued})
        return queued


async def discover(repo,item,manual=False):
    from azella.studio.metadata_discovery import lookup
    policies=await asyncio.to_thread(repo.query,'SELECT providers FROM studio_automation_policies WHERE kind=%s AND enabled',(item['kind'],))
    names=policies[0]['providers'] if policies else [{'movie':'tmdb','series':'tmdb','anime':'tmdb','book':'openlibrary'}.get(item['kind'],'source')]
    last=None;errors=[]
    for name in names:
        if not PROVIDERS[name]['automatic'] and not (manual and name=='source'):continue
        try:result=await lookup(item,provider=name,repo=repo)
        except (ValueError,RuntimeError):errors.append(name);continue
        if 'candidate' in result:return result
        rows=result.get('candidates',[])
        if rows and not rows[0]['requires_confirmation']:return await lookup(item,rows[0],provider=name,repo=repo)
        if rows:last=result
    if errors and last is None:raise ValueError('Configured providers unavailable; retry after configuration or rate-limit recovery')
    return dict(candidate=item,confident=False,confidence=0,note='No unique high-confidence match; use manual provider candidates',suggestions=last.get('candidates',[]) if last else [])


def overview(repo,user):
    if not allows(user,'library'):raise PermissionError('Library editing permission required')
    admin=user['role']=='admin';params=() if admin else (user['id'],)
    clause='' if admin else ' AND j.user_id=%s'
    jobs=repo.query('''SELECT j.id,j.item_id,j.revision,j.user_id,j.status,j.paused,j.attempts,j.next_at,j.created_at,j.updated_at,j.note,j.confidence,j.auto_apply,j.images,j.purpose,i.kind,i.title
       FROM studio_enrichment_jobs j JOIN studio_items i ON i.id=j.item_id WHERE i.trashed_at IS NULL'''+clause+' ORDER BY j.updated_at DESC LIMIT 100',params)
    for job in jobs:job['progress']=100 if job['status'] not in ('queued','processing') else 50 if job['status']=='processing' else 0
    covers=repo.query('SELECT j.*,i.title,i.kind FROM studio_cover_jobs j JOIN studio_items i ON i.id=j.item_id ORDER BY j.updated_at DESC LIMIT 100') if admin else []
    state=repo.query("SELECT key,value,updated_at FROM studio_operational_state WHERE key LIKE 'worker_%%' OR key='quality'") if admin else []
    return dict(enrichment=jobs,covers=covers,workers=state,settings=settings(repo,user))


def control(repo,user,kind,ident,data):
    if not allows(user,'library'):raise PermissionError('Library editing permission required')
    operation=data.get('operation')
    if kind not in ('enrichment','covers') or operation not in ('pause','resume','retry','cancel'):raise ValueError('Invalid automation action')
    if kind=='covers':administrator(user)
    table='studio_enrichment_jobs' if kind=='enrichment' else 'studio_cover_jobs';field='id' if kind=='enrichment' else 'item_id'
    with repo.connection() as db:
        row=db.execute('SELECT * FROM '+table+' WHERE '+field+'=%s FOR UPDATE',(int(ident),)).fetchone()
        if not row or row.get('source') or kind=='enrichment' and user['role']!='admin' and row['user_id']!=user['id']:raise PermissionError('Job unavailable')
        if operation=='retry':
            if row['status']=='processing':raise ValueError('Pause or wait for the current lookup')
            if kind=='enrichment' and db.execute("SELECT 1 FROM studio_enrichment_jobs WHERE item_id=%s AND id<>%s AND status IN ('queued','processing','proposed')",(row['item_id'],row['id'])).fetchone():raise ValueError('Another pending proposal already exists for this record')
            item=snapshot(db,row['item_id'])
            db.execute('UPDATE '+table+" SET status='queued',paused=false,attempts=0,revision=%s,next_at=now(),updated_at=now() WHERE "+field+'=%s',(item['revision'],int(ident)))
        elif operation=='cancel':db.execute('UPDATE '+table+" SET status=%s,paused=true,updated_at=now() WHERE "+field+'=%s',('dismissed' if kind=='enrichment' else 'skipped',int(ident)))
        else:db.execute('UPDATE '+table+' SET paused=%s,updated_at=now() WHERE '+field+'=%s',(operation=='pause',int(ident)))
        repo.audit(db,user['id'],'automation.job_'+operation,{'kind':kind,'id':int(ident)})
    return {'ok':True}


def require_legacy_provider(repo,item):
    """The retained legacy manual endpoints also honor administrator disable."""
    name={'movie':'tmdb','series':'tmdb','anime':'tmdb','book':'openlibrary','article':'source','recipe':'source'}.get(item['kind'])
    if item['kind']=='place' and item.get('attributes',{}).get('url'):name='source'
    if not name:return
    rows=repo.query('SELECT enabled,terms_acknowledged FROM studio_metadata_providers WHERE name=%s',(name,))
    if not rows or not rows[0]['enabled'] or not rows[0]['terms_acknowledged']:raise ValueError('Metadata provider disabled')
