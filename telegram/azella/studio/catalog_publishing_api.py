"""Authenticated Studio controls for the one-destination catalog outbox."""
import asyncio
from aiohttp import web
from azella import catalog_publishing as publishing
from azella.studio.accounts import allows


def install(app,repo,response):
    async def call(fn,*args,**kw):
        try:return await asyncio.to_thread(fn,*args,**kw)
        except PermissionError:raise web.HTTPForbidden(reason='Publishing permission required')
        except publishing.Rejected as exc:raise web.HTTPBadRequest(reason=str(exc))
    def actor(request):
        if not allows(request['user'],'publish'):raise web.HTTPForbidden()
        return request['user']['id']
    async def dashboard(request):return response(await call(publishing.status,repo,actor(request),request.query.get('offset',0)))
    async def controls(request):
        user=actor(request);data=await request.json()
        if not isinstance(data,dict) or 'destination' in data or 'chat_id' in data:raise ValueError('Publishing destination is fixed')
        operation=request.match_info['operation']
        if operation=='preview' and data.get('mode')=='card':result=await call(publishing.item_preview,repo,user,data['item_id'])
        elif operation=='preview':result=await call(publishing.preview,repo,user,data.get('mode','new'),category=data.get('category') or None,item_id=data.get('item_id'),ids=data.get('ids'),categories=data.get('categories'),collection_id=data.get('collection_id'),scheduled_at=data.get('scheduled_at'))
        elif operation=='caption':result=await call(publishing.save_caption,repo,user,data)
        elif operation=='audit':result=await call(publishing.publication_audit,repo,user,category=data.get('category') or None)
        elif operation=='duplicate-review':result=await call(publishing.duplicate_review_page,repo,user,category=data.get('category') or None,after_id=data.get('after_id',0),limit=data.get('limit',50))
        elif operation=='route-check':result=await publishing.inspect_destination(repo,user)
        elif operation=='apply':result=await call(publishing.enqueue,repo,user,data['token'],data.get('confirmation'))
        elif operation=='settings':result=await call(publishing.configure,repo,user,data)
        elif operation=='retry':result=await call(publishing.retry,repo,user,data['id'])
        elif operation=='reconcile':result=await call(publishing.reconcile,repo,user,data['id'],data)
        elif operation=='adopt':result=await call(publishing.adopt,repo,user,data)
        else:raise web.HTTPNotFound()
        return response(result)
    app.router.add_get('/api/catalog-publishing',dashboard)
    app.router.add_post('/api/catalog-publishing/{operation}',controls)
