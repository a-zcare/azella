"""Reviewed lifecycle, reversible deterministic repairs and explicit link diagnostics."""
import asyncio
import copy
from datetime import datetime, timezone
import http.client
import json
import secrets
import socket
import ssl

from azella.studio.domain import normalize_attributes, strings


def listing(repo, state=None, offset=0):
    states=('draft','pending_review','approved','published','archived')
    if state and state not in states:raise ValueError('Неизвестный статус')
    offset=max(0,min(100000,int(offset)))
    clause='AND lifecycle=%s' if state else ''
    params=(state,) if state else ()
    with repo.connection() as db:
        rows=db.execute('SELECT id,title,kind,revision,lifecycle,review_revision,reviewed_by,updated_at FROM studio_items WHERE trashed_at IS NULL '+clause+' ORDER BY updated_at DESC,id DESC LIMIT 100 OFFSET %s',params+(offset,)).fetchall()
        total=db.execute('SELECT count(*) AS n FROM studio_items WHERE trashed_at IS NULL '+clause,params).fetchone()['n']
        return dict(rows=rows,total=total,offset=offset,limit=100)


def transition(repo,user,data):
    from azella.studio.accounts import allows
    operation=data.get('operation')
    target={'submit':'pending_review','approve':'approved','reject':'draft','archive':'archived','draft':'draft'}.get(operation)
    if not target:raise ValueError('Неизвестное действие')
    if not allows(user,'library') or (operation in ('approve','reject') and not allows(user,'publish')):
        raise PermissionError('Недостаточно прав')
    with repo.connection() as db:
        row=db.execute('SELECT * FROM studio_items WHERE id=%s FOR UPDATE',(int(data['id']),)).fetchone()
        if not row or row['trashed_at']:raise ValueError('Карточка недоступна')
        if row['revision']!=int(data['revision']):raise ValueError('Карточка изменилась. Обнови страницу.')
        allowed={'submit':('draft',),'approve':('pending_review',),'reject':('pending_review','approved'),'archive':('draft','pending_review','approved','published'),'draft':('archived','approved','published')}
        if row['lifecycle'] not in allowed[operation]:raise ValueError('Недопустимый переход статуса')
        db.execute('UPDATE studio_items SET lifecycle=%s,archived=%s,review_revision=%s,reviewed_by=%s WHERE id=%s',
            (target,target=='archived',row['revision'] if target=='approved' else None,user['id'] if target=='approved' else None,row['id']))
        db.execute('INSERT INTO studio_content_reviews(item_id,revision,user_id,action) VALUES(%s,%s,%s,%s)',(row['id'],row['revision'],user['id'],operation))
        repo.audit(db,user['id'],'content_'+operation,{'id':row['id'],'revision':row['revision']})
        return dict(id=row['id'],lifecycle=target)


def repair_preview(repo,actor,items):
    from azella.studio.content_tools import selected,snapshot,changes,save_plan
    selection=selected(items)
    with repo.connection() as db:
        actions=[]
        for ident,revision in sorted(selection.items()):
            before=snapshot(db,ident)
            if before['revision']!=revision:raise ValueError('Выбор устарел. Обнови библиотеку.')
            after=copy.deepcopy(before)
            after['attributes']=normalize_attributes(after['attributes'])
            after['tags']=strings(after.get('tags',[]))
            if changes(before,after):
                after['editorial_state']='draft'
                actions.append(dict(before=before,after=after))
        return save_plan(repo,db,actor,'quality_repair',actions)


def queue_links(repo,actor,data):
    if data.get('consent') is not True:raise ValueError('Подтверди сетевую проверку ссылок: домены получат запрос HEAD')
    with repo.connection() as db:
        db.execute('SELECT id FROM studio_users WHERE id=%s FOR UPDATE',(actor,))
        row=db.execute('SELECT id,revision,attributes,sources FROM studio_items WHERE id=%s AND trashed_at IS NULL',(int(data['id']),)).fetchone()
        if not row or row['revision']!=int(data['revision']):raise ValueError('Карточка недоступна или изменилась')
        urls=list(dict.fromkeys([s.get('url') for s in row['sources'] if isinstance(s,dict) and isinstance(s.get('url'),str)]+([row['attributes']['url']] if isinstance(row['attributes'].get('url'),str) else [])))
        if not urls:raise ValueError('Нет ссылок для проверки')
        if len(urls)>20:raise ValueError('Проверяй до 20 ссылок за одно задание')
        pending=db.execute("SELECT id FROM studio_link_checks WHERE user_id=%s AND item_id=%s AND status IN ('queued','processing')",(actor,row['id'])).fetchone()
        if pending:return dict(id=pending['id'],status='queued')
        if db.execute("SELECT count(*) AS n FROM studio_link_checks WHERE user_id=%s AND status IN ('queued','processing')",(actor,)).fetchone()['n']>=20:raise ValueError('Дождись завершения предыдущих проверок')
        ident=secrets.token_urlsafe(24)
        db.execute('INSERT INTO studio_link_checks(id,user_id,item_id,revision,urls) VALUES(%s,%s,%s,%s,%s::jsonb)',(ident,actor,row['id'],row['revision'],json.dumps(urls)))
        repo.audit(db,actor,'content_link_check_requested',{'id':ident,'item_id':row['id'],'count':len(urls)})
        return dict(id=ident,status='queued')


def check_link(url):
    """Pinned socket + verified original TLS hostname, HEAD only, no redirect/body."""
    from azella.studio.source_import import checked_target
    try:parts,addresses=checked_target(url)
    except (ValueError,OSError):return dict(url=url,status='restricted',message='Домен не разрешён или адрес небезопасен')
    connection=http.client.HTTPSConnection(parts.hostname,timeout=5,context=ssl.create_default_context())
    try:
        raw=socket.create_connection((addresses[0],443),timeout=5)
        try:connection.sock=connection._context.wrap_socket(raw,server_hostname=parts.hostname)
        except BaseException:raw.close();raise
        connection.request('HEAD',parts.path+('?' + parts.query if parts.query else '') or '/',headers={'User-Agent':'AzellaStudio/1.0','Accept-Encoding':'identity'})
        response=connection.getresponse();code=response.status
        state='ok' if 200<=code<300 else 'broken' if code in (404,410) else 'redirect' if 300<=code<400 else 'restricted' if code in (401,403,405,429) else 'warning'
        return dict(url=url,status=state,http_status=code)
    except (OSError,http.client.HTTPException):return dict(url=url,status='unavailable')
    finally:connection.close()


def claim(repo):
    with repo.connection() as db:
        row=db.execute("SELECT * FROM studio_link_checks WHERE (status='queued' OR (status='processing' AND claimed_at<now()-interval '5 minutes')) AND next_at<=now() AND attempts<3 ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1").fetchone()
        if not row:return None
        db.execute("UPDATE studio_link_checks SET status='processing',claimed_at=now(),attempts=attempts+1 WHERE id=%s",(row['id'],))
        return dict(row,attempts=row['attempts']+1)


async def process_one(repo):
    from azella.studio.operations import work_paused,user_work_allowed
    if await asyncio.to_thread(work_paused):return False
    row=await asyncio.to_thread(claim,repo)
    if not row:return False
    async def allowed():return await asyncio.to_thread(user_work_allowed,repo,row['user_id'],'library')
    results=[]
    for url in row['urls']:
        if not await allowed():
            with repo.connection() as db:db.execute("UPDATE studio_link_checks SET status='cancelled' WHERE id=%s",(row['id'],))
            return False
        results.append(await asyncio.to_thread(check_link,url))
    with repo.connection() as db:
        current=db.execute('SELECT revision FROM studio_items WHERE id=%s AND trashed_at IS NULL',(row['item_id'],)).fetchone()
        stale=not current or current['revision']!=row['revision']
        retry=any(r['status']=='unavailable' for r in results) and row['attempts']<3
        db.execute("UPDATE studio_link_checks SET status=%s,result=%s::jsonb,next_at=now()+interval '1 minute' WHERE id=%s",('cancelled' if stale else 'queued' if retry else 'done',json.dumps(results),row['id']))
    return True


async def worker(repo):
    import logging
    while True:
        try:
            from azella.modules import enabled
            worked=await process_one(repo) if await asyncio.to_thread(enabled,'quality') else False
            from azella.studio.operations import heartbeat
            await asyncio.to_thread(heartbeat,repo,'link-checks')
            await asyncio.sleep(1 if worked else 15)
        except asyncio.CancelledError:raise
        except Exception:
            logging.getLogger('studio').warning('content_link_check_failed')
            await asyncio.sleep(15)
