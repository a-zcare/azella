"""Private library endpoints: caller identity comes exclusively from the session."""
import asyncio
import json
from pathlib import Path
from aiohttp import web
from azella import modules
from azella.personal_libraries import PersonalLibrary


def install(app,repo,response):
    async def call(fn,*args,**kw):
        try:return await asyncio.to_thread(fn,*args,**kw)
        except PermissionError as exc:raise web.HTTPForbidden(reason=str(exc)[:200]) from None
    def library(request):
        ident=request['user'].get('telegram_id')
        if type(ident) is not int or ident<=0:raise web.HTTPForbidden(reason='Сначала свяжи Telegram в настройках профиля')
        if not modules.enabled('library'):raise web.HTTPForbidden(reason='Библиотека выключена')
        return PersonalLibrary(modules.database(),ident)
    async def records(request):
        lib=library(request)
        if request.method=='POST':
            from azella.private_media import decorate
            return response(await call(decorate,lib,await call(lib.change,await request.json())))
        p=request.query
        result=await call(lib.list,p.get('q',''),p.get('category',''),trash=p.get('trash')=='true',offset=p.get('offset',0),limit=p.get('limit',60),year=p.get('year'),tag=p.get('tag'),source=p.get('source'),state=p.get('state'))
        from azella.private_media import decorate_many
        result['rows']=await call(decorate_many,lib,result['rows'])
        return response(result)
    async def record(request):
        lib=library(request);ident=int(request.match_info['id'])
        value=await call(lib.get,ident)
        if not value:raise web.HTTPNotFound()
        from azella.private_media import decorate
        return response(dict(await call(decorate,lib,value),versions=await call(lib.history,ident)))
    async def bulk_create(request):
        lib=library(request)
        data=await request.json()
        if not isinstance(data,dict) or data.get('confirmed') is not True:
            raise ValueError('Confirm batch creation')
        return response(await call(lib.bulk_create,data.get('records')))

    async def bulk_edit(request):
        lib=library(request)
        data=await request.json()
        if not isinstance(data,dict) or data.get('confirmed') is not True:
            raise ValueError('Confirm batch editing')
        return response(await call(lib.bulk_edit,data.get('entries')))

    async def bulk_duplicate(request):
        lib=library(request)
        data=await request.json()
        if not isinstance(data,dict) or data.get('confirmed') is not True:
            raise ValueError('Confirm bulk duplication')
        return response(await call(lib.bulk_duplicate,data.get('entries')))

    async def bulk_restore(request):
        lib=library(request)
        data=await request.json()
        if not isinstance(data,dict) or data.get('confirmed') is not True:
            raise ValueError('Confirm bulk restoration')
        return response(await call(lib.bulk_restore,data.get('entries')))

    async def bulk_trash(request):
        lib=library(request)
        data=await request.json()
        if not isinstance(data,dict) or data.get('confirmed') is not True:
            raise ValueError('Confirm bulk deletion')
        return response(await call(lib.bulk_trash,data.get('entries')))

    async def duplicate(request):
        lib=library(request)
        ident=int(request.match_info['id'])
        data=await request.json()
        if not isinstance(data,dict) or type(data.get('revision')) is not int:
            raise ValueError('Current record revision is required')
        return response(await call(lib.duplicate,ident,revision=data['revision']))

    async def export(request):
        data=await call(library(request).export)
        result=response(dict(schema='azella.personal.v1',records=data))
        result.headers['Content-Disposition']='attachment; filename="azella-personal-library.json"'
        return result
    async def export_csv(request):
        from azella.personal_libraries import export_personal_csv
        lib=library(request)
        data=await call(export_personal_csv,lib.root,lib.user_id)
        return web.Response(text=data,content_type='text/csv',charset='utf-8',headers={'Content-Disposition':'attachment; filename="azella-personal-library.csv"'})
    async def import_preview(request):
        from azella.personal_libraries import preview_import
        lib=library(request)
        data=await request.post();upload=data.get('file')
        if upload is None or not hasattr(upload,'file'):raise ValueError('CSV or JSON file required')
        content=upload.file.read(12*1024*1024+1)
        mapping=json.loads(data.get('mapping') or '{}')
        return response(await call(preview_import,lib,upload.filename,content,mapping=mapping))
    async def import_apply(request):
        from azella.personal_libraries import apply_import
        lib=library(request)
        data=await request.json()
        return response(await call(apply_import,lib,data.get('token'),confirmed=data.get('confirmed')))
    async def import_page(request):
        from azella.private_import_jobs import preview_page
        return response(await call(preview_page,library(request),request.match_info['token'],offset=int(request.query.get('offset',0)),limit=int(request.query.get('limit',100))))
    async def import_jobs(request):
        from azella.private_import_jobs import list_own
        return response(await call(list_own,library(request)))
    async def import_job(request):
        from azella.private_import_jobs import status,cancel
        lib=library(request);ident=int(request.match_info['id'])
        if request.method=='POST':return response(await call(cancel,lib,ident))
        return response(await call(status,lib,ident))
    def media_library(request):
        lib=library(request)
        if not modules.enabled('media'):raise web.HTTPForbidden(reason='Изображения выключены')
        from azella.platform_access import AccessEngine,enabled
        if enabled():
            engine=AccessEngine(lib.root);engine.initialize()
            decision=engine.authorize(lib.user_id,'studio_add' if request.method=='POST' else 'search',module_override='media')
            if not decision.allowed:raise web.HTTPForbidden(reason=decision.reason)
        return lib
    async def media(request):
        from azella.private_media import image
        data=await call(image,media_library(request),request.match_info['digest'])
        if data is None:raise web.HTTPNotFound()
        return web.Response(body=data,content_type='image/webp',headers={'Cache-Control':'private, no-store'})
    async def image_upload(request):
        from azella.private_media import upload
        lib=media_library(request)
        data=await request.post();file=data.get('file')
        if file is None or not hasattr(file,'file'):raise ValueError('Image file required')
        revision=int(data.get('revision','0'))
        content=file.file.read(10*1024*1024+1)
        return response(await call(upload,lib,int(request.match_info['id']),revision,file.filename,content))
    async def image_url(request):
        from azella.private_media import upload
        from azella.studio.media import download_image
        lib=media_library(request)
        data=await request.json()
        if data.get('consent') is not True:raise ValueError('Подтверди скачивание изображения')
        ident=int(request.match_info['id']);revision=data.get('revision')
        current=await call(lib.get,ident)
        if not current or current['revision']!=revision:raise ValueError('Карточка изменилась')
        name,content,mime=await call(download_image,data.get('url'))
        return response(await call(upload,lib,ident,revision,name,content))

    async def image_detach(request):
        from azella.private_media import detach
        data=await request.json()
        if data.get('confirmed') is not True:raise ValueError('Confirm image removal')
        return response(await call(detach,media_library(request),int(request.match_info['id']),data.get('revision'),data.get('digest')))
    async def media_storage(request):
        from azella.private_media import inventory,cleanup
        lib=library(request)
        if request.method=='POST':
            data=await request.json()
            return response(await call(cleanup,lib,data.get('digests'),confirmed=data.get('confirmed')))
        return response(await call(inventory,lib))
    async def imports_worker(application):
        from azella.private_import_jobs import run
        from azella.studio.operations import heartbeat
        async def beat():
            while True:
                try:await call(heartbeat,repo,'private_imports')
                except Exception:
                    import logging
                    logging.getLogger('studio').warning('private_import_heartbeat_unavailable')
                await asyncio.sleep(60)
        async def supervise():
            jobs=asyncio.create_task(run(modules.database()))
            pulse=asyncio.create_task(beat())
            try:await asyncio.gather(jobs,pulse)
            finally:
                jobs.cancel();pulse.cancel()
                await asyncio.gather(jobs,pulse,return_exceptions=True)
        task=asyncio.create_task(supervise(),name='private-library-imports')
        application['private_import_worker']=task
        yield
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
    app.cleanup_ctx.append(imports_worker)
    app.router.add_get('/api/personal-library/import/preview/{token}',import_page)
    app.router.add_get('/api/personal-library/import/jobs',import_jobs)
    app.router.add_get(r'/api/personal-library/import/jobs/{id:\d+}',import_job)
    app.router.add_post(r'/api/personal-library/import/jobs/{id:\d+}/cancel',import_job)
    app.router.add_get(r'/api/personal-library/media/{digest:[a-f0-9]{64}}',media)
    app.router.add_get('/api/personal-library/storage',media_storage)
    app.router.add_post('/api/personal-library/storage/cleanup',media_storage)
    app.router.add_post(r'/api/personal-library/{id:\d+}/images',image_upload)
    app.router.add_post(r'/api/personal-library/{id:\d+}/images/detach',image_detach)
    app.router.add_post('/api/personal-library/bulk/create',bulk_create)
    app.router.add_post('/api/personal-library/bulk/edit',bulk_edit)
    app.router.add_post('/api/personal-library/bulk/duplicate',bulk_duplicate)
    app.router.add_post('/api/personal-library/bulk/trash',bulk_trash)
    app.router.add_post('/api/personal-library/bulk/restore',bulk_restore)
    app.router.add_post('/api/personal-library/import/preview',import_preview)
    app.router.add_post('/api/personal-library/import/apply',import_apply)
    app.router.add_get('/api/personal-library',records)
    app.router.add_post('/api/personal-library',records)
    app.router.add_get('/api/personal-library/export',export)
    app.router.add_get('/api/personal-library/export.csv',export_csv)
    app.router.add_post(r'/api/personal-library/{id:\d+}/duplicate',duplicate)
    app.router.add_get(r'/api/personal-library/{id:\d+}',record)

    app.router.add_post(r'/api/personal-library/{id:\d+}/images/url',image_url)
