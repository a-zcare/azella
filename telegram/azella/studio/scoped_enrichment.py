"""Source-scoped adapters for the existing enrichment queue and worker.

All private payload access is behind current grants and the enqueue-time identity.
PostgreSQL/SQLite commits use existing durable repair receipts, not false 2PC.
"""
import copy
import json
from datetime import datetime,timezone
from azella import modules
from azella.studio.library_transfers import resolve_library,read_source,public_selector,sqlite_library
from azella.studio.library2 import key
from azella.studio.metadata_discovery import PROVIDERS
from azella.studio.metadata_proposals import factual
from azella.studio.content_tools import fill_missing,changes


def access(repo,root,user,selector,owner=None):
    library=resolve_library(root,user,selector,write=True)
    if library['kind']=='global':raise ValueError('Use the shared catalog policy')
    if owner is not None and library.get('owner')!=owner:raise PermissionError('Linked identity changed')
    from azella.studio.operations import user_work_allowed,work_paused
    if work_paused() or not modules.enabled('enrichment',root,library.get('group_id',0)) or not user_work_allowed(repo,user['id'],'enrichment',library.get('group_id')):raise PermissionError('Enrichment unavailable for this source')
    return library


def actor(db,job):
    user=db.execute('SELECT * FROM studio_users WHERE id=%s AND enabled FOR SHARE',(job['user_id'],)).fetchone()
    if not user:raise PermissionError('Actor unavailable')
    return user


def item_from(row):
    p=row['payload']
    return dict(kind=p.get('_studio_kind',row['category']),title=p['title'],description=p.get('description',''),attributes=p,sources=p.get('sources',[]),tags=p.get('tags',[]))


def policy(repo,root,user,data):
    library=access(repo,root,user,data.get('library'));kind=data.get('kind');names=data.get('providers',[])
    if not repo.query('SELECT 1 FROM studio_types WHERE name=%s',(kind,)):raise ValueError('Unknown category')
    if not isinstance(names,list) or not 1<=len(names)<=6 or any(n not in PROVIDERS or not PROVIDERS[n]['automatic'] or kind not in PROVIDERS[n]['kinds'] for n in names):raise ValueError('Choose automatic providers for this category')
    for flag in ('enabled','auto_apply'):
        if type(data.get(flag,False)) is not bool:raise ValueError('Boolean policy required')
    if data.get('enabled') and data.get('consent') is not True:raise ValueError('Provider disclosure consent required')
    hours=data.get('interval_hours',24);limit=data.get('batch_limit',20);budget=data.get('daily_budget',50)
    if any(type(v) is not int for v in (hours,limit,budget)) or not 1<=hours<=8760 or not 1<=limit<=100 or not 1<=budget<=1000:raise ValueError('Invalid policy limits')
    auto_images=data.get('auto_images',False);basis=data.get('image_rights_basis','')
    if type(auto_images) is not bool or not isinstance(basis,str) or len(basis)>500 or '\x00' in basis:raise ValueError('Invalid image policy')
    if auto_images and (data.get('image_rights_confirmed') is not True or not basis.strip()):raise ValueError('Explicit image permission basis required')
    with repo.connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(1891700231)')
        old=db.execute('SELECT revision FROM studio_scoped_policies WHERE user_id=%s AND source_key=%s AND kind=%s FOR UPDATE',(user['id'],key(library),kind)).fetchone()
        if data.get('revision')!=(old['revision'] if old else 0):raise ValueError('Policy changed')
        db.execute('''INSERT INTO studio_scoped_policies(user_id,source_key,kind,source,source_owner,enabled,providers,auto_apply,interval_hours,batch_limit,daily_budget)
        VALUES(%s,%s,%s,%s::jsonb,%s,%s,%s::jsonb,%s,%s,%s,%s) ON CONFLICT(user_id,source_key,kind) DO UPDATE SET enabled=excluded.enabled,
        providers=excluded.providers,auto_apply=excluded.auto_apply,interval_hours=excluded.interval_hours,batch_limit=excluded.batch_limit,
        daily_budget=excluded.daily_budget,revision=studio_scoped_policies.revision+1,next_at=now()''',
        (user['id'],key(library),kind,json.dumps(public_selector(library)),library.get('owner'),data.get('enabled',False),json.dumps(names),data.get('auto_apply',False),hours,limit,budget))
        db.execute('UPDATE studio_scoped_policies SET auto_images=%s,image_rights_basis=%s WHERE user_id=%s AND source_key=%s AND kind=%s',(auto_images,basis,user['id'],key(library),kind))
        repo.audit(db,user['id'],'metadata.scoped_policy',{'kind':kind,'scope':library['kind'],'enabled':data.get('enabled',False)})
    return {'ok':True}


def enqueue(repo,root,user,data):
    library=access(repo,root,user,data.get('library'));selection=data.get('items')
    if data.get('consent') is not True:raise ValueError('Provider disclosure consent required')
    if not isinstance(selection,list) or not 1<=len(selection)<=100:raise ValueError('Select 1..100 records')
    purpose=data.get('purpose','metadata')
    if purpose not in ('metadata','images'):raise ValueError('Invalid job purpose')
    rows=[];seen=set()
    for selected in selection:
        ident=selected.get('id')
        if type(ident) is not int or ident in seen:raise ValueError('Unique record IDs required')
        seen.add(ident);row=read_source(repo,root,library,ident)
        if row['revision']!=selected.get('revision'):raise ValueError('Selection changed')
        rows.append(row)
    with repo.connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(1891700232)')
        pending=db.execute("SELECT count(*) AS n FROM studio_enrichment_jobs WHERE user_id=%s AND status IN ('queued','processing','proposed')",(user['id'],)).fetchone()['n']
        if pending+len(rows)>1000:raise ValueError('Pending job capacity reached')
        count=sum(insert(db,user,library,row,purpose=purpose) for row in rows)
        repo.audit(db,user['id'],'metadata.scoped_queued',{'count':count,'scope':library['kind']})
    return {'queued':count}


def insert(db,user,library,row,policy=None,purpose='metadata'):
    if policy and policy['auto_images'] and not row['media']:purpose='images'
    return bool(db.execute('''INSERT INTO studio_enrichment_jobs(user_id,item_id,revision,source,source_key,source_record_id,source_revision,source_owner,provider,purpose,auto_apply,policy_revision)
    VALUES(%s,NULL,0,%s::jsonb,%s,%s,%s::jsonb,%s,'auto',%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id''',
    (user['id'],json.dumps(public_selector(library)),key(library),row['id'],json.dumps(row['revision']),library.get('owner'),purpose,bool(policy and policy['auto_apply']),policy['revision'] if policy else None)).fetchone())


def load(repo,db,job,root):
    user=actor(db,job);library=access(repo,root,user,job['source'],job['source_owner'])
    row=read_source(repo,root,library,job['source_record_id'])
    return user,library,row


def claim(repo,db,job):
    try:
        user,library,row=load(repo,db,job,modules.database())
        if row['revision']!=job['source_revision'] and not job['plan_token']:raise ValueError('Stale source')
    except (ValueError,PermissionError):
        db.execute("UPDATE studio_enrichment_jobs SET status='stale',note='Source changed, deleted or grant revoked',updated_at=now() WHERE id=%s",(job['id'],));return None
    if job['attempts']>=3:
        db.execute("UPDATE studio_enrichment_jobs SET status='error' WHERE id=%s",(job['id'],));return None
    db.execute("UPDATE studio_enrichment_jobs SET status='processing',attempts=attempts+1,generation=generation+1,updated_at=now() WHERE id=%s",(job['id'],))
    return dict(job,item=item_from(row),generation=job['generation']+1)


async def discover(repo,job):
    from azella.studio.metadata_discovery import lookup
    policies=repo.query('SELECT * FROM studio_scoped_policies WHERE user_id=%s AND source_key=%s AND kind=%s',(job['user_id'],job['source_key'],job['item']['kind']))
    p=policies[0] if policies else None
    if job['policy_revision'] and (not p or not p['enabled'] or p['revision']!=job['policy_revision']):raise ValueError('Policy revoked')
    names=p['providers'] if p and p['enabled'] else [{'book':'openlibrary','anime':'anilist','movie':'tmdb','series':'tmdb'}.get(job['item']['kind'],'source')]
    # Reserve request budget before disclosure; retries also consume it.
    if p:
        with repo.connection() as db:
            reserved=db.execute('''UPDATE studio_scoped_policies SET used=CASE WHEN budget_day=current_date THEN used+1 ELSE 1 END,budget_day=current_date
              WHERE user_id=%s AND source_key=%s AND kind=%s AND (budget_day<>current_date OR used<daily_budget) RETURNING used''',(job['user_id'],job['source_key'],job['item']['kind'])).fetchone()
            if not reserved:raise ValueError('Daily metadata job budget exhausted')
    last=None
    for name in names:
        result=await lookup(job['item'],provider=name,repo=repo)
        if 'candidate' in result:return result
        choices=result.get('candidates',[])
        if choices and not choices[0]['requires_confirmation']:return await lookup(job['item'],choices[0],provider=name,repo=repo)
        last=result
    return dict(candidate=job['item'],images=[],confidence=0,confident=False,note='Ambiguous or absent match; use provider review',suggestions=(last or {}).get('candidates',[]))


def finish(repo,job,result):
    auto=False
    with repo.connection() as db:
        current=db.execute('SELECT * FROM studio_enrichment_jobs WHERE id=%s FOR UPDATE',(job['id'],)).fetchone()
        if not current or current['status']!='processing' or current['generation']!=job['generation']:return
        if current['paused']:
            db.execute("UPDATE studio_enrichment_jobs SET status='queued' WHERE id=%s",(job['id'],));return
        try:
            user,library,row=load(repo,db,current,modules.database())
            if row['revision']!=current['source_revision']:raise ValueError('Source changed')
        except (ValueError,PermissionError):
            db.execute("UPDATE studio_enrichment_jobs SET status='stale',note='Source changed, deleted or grant revoked' WHERE id=%s",(job['id'],));return
        original=item_from(row);candidate=fill_missing(original,factual(result['candidate']));diff=changes(original,candidate)
        status='proposed' if diff or result.get('images') else 'empty'
        db.execute('UPDATE studio_enrichment_jobs SET matched_provider=%s,status=%s,candidate=%s::jsonb,changes=%s::jsonb,images=%s::jsonb,confidence=%s,note=%s,updated_at=now() WHERE id=%s',
        (result.get('provider_id'),status,json.dumps(candidate),json.dumps(diff),json.dumps(result.get('images',[])[:5]),result.get('confidence'),str(result.get('note',''))[:500],job['id']))
        auto=bool(diff and current['purpose']=='metadata' and current['auto_apply'] and result.get('confident') is True and result.get('confidence',0)>=.95)
        if auto:
            policy=db.execute('SELECT * FROM studio_scoped_policies WHERE user_id=%s AND source_key=%s AND kind=%s FOR SHARE',(user['id'],current['source_key'],original['kind'])).fetchone()
            provider=db.execute('SELECT * FROM studio_metadata_providers WHERE name=%s FOR SHARE',(result.get('provider_id'),)).fetchone()
            from azella.studio.quality import inspect_item
            auto=bool(policy and policy['enabled'] and policy['auto_apply'] and policy['revision']==current['policy_revision'] and provider and provider['enabled'] and provider['terms_acknowledged'] and provider['name'] in policy['providers'] and not any(i['severity']=='error' for i in inspect_item(candidate)))
    if auto:apply(repo,modules.database(),user,job['id'],automatic=True)
    elif result.get('confident') is True and result.get('confidence',0)>=.95 and len(result.get('images',[]))==1:
        try:automatic_image(repo,job,result['images'][0])
        except Exception:
            with repo.connection() as db:db.execute("UPDATE studio_enrichment_jobs SET status='error',note='Image attachment failed; review source and retry',updated_at=now() WHERE id=%s AND generation=%s AND status='proposed'",(job['id'],job['generation']))


def apply(repo,root,user,ident,automatic=False):
    from azella.studio import metadata_proposals
    # Persist an immutable existing repair plan before SQLite commit; replay uses
    # its local receipt. The job lock fences cancellation and concurrent applies.
    with repo.connection() as db:
        job=db.execute('SELECT * FROM studio_enrichment_jobs WHERE id=%s FOR UPDATE',(ident,)).fetchone()
        if not job or job['user_id']!=user['id'] or not job['source']:raise PermissionError('Job unavailable')
        latest=actor(db,job);library=access(repo,root,latest,job['source'],job['source_owner'])
        if job['status']=='applied':return {'ok':True,'duplicate':True}
        if job['status'] not in ('proposed','processing') or job['paused']:raise ValueError('Job is not applicable')
        if automatic:
            p=db.execute('SELECT * FROM studio_scoped_policies WHERE user_id=%s AND source_key=%s AND kind=%s FOR SHARE',(user['id'],job['source_key'],job['candidate']['kind'])).fetchone()
            if not p or not p['enabled'] or not p['auto_apply'] or p['revision']!=job['policy_revision']:raise ValueError('Policy changed')
        if not job['plan_token']:
            plan=metadata_proposals.preview(repo,root,latest,dict(library=job['source'],id=job['source_record_id'],revision=job['source_revision'],candidate=job['candidate']))
            db.execute('UPDATE studio_enrichment_jobs SET plan_token=%s WHERE id=%s',(plan['token'],ident))
    with repo.connection() as db:
        job=db.execute('SELECT * FROM studio_enrichment_jobs WHERE id=%s FOR UPDATE',(ident,)).fetchone()
        latest=actor(db,job);access(repo,root,latest,job['source'],job['source_owner'])
        if job['status']=='applied':return {'ok':True,'duplicate':True}
        if job['paused'] or job['status'] not in ('proposed','processing'):raise ValueError('Job cancelled or paused')
        if automatic:
            p=db.execute('SELECT * FROM studio_scoped_policies WHERE user_id=%s AND source_key=%s AND kind=%s FOR SHARE',(user['id'],job['source_key'],job['candidate']['kind'])).fetchone()
            provider=db.execute('SELECT * FROM studio_metadata_providers WHERE name=%s FOR SHARE',(job['matched_provider'],)).fetchone()
            if not p or not p['enabled'] or not p['auto_apply'] or p['revision']!=job['policy_revision'] or not provider or not provider['enabled'] or not provider['terms_acknowledged'] or job['matched_provider'] not in p['providers']:raise ValueError('Policy or provider revoked')
        # Resolve again and ensure deletion is never resurrected, even on recovery.
        read_source(repo,root,resolve_library(root,latest,job['source'],write=True),job['source_record_id'])
        states=repo.query('SELECT status FROM studio_library_repairs WHERE token=%s AND user_id=%s',(job['plan_token'],user['id']))
        if not states or states[0]['status']!='applied':metadata_proposals.apply(repo,root,latest,job['plan_token'])
        db.execute("UPDATE studio_enrichment_jobs SET status='applied',updated_at=now() WHERE id=%s",(ident,))
        repo.audit(db,user['id'],'metadata.scoped_applied',{'job_id':ident})
    return {'ok':True}


def listing(repo,root,user):
    result=[]
    for job in repo.query('SELECT * FROM studio_enrichment_jobs WHERE user_id=%s AND source IS NOT NULL ORDER BY id DESC LIMIT 100',(user['id'],)):
        try:
            library=access(repo,root,user,job['source'],job['source_owner']);row=read_source(repo,root,library,job['source_record_id'])
        except (PermissionError,ValueError):continue
        result.append({k:job[k] for k in ('id','source','source_record_id','source_revision','status','paused','attempts','generation','note','created_at','updated_at','images','confidence','purpose','changes')}|dict(title=row['payload']['title'],progress=100 if job['status'] not in ('queued','processing') else 50 if job['status']=='processing' else 0))
    policies=[]
    for p in repo.query('SELECT * FROM studio_scoped_policies WHERE user_id=%s',(user['id'],)):
        try:access(repo,root,user,p['source'],p['source_owner'])
        except (PermissionError,ValueError):continue
        policies.append(p)
    return dict(jobs=result,policies=policies)


def control(repo,root,user,ident,operation):
    if operation=='apply':return apply(repo,root,user,ident)
    if operation not in ('pause','resume','cancel','retry'):raise ValueError('Invalid control')
    with repo.connection() as db:
        job=db.execute('SELECT * FROM studio_enrichment_jobs WHERE id=%s AND user_id=%s AND source IS NOT NULL FOR UPDATE',(ident,user['id'])).fetchone()
        if not job:raise PermissionError('Job unavailable')
        latest=actor(db,job);library=access(repo,root,latest,job['source'],job['source_owner'])
        if operation=='retry':
            if job['status']=='processing':raise ValueError('Current attempt is still running')
            row=read_source(repo,root,library,job['source_record_id'])
            if job['plan_token']:raise ValueError('Reconcile the durable application plan before retrying')
            db.execute("UPDATE studio_enrichment_jobs SET status='queued',paused=false,attempts=0,source_revision=%s::jsonb,next_at=now() WHERE id=%s",(json.dumps(row['revision']),ident))
        elif operation=='cancel':db.execute("UPDATE studio_enrichment_jobs SET status='dismissed',paused=true WHERE id=%s",(ident,))
        else:db.execute('UPDATE studio_enrichment_jobs SET paused=%s WHERE id=%s',(operation=='pause',ident))
        repo.audit(db,user['id'],'metadata.scoped_'+operation,{'job_id':ident})
    return {'ok':True}


def schedule(repo):
    from azella_core.catalog_storage import reading
    with repo.connection() as db:
        p=db.execute('SELECT * FROM studio_scoped_policies WHERE enabled AND next_at<=now() ORDER BY next_at FOR UPDATE SKIP LOCKED LIMIT 1').fetchone()
        if not p:return 0
        try:
            user=actor(db,p);library=access(repo,modules.database(),user,p['source'],p['source_owner'])
        except (ValueError,PermissionError):
            db.execute("UPDATE studio_scoped_policies SET next_at=now()+interval '1 hour' WHERE user_id=%s AND source_key=%s AND kind=%s",(p['user_id'],p['source_key'],p['kind']));return 0
        path=sqlite_library(modules.database(),library);rows=[]
        if path.is_file():
            with reading(path) as sql:
                rows=sql.execute('SELECT id FROM items WHERE id>? ORDER BY id LIMIT 100',(p['cursor_id'],)).fetchall()
        queued=0
        pending=db.execute("SELECT count(*) AS n FROM studio_enrichment_jobs WHERE user_id=%s AND status IN ('queued','processing','proposed')",(user['id'],)).fetchone()['n']
        for row in rows:
            if queued>=p['batch_limit'] or pending+queued>=1000:break
            try:record=read_source(repo,modules.database(),library,row['id'])
            except ValueError:continue
            item=item_from(record)
            if item['kind']!=p['kind']:continue
            if db.execute('SELECT 1 FROM studio_enrichment_jobs WHERE user_id=%s AND source_key=%s AND source_record_id=%s AND updated_at>now()-(%s*interval \'1 hour\')',(user['id'],p['source_key'],row['id'],p['interval_hours'])).fetchone():continue
            queued+=insert(db,user,library,record,p)
        cursor=rows[min(len(rows),max(1,p['batch_limit']))-1]['id'] if rows else 0
        db.execute("UPDATE studio_scoped_policies SET cursor_id=%s,next_at=now()+(interval_hours*interval '1 hour') WHERE user_id=%s AND source_key=%s AND kind=%s",(cursor,p['user_id'],p['source_key'],p['kind']))
        return queued


def automatic_image(repo,job,image):
    from azella.studio.metadata_discovery import image as checked_image
    from azella.studio.media import download_image
    from azella.studio.scoped_images import attach
    with repo.connection() as db:
        current=db.execute('SELECT * FROM studio_enrichment_jobs WHERE id=%s FOR UPDATE',(job['id'],)).fetchone()
        if not current or current['status']!='proposed' or current['paused'] or current['generation']!=job['generation']:return
        user,library,row=load(repo,db,current,modules.database())
        if row['media'] or row['revision']!=current['source_revision']:return
        p=db.execute('SELECT * FROM studio_scoped_policies WHERE user_id=%s AND source_key=%s AND kind=%s FOR SHARE',(user['id'],current['source_key'],item_from(row)['kind'])).fetchone()
        provider=db.execute('SELECT * FROM studio_metadata_providers WHERE name=%s FOR SHARE',(current['matched_provider'],)).fetchone()
        if not p or not p['enabled'] or not p['auto_images'] or not p['image_rights_basis'].strip() or p['revision']!=current['policy_revision'] or not provider or not provider['enabled'] or not provider['terms_acknowledged'] or current['matched_provider'] not in p['providers']:return
        if not checked_image(image.get('url'),image.get('source_url'),current['matched_provider']):raise ValueError('Unapproved image candidate')
        name,content,mime=download_image(image['url'])
        # The media service checks grants/revision again after the bounded fetch.
        attach(repo,modules.database(),user,dict(image,library=current['source'],id=row['id'],revision=row['revision'],license=p['image_rights_basis']),name,content)
        db.execute("UPDATE studio_enrichment_jobs SET status='applied',note='Missing cover attached with configured permission basis',updated_at=now() WHERE id=%s",(job['id'],))
        repo.audit(db,user['id'],'metadata.scoped_cover_added',{'job_id':job['id']})


def cleanup(repo):
    """Bound private result history; preserve unresolved durable application plans."""
    with repo.connection() as db:
        return db.execute("""DELETE FROM studio_enrichment_jobs WHERE id IN(
          SELECT id FROM studio_enrichment_jobs WHERE source IS NOT NULL AND (
          (status NOT IN ('queued','processing','proposed') AND updated_at<now()-interval '7 days') OR
          (status='proposed' AND plan_token IS NULL AND updated_at<now()-interval '30 days'))
          ORDER BY updated_at LIMIT 1000)""").rowcount
