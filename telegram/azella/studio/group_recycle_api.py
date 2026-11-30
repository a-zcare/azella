"""Assigned-group recycle/history routes, with backend scope checks."""
import asyncio
from aiohttp import web
from azella import modules
from azella import group_recycle as recycle
from azella.studio import universal_api

def install(app,repo,response):
    def context(request):
        user=request['user'];scope=int(request.query.get('scope','0'))
        if scope>=0:raise ValueError('Выбери группу')
        universal_api.check(user,scope)
        root=modules.database()
        if not modules.enabled('library',root,scope):raise web.HTTPForbidden()
        return root,universal_api.group_database(root,scope),user,scope
    async def listing(request):
        root,path,user,scope=context(request)
        if request.method=='GET':return response(await asyncio.to_thread(recycle.listing,path,int(request.query.get('offset','0'))))
        value=await request.json();ident=int(value['id'])
        if value.get('operation')=='restore_version':
            result=await asyncio.to_thread(recycle.restore_version,path,user['id'],scope,ident,int(value['version']),value.get('fingerprint'),value.get('confirm'))
        else:
            result=await asyncio.to_thread(recycle.managed_change,root,path,user['id'],scope,ident,value.get('operation'),value.get('fingerprint'),value.get('confirm'))
        return response(result)
    async def history(request):
        root,path,user,scope=context(request)
        return response(await asyncio.to_thread(recycle.history,path,int(request.match_info['id'])))
    app.router.add_get('/api/recycle/groups',listing)
    app.router.add_post('/api/recycle/groups',listing)
    app.router.add_get(r'/api/recycle/groups/history/{id:\d+}',history)
