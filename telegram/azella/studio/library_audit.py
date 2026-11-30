"""Local bounded per-library audits and actor-bound reversible repair/merge plans."""
import asyncio
import copy
import hashlib
import json
import secrets
import time
from azella_core.catalog import encoded
from azella_core.catalog_storage import reading,transaction
from azella.studio.domain import normalized,normalize_attributes,strings
from azella.studio.library_transfers import resolve_library,sqlite_library,read_source,public_selector


def selector_key(selector):return encoded(public_selector(selector))

def identity(row):
    p=row['payload'];kind=row['category']
    if p.get('external_id'):return (kind,'external',str(p['external_id']))
    title=normalized(p.get('title',''))
    if kind in ('movie','series','anime') and p.get('year'):return (kind,title,str(p['year']))
    if kind=='book' and p.get('author'):return (kind,title,normalized(p['author']))
    if kind=='article' and p.get('url'):return (kind,'url',p['url'])
    return None


def scan(repo,root,user,selector,offset=0):
    if type(offset) is not int or not 0<=offset<=10000000:raise ValueError("Invalid audit page")
    library=resolve_library(root,user,selector)
    if library['kind']=='global':
        from azella.studio.accounts import can_view_unreviewed
        if not can_view_unreviewed(user):raise PermissionError('Editorial permission required')
        from azella.studio.quality import scan_library,report
        scan_library(repo,user['id']);return report(repo)
    path=sqlite_library(root,library)
    if not path.is_file():return dict(total=0,rows=[],duplicates=[],has_more=False)
    with reading(path) as db:
        cols={r[1] for r in db.execute('PRAGMA table_info(items)')}
        predicate="deleted_at IS NULL AND state!='archived'" if 'deleted_at' in cols else "coalesce(json_extract(payload,'$._studio_archived'),0)=0 AND json_extract(payload,'$._studio_group_trashed_at') IS NULL"
        count=db.execute('SELECT count(*) FROM items WHERE '+predicate).fetchone()[0]
        raw=db.execute('SELECT * FROM items WHERE '+predicate+' ORDER BY id LIMIT 500 OFFSET ?',(offset,)).fetchall()
        media_ids=set()
        if library['kind']=='personal' and db.execute("SELECT 1 FROM sqlite_master WHERE name='private_media_refs'").fetchone():
            media_ids={r[0] for r in db.execute('SELECT DISTINCT item_id FROM private_media_refs WHERE item_id IN (SELECT id FROM items WHERE '+predicate+' ORDER BY id LIMIT 500 OFFSET ?)',(offset,))}
    issues=[];duplicates=[];seen={}
    from azella.studio.quality import inspect_item
    for r in raw:
        p=json.loads(r['payload']);kind=r['category']
        revision=r['revision'] if library['kind']=='personal' else hashlib.sha256(r['payload'].encode()).hexdigest()
        media=[True] if r['id'] in media_ids else []
        row=dict(id=r['id'],payload=p,category=kind,revision=revision,media=media)
        item=dict(kind=kind,title=p.get('title',''),description=p.get('description',''),tags=p.get('tags',[]),sources=p.get('sources',[]),attributes=normalize_attributes({k:v for k,v in p.items() if k not in ('title','description','tags','sources')}),has_image=bool(row.get('media') or p.get('file_id') or p.get('image_path')))
        findings=inspect_item(item)
        score=max(0,100-10*len(findings))
        if findings:issues.append(dict(id=row['id'],title=p.get('title',''),revision=row['revision'],score=score,issues=findings))
        key=identity(row)
        if key:
            if key in seen:duplicates.append(dict(first=seen[key],second=row['id'],reason='Совпали внешний идентификатор или тип, название и год/автор',automatic=False))
            else:seen[key]=row['id']
    result=dict(total=count,rows=issues,duplicates=duplicates,has_more=count>offset+500,offset=offset,next_offset=offset+len(raw),scanned=len(raw),checked_at=time.time())
    with repo.connection() as db:
        db.execute('INSERT INTO studio_library_audits(user_id,selector,report) VALUES(%s,%s,%s::jsonb) ON CONFLICT(user_id,selector) DO UPDATE SET report=excluded.report,updated_at=now()', (user['id'],selector_key(library),json.dumps(result)))
    return result


def preview(repo,root,user,data):
    cleanup(repo)
    library=resolve_library(root,user,data.get('library'),write=True)
    if library['kind']=='global':raise ValueError('Используй существующий предпросмотр общей библиотеки')
    operation=data.get('operation');ids=data.get('ids')
    if operation not in ('normalize','merge') or not isinstance(ids,list) or not 1<=len(ids)<=100 or any(type(i)is not int or i<=0 for i in ids) or len(set(ids))!=len(ids):raise ValueError('Выбери до 100 уникальных карточек')
    rows=[read_source(repo,root,library,i) for i in ids];actions=[]
    if operation=='normalize':
        for before in rows:
            after=copy.deepcopy(before['payload']);after.update(normalize_attributes(after))
            if isinstance(after.get('tags'),(str,list)):after['tags']=strings(after.get('tags'))
            if after!=before['payload']:actions.append(dict(before=before,after=after,archive=False))
    else:
        if len(rows)!=2:raise ValueError('Для объединения выбери две карточки; первая будет основной')
        primary,other=rows
        if not identity(primary) or identity(primary)!=identity(other):raise ValueError('Нет надёжного совпадения; несвязанные произведения не объединяются')
        after=copy.deepcopy(primary['payload'])
        for k,v in other['payload'].items():
            if k.startswith('_'):continue
            if after.get(k) in (None,'',[],{}):after[k]=v
        if isinstance(primary['payload'].get('tags',[]),list) and isinstance(other['payload'].get('tags',[]),list):after['tags']=strings(primary['payload'].get('tags',[])+other['payload'].get('tags',[]))
        if library['kind']=='personal':
            digests={m['digest'] for r in rows for m in r.get('media',[])}
            if len(digests)>5:raise ValueError('После объединения было бы больше пяти изображений')
        elif primary.get('media') or other.get('media'):raise ValueError('Сначала сохрани изображения в основной карточке')
        actions=[dict(before=primary,after=after,archive=False,merge_from=other['id']),dict(before=other,after=other['payload'],archive=True)]
    if not actions:raise ValueError('Безопасных исправлений нет')
    token=secrets.token_urlsafe(24)
    with repo.connection() as db:
        db.execute('INSERT INTO studio_library_repairs(token,user_id,selector,actions) VALUES(%s,%s,%s::jsonb,%s::jsonb)',(token,user['id'],json.dumps(public_selector(library)),json.dumps(actions)))
    return dict(token=token,operation=operation,rows=[dict(id=a['before']['id'],before=a['before']['payload'],after=a['after'],archive=a['archive']) for a in actions])


def apply(repo,root,user,token):
    with repo.connection() as pg:
        plan=pg.execute('SELECT * FROM studio_library_repairs WHERE token=%s AND user_id=%s FOR UPDATE',(token,user['id'])).fetchone()
        if not plan or plan['status']!='preview':raise ValueError('Предпросмотр истёк или недоступен')
        durable=pg.execute("SELECT 1 FROM studio_enrichment_jobs WHERE plan_token=%s AND user_id=%s AND source= %s::jsonb AND status IN ('proposed','processing') AND NOT paused",(token,user['id'],json.dumps(plan['selector']))).fetchone() if plan['purpose']=='metadata' else None
        if time.time()-plan['created_at'].timestamp()>900 and not durable:raise ValueError('Предпросмотр истёк или недоступен')
        library=resolve_library(root,user,plan['selector'],write=True);path=sqlite_library(root,library)
        with transaction(path) as db:
            # Durable local receipt makes a lost PG commit safe to retry after restart.
            db.execute('CREATE TABLE IF NOT EXISTS library_repair_receipts(token TEXT PRIMARY KEY,created_at REAL NOT NULL)')
            if not db.execute('SELECT 1 FROM library_repair_receipts WHERE token=?',(token,)).fetchone():
                for action in plan['actions']:
                    old=action['before'];row=db.execute('SELECT * FROM items WHERE id=?',(old['id'],)).fetchone()
                    if not row:raise ValueError('Карточка удалена')
                    p=json.loads(row['payload']);current=row['revision'] if library['kind']=='personal' else hashlib.sha256(row['payload'].encode()).hexdigest()
                    if current!=old['revision'] or p!=old['payload']:raise ValueError('Карточки изменились после предпросмотра')
                for action in plan['actions']:
                    old=action['before'];after=action['after'];ident=old['id']
                    if library['kind']=='personal':
                        row=db.execute('SELECT * FROM items WHERE id=?',(ident,)).fetchone()
                        db.execute('INSERT INTO versions(item_id,revision,category,payload,state,actor,created_at) VALUES(?,?,?,?,?,?,?)',(ident,row['revision'],row['category'],row['payload'],row['state'],library['owner'],time.time()))
                        if action.get('merge_from'):
                            from azella.private_media import references
                            existing=references(db,ident);other_refs=references(db,action['merge_from'])
                            for digest in other_refs:
                                if digest not in existing:
                                    position=db.execute('SELECT coalesce(max(position),-1)+1 FROM private_media_refs WHERE item_id=?',(ident,)).fetchone()[0]
                                    db.execute('INSERT INTO private_media_refs VALUES(?,?,?)',(ident,digest,position));existing.append(digest)
                        db.execute('UPDATE items SET title=?,payload=?,revision=revision+1,state=?,updated_at=? WHERE id=?',(after['title'],encoded(after),'archived' if action['archive'] else 'draft',time.time(),ident))
                        db.execute('INSERT INTO actions(item_id,action,actor,created_at) VALUES(?,?,?,?)',(ident,'quality_merge' if action['archive'] else 'quality_repair',library['owner'],time.time()))
                    else:
                        db.execute('INSERT INTO catalog_versions(item_id,category,title,payload,reason,actor_id) VALUES(?,?,?,?,?,?)',(ident,old['category'],old['payload']['title'],encoded(old['payload']),'quality_repair',user.get('telegram_id')))
                        if action['archive']:after=dict(after,_studio_archived=True)
                        db.execute('UPDATE items SET title=?,payload=? WHERE id=?',(after['title'],encoded(after),ident))
                        db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)',('quality_repair',user.get('telegram_id'),encoded({'id':ident,'token':token})))
                db.execute('INSERT INTO library_repair_receipts VALUES(?,?)',(token,time.time()))
        pg.execute("UPDATE studio_library_repairs SET status='applied' WHERE token=%s",(token,))
        repo.audit(pg,user['id'],'library_quality_repair',{'token':token,'count':len(plan['actions'])})
    return dict(count=len(plan['actions']))


async def worker(repo,root):
    """Daily bounded local audit of configured identities; no network or paid APIs."""
    import logging
    while True:
        try:
            from azella.studio.operations import work_paused,user_work_allowed,heartbeat
            await asyncio.to_thread(cleanup,repo)
            from azella.modules import enabled
            if await asyncio.to_thread(enabled,'quality',root) and not await asyncio.to_thread(work_paused):
                state=await asyncio.to_thread(repo.query,"SELECT value FROM studio_operational_state WHERE key='library_audit_cursor'")
                cursor=int(state[0]['value'].get('user',0)) if state else 0
                users=await asyncio.to_thread(repo.query,'SELECT * FROM studio_users WHERE enabled AND telegram_id IS NOT NULL AND id>%s ORDER BY id LIMIT 5',(cursor,))
                if not users:users=await asyncio.to_thread(repo.query,'SELECT * FROM studio_users WHERE enabled AND telegram_id IS NOT NULL ORDER BY id LIMIT 5')
                for user in users:
                    from azella.studio.library_transfers import accessible_libraries
                    for selector in await asyncio.to_thread(accessible_libraries,root,user):
                        if selector['kind']=='global':continue
                        group=selector.get('group_id')
                        if not await asyncio.to_thread(user_work_allowed,repo,user['id'],'library',group):continue
                        previous=await asyncio.to_thread(repo.query,"SELECT report,updated_at>now()-interval '24 hours' AS recent FROM studio_library_audits WHERE user_id=%s AND selector=%s",(user['id'],encoded(selector)))
                        last=previous[0] if previous else None
                        if not last or last['report'].get('has_more') or not last['recent']:
                            offset=last['report'].get('next_offset',0) if last and last['report'].get('has_more') else 0
                            await asyncio.to_thread(scan,repo,root,user,selector,offset)
                        await asyncio.sleep(0)
                if users:
                    with repo.connection() as db:db.execute("INSERT INTO studio_operational_state(key,value) VALUES('library_audit_cursor',%s::jsonb) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()",(json.dumps({'user':users[-1]['id']}),))
            await asyncio.to_thread(heartbeat,repo,'library-audits')
        except asyncio.CancelledError:raise
        except Exception:logging.getLogger('studio').warning('library_audit_failed')
        await asyncio.sleep(60)


def cleanup(repo):
    """Remove expired payload previews and old diagnostic reports in small batches."""
    with repo.connection() as db:
        counts={}
        counts['previews']=db.execute("DELETE FROM studio_library_repairs WHERE token IN (SELECT token FROM studio_library_repairs WHERE NOT EXISTS(SELECT 1 FROM studio_enrichment_jobs j WHERE j.plan_token=studio_library_repairs.token AND j.status IN ('queued','processing','proposed')) AND ((status='preview' AND created_at<now()-interval '15 minutes') OR (status!='preview' AND created_at<now()-interval '24 hours')) ORDER BY created_at LIMIT 1000)").rowcount
        counts['audits']=db.execute("DELETE FROM studio_library_audits WHERE (user_id,selector) IN (SELECT user_id,selector FROM studio_library_audits WHERE updated_at<now()-interval '30 days' ORDER BY updated_at LIMIT 1000)").rowcount
        counts['checks']=db.execute("DELETE FROM studio_link_checks WHERE id IN (SELECT id FROM studio_link_checks WHERE created_at<now()-interval '30 days' ORDER BY created_at LIMIT 1000)").rowcount
        db.execute("UPDATE studio_link_checks SET status='cancelled' WHERE status='processing' AND attempts>=3 AND claimed_at<now()-interval '5 minutes'")
        return counts
