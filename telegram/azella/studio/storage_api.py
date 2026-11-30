"""Owner storage administration and own sticker identifiers, never upload bytes."""
import asyncio,os
from pathlib import Path
from aiohttp import web
from azella_core.catalog_storage import reading
from azella.studio import media,storage_tools

def install(app,repo,response):
    def owner(request):
        user=request['user'];ident=user.get('telegram_id')
        if user['role']!='admin' or type(ident) is not int or ident<=0 or str(ident)!=os.getenv('OWNER_ID'):raise web.HTTPForbidden()
        return user,os.getenv('STUDIO_MEDIA_DIRECTORY','data/media')
    async def status(request):
        user,folder=owner(request)
        result=await asyncio.to_thread(media.inventory,repo,folder)
        from azella.studio.version_retention import settings
        result['versions']=settings()
        return response(result)
    async def preview(request):
        user,folder=owner(request)
        return response(await asyncio.to_thread(storage_tools.preview,repo,folder,user['id']))
    async def apply(request):
        user,folder=owner(request);data=await request.json()
        return response(await asyncio.to_thread(storage_tools.apply,repo,folder,user['id'],data.get('token'),data.get('confirmed')))
    async def stickers(request):
        user=request['user'];ident=user.get('telegram_id')
        if type(ident) is not int or ident<=0:raise web.HTTPForbidden()
        from azella.modules import database
        if not Path(database()).is_file():return response(dict(packs=[],jobs=[]))
        with reading(database()) as db:
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            packs=[dict(r) for r in db.execute('SELECT name,title,url,item_count,created_at,updated_at FROM sticker_packs WHERE owner_id=? ORDER BY updated_at DESC LIMIT 100',(ident,))] if 'sticker_packs' in tables else []
            jobs=[dict(r) for r in db.execute('SELECT job_id,title,status,total,updated_at FROM sticker_jobs WHERE owner_id=? ORDER BY updated_at DESC LIMIT 100',(ident,))] if 'sticker_jobs' in tables else []
        return response(dict(packs=packs,jobs=jobs))
    app.router.add_get('/api/storage',status)
    app.router.add_post('/api/storage/preview',preview)
    app.router.add_post('/api/storage/apply',apply)
    app.router.add_get('/api/stickers',stickers)
