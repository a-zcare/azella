"""Authenticated global-library review tools; private/group audit APIs stay scoped."""
import asyncio
from aiohttp import web
from azella.studio import quality_review as review
from azella.studio.accounts import allows


def install(app,repo,response):
    def authorize(request):
        if not allows(request['user'],'library'):raise web.HTTPForbidden()
    async def overview(request):
        authorize(request)
        if request.method=='GET':return response(await asyncio.to_thread(review.listing,repo,request.query.get('state'),request.query.get('offset',0)))
        try:result=await asyncio.to_thread(review.transition,repo,request['user'],await request.json())
        except PermissionError:raise web.HTTPForbidden() from None
        return response(result)
    async def repair(request):
        authorize(request);data=await request.json()
        return response(await asyncio.to_thread(review.repair_preview,repo,request['user']['id'],data.get('items')))
    async def links(request):
        authorize(request)
        from azella.modules import enabled
        if not await asyncio.to_thread(enabled,'quality'):
            if request.method=='GET':return response(dict(rows=[],disabled=True))
            raise web.HTTPForbidden(reason='Проверка качества выключена')
        if request.method=='POST':return response(await asyncio.to_thread(review.queue_links,repo,request['user']['id'],await request.json()))
        rows=await asyncio.to_thread(repo.query,'SELECT id,item_id,revision,status,attempts,result,created_at FROM studio_link_checks WHERE user_id=%s ORDER BY created_at DESC LIMIT 50',(request['user']['id'],))
        return response(dict(rows=rows))
    app.router.add_get('/api/content/review',overview);app.router.add_post('/api/content/review',overview)
    app.router.add_post('/api/content/review/repair-preview',repair)
    app.router.add_get('/api/content/review/links',links);app.router.add_post('/api/content/review/links',links)
