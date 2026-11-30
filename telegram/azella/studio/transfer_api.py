"""Authenticated transfer preview, moderation and explicit application."""
import asyncio
from aiohttp import web
from azella.studio import library_transfers as transfers
from azella import modules


def install(app,repo,response):
    async def call(fn,*args,**kwargs):
        try:return await asyncio.to_thread(fn,*args,**kwargs)
        except PermissionError:raise web.HTTPForbidden() from None
    async def libraries(request):
        return response(await call(transfers.accessible_libraries,modules.database(),request['user']))
    async def plans(request):
        if request.method=='GET':return response(await call(transfers.plans,repo,modules.database(),request['user']))
        return response(await call(transfers.preview,repo,modules.database(),request['user'],await request.json()))
    async def action(request):
        data=await request.json();token=request.match_info['token'];user=request['user']
        try:
            if data.get('operation')=='reconcile':result=await call(transfers.reconcile,repo,modules.database(),user,token)
            elif data.get('operation')=='review':result=await call(transfers.review,repo,modules.database(),user,token,data.get('approved'))
            elif data.get('operation')=='apply':result=await call(transfers.apply,repo,modules.database(),user,token,confirmed=data.get('confirmed'))
            else:raise ValueError('Invalid transfer action')
        except PermissionError:raise web.HTTPForbidden() from None
        return response(result)
    async def search(request):
        from azella.studio.unified_search import search as find
        q=request.query
        return response(await call(find,repo,modules.database(),request['user'],q.get('q',''),kind=q.get('kind',''),year=q.get('year',''),tag=q.get('tag',''),source=q.get('source',''),sort=q.get('sort','title'),offset=int(q.get('offset','0')),limit=int(q.get('limit','30'))))
    app.router.add_get('/api/transfers/search',search)
    app.router.add_get('/api/transfers/libraries',libraries)
    app.router.add_get('/api/transfers',plans);app.router.add_post('/api/transfers',plans)
    app.router.add_post('/api/transfers/{token}',action)
