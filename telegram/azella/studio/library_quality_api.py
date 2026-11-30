"""Per-library diagnostics resolve both ownership and current entitlements."""
import asyncio
import json
import os
from aiohttp import web
from azella.studio import library_audit


def install(app,repo,response):
    root=os.getenv('DATABASE_PATH','data/azella.sqlite3')
    async def endpoint(request):
        from azella.studio.library_transfers import accessible_libraries
        try:
            from azella.modules import enabled
            if not await asyncio.to_thread(enabled,'quality',root):raise web.HTTPForbidden(reason='Проверка качества выключена')
            if request.method=='GET':return response(dict(libraries=await asyncio.to_thread(accessible_libraries,root,request['user'])))
            data=await request.json();operation=data.get('operation')
            if operation=='scan':result=await asyncio.to_thread(library_audit.scan,repo,root,request['user'],data.get('library'),data.get('offset',0))
            elif operation in ('normalize','merge'):result=await asyncio.to_thread(library_audit.preview,repo,root,request['user'],data)
            elif operation=='apply':result=await asyncio.to_thread(library_audit.apply,repo,root,request['user'],data.get('token'))
            else:raise ValueError('Неизвестное действие')
            return response(result)
        except PermissionError:raise web.HTTPForbidden() from None
    app.router.add_get('/api/library-quality',endpoint);app.router.add_post('/api/library-quality',endpoint)
