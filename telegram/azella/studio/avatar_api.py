"""Linked-owner group-photo controls; no alternate scheduler or notification path."""
import asyncio
import copy
from contextlib import asynccontextmanager
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import tempfile

import aiosqlite
from aiohttp import web
from azella.avatars import AvatarCalendar, AvatarManager, group_avatar_chat, MANIFEST, avatar_lease, validate_image, avatar_directory
from azella.storage import Storage
from azella.studio.release_center import require_owner


@lru_cache(maxsize=1)
def calendar_template(stamp):
    return AvatarCalendar()


@asynccontextmanager
async def manager_for_request():
    path=Path(os.getenv('DATABASE_PATH','data/azella.sqlite3')).resolve()
    if not path.is_file():raise ValueError('Existing bot database required; this page never creates or migrates one')
    store=Storage(path)
    store.db=await aiosqlite.connect(path.as_uri()+'?mode=rw',uri=True,timeout=1)
    store.db.row_factory=aiosqlite.Row
    try:
        calendar=copy.deepcopy(await asyncio.to_thread(calendar_template,MANIFEST.stat().st_mtime_ns))
        manager=AvatarManager(calendar,store,group_avatar_chat(),[])
        await manager.load_configuration()
        yield manager
    finally:await store.close()


async def state(manager):
    values,revision=await manager.configuration()
    selected,reason=await manager.selection(scope='group')
    rows=[]
    for name in manager.calendar.assets:
        title,kind,period=manager.calendar.describe(name)
        rows.append(dict(id=name,title=title,kind=kind,period=period,url='/api/operations/group-avatar/image/'+name))
    async with manager.store.db.execute("SELECT action,details,created_at FROM audit_log WHERE action IN ('avatar_error','avatar_group_updated','avatar_control') ORDER BY id DESC LIMIT 20") as cursor:
        history=[dict(r) for r in await cursor.fetchall()]
    return dict(chat_id=group_avatar_chat(),revision=revision,selected=selected,reason=reason,
        enabled=await manager.enabled('group'),writes_enabled=bool(group_avatar_chat()) and os.getenv('AZELLA_GROUP_AVATAR_WRITES','false').lower()=='true',
        schedule=manager.calendar.config['holidays'],images=rows,
        status=json.loads(await manager.store.setting('avatar_status:group','{}')),history=history,
        external_validation='NOT TESTED — permissions checked only on an explicitly approved apply')


def install(app,response):
    image_slots=asyncio.Semaphore(1)
    async def endpoint(request):
        await asyncio.to_thread(require_owner,request['user'])
        async with manager_for_request() as manager:
            if request.method=='GET':
                if 'name' in request.match_info:
                    path=manager.calendar.assets.get(request.match_info['name'])
                    if path is None:raise web.HTTPNotFound()
                    async with image_slots:
                        await asyncio.to_thread(validate_image,path)
                        if request.match_info['name'].startswith('upload_') and await asyncio.to_thread(lambda:hashlib.sha256(path.read_bytes()).hexdigest())!=request.match_info['name'][7:]:raise ValueError('Managed avatar hash mismatch')
                    result=web.FileResponse(path)
                    result.headers['Cache-Control']='no-store';result.headers['X-Content-Type-Options']='nosniff'
                    return result
            elif request.content_type=='multipart/form-data':
                reader=await request.multipart()
                field=await reader.next()
                if field is None or field.name!='image':raise ValueError('One image field is required')
                directory=avatar_directory(manager.store.path)
                directory.mkdir(parents=True,exist_ok=True,mode=0o700)
                extension='.png' if (field.filename or '').lower().endswith('.png') else '.jpg'
                # Streaming upload bounds memory; decoded content, not Content-Type, is authoritative.
                temporary=None
                try:
                    with tempfile.NamedTemporaryFile(dir=directory,suffix=extension,delete=False) as handle:
                        temporary=Path(handle.name);total=0;digest=hashlib.sha256()
                        while chunk:=await field.read_chunk():
                            total+=len(chunk)
                            if total>10_000_000:raise ValueError('Avatar exceeds 10 MB')
                            handle.write(chunk);digest.update(chunk)
                    try:await asyncio.to_thread(validate_image,temporary)
                    except (ValueError,OSError):raise ValueError('Invalid JPEG/PNG avatar, size or dimensions') from None
                    if await reader.next() is not None:raise ValueError('Upload one image at a time')
                    name='upload_'+digest.hexdigest()
                    with avatar_lease(manager.store.path):
                        uploads=json.loads(await manager.store.setting('avatar_uploads','{}'))
                        if name not in uploads and len(uploads)>=24:raise ValueError('At most 24 managed avatar uploads')
                        target=directory/(name+extension)
                        if target.is_symlink():raise ValueError('Symlink avatar is not permitted')
                        if target.exists():
                            if await asyncio.to_thread(lambda:hashlib.sha256(target.read_bytes()).hexdigest())!=digest.hexdigest():raise ValueError('Existing image hash mismatch')
                        else:temporary.replace(target)
                        uploads[name]=extension
                        await manager.store.set_setting('avatar_uploads',json.dumps(uploads))
                        await manager.store.audit('avatar_upload',request['user']['telegram_id'],{'image':name})
                    await manager.load_configuration()
                finally:
                    if temporary is not None:temporary.unlink(missing_ok=True)
            else:
                data=await request.json()
                if not isinstance(data,dict):raise ValueError('Avatar operation must be an object')
                bot=None
                if data.get('operation') in ('apply','default','auto') and os.getenv('AZELLA_GROUP_AVATAR_WRITES','false').lower()=='true':
                    from aiogram import Bot
                    if not os.getenv('BOT_TOKEN'):raise ValueError('Telegram credentials are unavailable')
                    bot=Bot(os.environ['BOT_TOKEN'])
                try:await manager.control(bot,data,request['user']['telegram_id'])
                finally:
                    if bot is not None:await bot.session.close()
            result=response(await state(manager));result.headers['Cache-Control']='no-store';return result
    app.router.add_get('/api/operations/group-avatar',endpoint)
    app.router.add_post('/api/operations/group-avatar',endpoint)
    app.router.add_get('/api/operations/group-avatar/image/{name}',endpoint)
