"""Content operations require the existing library grant; templates are admin-managed."""
import asyncio
from aiohttp import web
from azella.studio.accounts import can_view_unreviewed
from azella.studio.visibility import MEDIA_VISIBLE
from azella.studio import content_tools as tools


def install(app,repo,response):
    async def call(fn,*args,**kwargs):
        try:return await asyncio.to_thread(fn,*args,**kwargs)
        except PermissionError:raise web.HTTPForbidden() from None
    def actor(r):return r['user']['id']

    async def templates(request):
        if request.method=='GET':return response(await call(tools.templates,repo))
        if request['user']['role']!='admin':raise web.HTTPForbidden()
        d=await request.json()
        return response(await call(tools.save_template,repo,d['kind'],d['definition'],d['revision'],actor(request)))

    async def batches(request):
        if not can_view_unreviewed(request['user']):raise web.HTTPForbidden()
        if request.method=='GET':return response(await call(tools.batches,repo,actor(request)))
        return response(await call(tools.preview_bulk,repo,actor(request),await request.json()))

    async def batch_action(request):
        if not can_view_unreviewed(request['user']):raise web.HTTPForbidden()
        if request.method=='GET':return response(await call(tools.plan_report,repo,actor(request),request.match_info['id'],request.query.get('offset',0)))
        d=await request.json();token=request.match_info['id']
        if d.get('operation')=='undo':return response(await call(tools.undo_preview,repo,actor(request),token))
        if d.get('operation')!='apply':raise ValueError('Неизвестная операция')
        return response(await call(tools.apply_plan,repo,actor(request),token))

    async def history(request):
        if not can_view_unreviewed(request['user']):raise web.HTTPForbidden()
        ident=int(request.match_info['id'])
        if request.method=='GET':return response(await call(tools.history,repo,ident))
        d=await request.json()
        return response(await call(tools.restore_preview,repo,actor(request),ident,d['version'],d['revision']))

    async def enrichment(request):
        if not can_view_unreviewed(request['user']):raise web.HTTPForbidden()
        if request.method=='GET':return response(await call(tools.proposals,repo,actor(request),request.query.get('offset',0)))
        return response(await call(tools.queue_enrichment,repo,actor(request),await request.json()))

    async def enrichment_action(request):
        if not can_view_unreviewed(request['user']):raise web.HTTPForbidden()
        d=await request.json();ident=int(request.match_info['id'])
        if d.get('operation')=='preview':return response(await call(tools.proposal_preview,repo,actor(request),ident,d.get('fields')))
        if d.get('operation')!='dismiss':raise ValueError('Неизвестная операция')
        def dismiss():
            with repo.connection() as db:
                db.execute("UPDATE studio_enrichment_jobs SET status='dismissed',updated_at=now() WHERE id=%s AND user_id=%s AND status IN ('queued','processing','proposed','error','stale','empty')",(ident,actor(request)))
        await call(dismiss);return response({'ok':True})

    async def media_metadata(request):
        from azella.studio.quality import safe_url
        ident=int(request.match_info['id'])
        if request.method=='GET':
            rows=await call(repo.query,'SELECT m.id,m.attribution,m.license,m.source_url'+(',m.filename' if can_view_unreviewed(request['user']) else '')+' FROM studio_media m WHERE m.id=%s'+('' if can_view_unreviewed(request['user']) else ' AND '+MEDIA_VISIBLE),(ident,))
            if not rows:raise web.HTTPNotFound()
            return response(rows[0])
        d=await request.json()
        values={k:d.get(k,'') for k in ('attribution','license','source_url')}
        if any(not isinstance(v,str) or len(v)>2000 or '\x00' in v for v in values.values()):raise ValueError('Метаданные: текст до 2000 символов')
        if values['source_url'] and not safe_url(values['source_url']):raise ValueError('Нужна корректная HTTPS ссылка источника')
        def update():
            with repo.connection() as db:
                row=db.execute('SELECT * FROM studio_media WHERE id=%s FOR UPDATE',(ident,)).fetchone()
                if not row:raise ValueError('Медиафайл не найден')
                expected=d.get('expected')
                before={k:row[k] for k in values}
                if expected!=before:raise ValueError('Метаданные уже изменены. Открой их заново.')
                db.execute('UPDATE studio_media SET attribution=%s,license=%s,source_url=%s WHERE id=%s',(values['attribution'],values['license'],values['source_url'],ident))
                repo.audit(db,actor(request),'media_metadata_updated',{'id':ident,'before':before,'after':values})
        await call(update);return response({'ok':True})

    async def grid(request):
        from azella.studio.accounts import allows
        from azella.studio.grid import preview,validate
        if not allows(request['user'],'library'):raise web.HTTPForbidden()
        data=await request.json()
        fn=validate if data.get('validate_only') is True else preview
        return response(await call(fn,repo,actor(request),data))

    async def item_media(request):
        from azella.studio.accounts import allows
        from azella.studio.item_media import change
        if not allows(request['user'],'library'):raise web.HTTPForbidden()
        return response(await call(change,repo,actor(request),request.match_info['id'],await request.json()))

    async def duplicates(request):
        if not can_view_unreviewed(request['user']):raise web.HTTPForbidden()
        if request.method=='GET':return response(await call(tools.compare_duplicates,repo,request.query['first'],request.query['second']))
        return response(await call(tools.duplicate_preview,repo,actor(request),await request.json()))

    app.router.add_get('/api/content/templates',templates);app.router.add_post('/api/content/templates',templates)
    app.router.add_get('/api/content/batches',batches);app.router.add_post('/api/content/batches',batches)
    app.router.add_get('/api/content/batches/{id}',batch_action);app.router.add_post('/api/content/batches/{id}',batch_action)
    app.router.add_get(r'/api/content/history/{id:\d+}',history);app.router.add_post(r'/api/content/history/{id:\d+}',history)
    app.router.add_get('/api/content/enrichment',enrichment);app.router.add_post('/api/content/enrichment',enrichment)
    app.router.add_post(r'/api/content/enrichment/{id:\d+}',enrichment_action)
    app.router.add_get(r'/api/content/media/{id:\d+}',media_metadata);app.router.add_post(r'/api/content/media/{id:\d+}',media_metadata)
    app.router.add_get('/api/content/duplicates',duplicates);app.router.add_post('/api/content/duplicates',duplicates)

    app.router.add_post(r'/api/content/items/{id:\d+}/media',item_media)

    app.router.add_post('/api/content/grid',grid)
