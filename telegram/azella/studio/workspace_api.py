"""Authenticated workspace routes. Personal data is bound by a one-time Telegram challenge."""
import asyncio
import json
import os
from pathlib import Path
from aiohttp import web
from azella.studio.accounts import allows,can_view_unreviewed
from azella.studio.visibility import MEDIA_VISIBLE


def install(app,repo,response):
    async def call(fn,*args,**kwargs):return await asyncio.to_thread(fn,*args,**kwargs)
    def user(request):return request['user']['id']
    def sqlite_path():
        path=os.getenv('DATABASE_PATH','data/azella.sqlite3')
        if not Path(path).is_file():raise ValueError('База Telegram ещё не подключена')
        return path

    async def quality(request):
        if not can_view_unreviewed(request['user']):raise web.HTTPForbidden()
        from azella.studio.quality import report, scan_library
        if request.method == 'POST':
            return response(await call(scan_library, repo, user(request)))
        return response(await call(report, repo, request.query.get('offset', 0), request.query.get('limit', 50)))

    async def accounts(request):
        if request.method=='GET':return response(await call(repo.list_users))
        data=await request.json()
        await call(repo.account_action,user(request),int(request.match_info['id']),data['operation'],data)
        return response({'ok':True})

    async def password(request):
        data=await request.json()
        await call(repo.change_password,user(request),data['old_password'],data['password'])
        result=response({'ok':True});result.del_cookie('studio_session');return result

    async def link(request):return response({'command':'/studio_link '+await call(repo.link_code,user(request)),'expires_minutes':5})

    async def collections(request):
        if request.method=='GET':return response(await call(repo.collections,user(request),reviewed_only=not can_view_unreviewed(request['user'])))
        return response({'id':await call(repo.collection_action,user(request),await request.json(),reviewed_only=not can_view_unreviewed(request['user']))})

    async def collection_items(request):
        return response(await call(repo.collection_items,user(request),request.match_info['id'],request.query.get('offset',0),request.query.get('limit',60),reviewed_only=not can_view_unreviewed(request['user'])))

    async def digest(request):
        return response({'text':await call(repo.digest,user(request),int(request.match_info['id']),reviewed_only=not can_view_unreviewed(request['user']))})

    async def series(request):
        if request.method=='GET':return response(await call(repo.series,user(request)))
        return response({'id':await call(repo.create_series,user(request),await request.json())})

    async def series_action(request):
        await call(repo.toggle_series,user(request),int(request.match_info['id']),(await request.json())['enabled'])
        return response({'ok':True})

    async def operations(request):
        from azella.studio.operations import health_report,backup_bundle
        if request.method=='GET':return response(await call(health_report,repo))
        data=await request.json()
        if data.get('operation')!='backup':raise ValueError('Неизвестная операция')
        path=await call(backup_bundle,repo,os.getenv('STUDIO_BACKUP_DIRECTORY','data/backups/studio'),os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'),os.getenv('DATABASE_PATH','data/azella.sqlite3'))
        return response({'name':path.name,'verified':True})

    async def legacy_schedules(request):
        from azella_core.catalog_storage import reading,transaction
        path=os.getenv('DATABASE_PATH','data/azella.sqlite3')
        if not Path(path).is_file():return response([])
        def read():
            with reading(path) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='scheduled_posts'").fetchone():return []
                return [dict(r) for r in db.execute('SELECT * FROM scheduled_posts ORDER BY next_at DESC LIMIT 200')]
        if request.method=='GET':return response(await call(read))
        if not allows(request['user'],'publish'):raise web.HTTPForbidden()
        data=await request.json()
        def cancel():
            with transaction(path) as db:
                changed=db.execute('UPDATE scheduled_posts SET enabled=0 WHERE id=? AND enabled=1 AND next_at=?',(int(data['id']),data['next_at'])).rowcount
                if not changed:raise ValueError('Задание уже изменилось или отправляется')
                db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)',('studio_schedule_cancelled',None,json.dumps({'id':int(data['id'])})))
        await call(cancel);return response({'ok':True})

    async def conflicts(request):
        if request.method=='GET':return response(await call(repo.query,'SELECT * FROM studio_sync_conflicts ORDER BY id'))
        data=await request.json()
        if data.get('resolution') not in ('studio','telegram'):raise ValueError('Выбери версию')
        def resolve():
            with repo.connection() as db:
                row=db.execute('SELECT * FROM studio_sync_conflicts WHERE id=%s FOR UPDATE',(int(data['id']),)).fetchone()
                if not row or row['sqlite_hash']!=data['sqlite_hash'] or row['revision']!=int(data['revision']):raise ValueError('Конфликт изменился. Обнови страницу.')
                db.execute('UPDATE studio_sync_conflicts SET resolution=%s WHERE id=%s',(data['resolution'],row['id']))
                repo.audit(db,user(request),'sync_resolution_requested',{'id':row['id'],'resolution':data['resolution']})
        await call(resolve)
        from azella.studio.sync import sync_once
        return response(await call(sync_once,repo,sqlite_path()))

    async def preview(request):
        from azella.studio.recommendations import render
        from azella.studio.content_tools import snapshot, template_for
        def read():
            with repo.connection() as db:
                item=snapshot(db,int(request.match_info['id']),reviewed_only=not can_view_unreviewed(request['user']))
                item['publication_template']=template_for(db,item['kind'])['definition'].get('post_template','')
                return item
        value=await call(read)
        if not value:raise web.HTTPNotFound()
        return response({'text':render(value),'media':await call(repo.query,'SELECT m.id,m.mime'+(',m.filename' if can_view_unreviewed(request['user']) else '')+' FROM studio_media m WHERE m.id IN (SELECT media_id FROM studio_item_media WHERE item_id=%s)'+('' if can_view_unreviewed(request['user']) else ' AND '+MEDIA_VISIBLE)+' ORDER BY m.id',(value['id'],))})

    async def similar(request):
        ident=int(request.match_info['id'])
        if not await call(repo.item,ident,reviewed_only=not can_view_unreviewed(request['user'])):raise web.HTTPNotFound()
        return response(await call(repo.query,'''SELECT i.id,i.title,COUNT(t.tag_id) AS shared_tags FROM studio_items i
            JOIN studio_item_tags t ON t.item_id=i.id WHERE i.id!=%s AND i.trashed_at IS NULL AND NOT i.archived AND (%s OR i.lifecycle IN ('approved','published'))
            AND i.kind=(SELECT kind FROM studio_items WHERE id=%s) AND t.tag_id IN(SELECT tag_id FROM studio_item_tags WHERE item_id=%s)
            GROUP BY i.id ORDER BY shared_tags DESC,i.id DESC LIMIT 6''',(ident,can_view_unreviewed(request['user']),ident,ident)))

    async def personal(request):
        telegram=request['user'].get('telegram_id')
        if not telegram:return response({'linked':False,'favorites':[],'statuses':[],'history':[],'shopping':[]})
        from azella_core.catalog_storage import reading
        def read():
            with reading(sqlite_path()) as db:
                result={'linked':True}
                for name in ('favorites','statuses','recommendations'):
                    result['history' if name=='recommendations' else name]=[dict(r) for r in db.execute(f'SELECT i.id,i.title,i.payload,t.* FROM items i JOIN {name} t ON t.item_id=i.id WHERE t.user_id=? ORDER BY i.id DESC LIMIT 200',(telegram,))]
                result['shopping']=[dict(r) for r in db.execute('SELECT * FROM kitchen_shopping WHERE user_id=? ORDER BY name',(telegram,))]
                return result
        result=await call(read)
        history=await call(repo.query,'''SELECT i.id,i.title,r.recommended_at FROM studio_recommendations r
            JOIN studio_items i ON i.id=r.item_id WHERE r.actor=%s AND i.trashed_at IS NULL AND NOT i.archived AND (%s OR i.lifecycle IN ('approved','published')) ORDER BY r.recommended_at DESC LIMIT 200''',('telegram:'+str(telegram),can_view_unreviewed(request['user'])))
        titles={r['title'] for r in result['history']}
        result['history'].extend(r for r in history if r['title'] not in titles)
        return response(result)

    async def personal_action(request):
        telegram=request['user'].get('telegram_id')
        if not telegram:raise ValueError('Сначала свяжи Telegram в настройках профиля')
        data=await request.json();operation=data['operation']
        from azella_core.catalog_storage import transaction,reading
        path=sqlite_path()
        if operation in ('shopping_check','shopping_remove'):
            from azella.kitchen import Kitchen
            kitchen=Kitchen(path)
            if operation=='shopping_check':await kitchen.shopping_check(telegram,int(data['id']),bool(data.get('checked')))
            else:await kitchen.shopping_remove(telegram,int(data['id']))
            return response({'ok':True})
        def locate():
            with reading(path) as db:
                row=db.execute("SELECT * FROM items WHERE json_extract(payload,'$._studio_id')=?",(int(data['item_id']),)).fetchone()
                return dict(row) if row else None
        row=await call(locate)
        if not row:raise ValueError('Дождись синхронизации карточки с ботом')
        if operation=='shopping':
            from azella.kitchen import Kitchen
            def enabled():
                with reading(path) as db:
                    setting=db.execute("SELECT value FROM settings WHERE key='shopping_enabled'").fetchone()
                    return setting and setting[0]=='true'
            if not await call(enabled):raise ValueError('Список покупок выключен владельцем в настройках бота')
            if row['category']!='recipe' or not json.loads(row['payload']).get('ingredients'):raise ValueError('В рецепте нет структурированных ингредиентов')
            await Kitchen(path).shopping_add(telegram,[row['id']],int(data.get('servings',1)),'studio:'+str(data['request_key'])[:90])
        else:
            def write():
                with transaction(path) as db:
                    if operation=='favorite':
                        if db.execute('SELECT 1 FROM favorites WHERE user_id=? AND item_id=?',(telegram,row['id'])).fetchone():db.execute('DELETE FROM favorites WHERE user_id=? AND item_id=?',(telegram,row['id']))
                        else:db.execute('INSERT INTO favorites VALUES(?,?)',(telegram,row['id']))
                    elif operation=='status':
                        if data.get('status') not in ('done','skip','clear'):raise ValueError('Неверный статус')
                        if data['status']=='clear':db.execute('DELETE FROM statuses WHERE user_id=? AND item_id=?',(telegram,row['id']))
                        else:db.execute('INSERT INTO statuses VALUES(?,?,?) ON CONFLICT(user_id,item_id) DO UPDATE SET status=excluded.status',(telegram,row['id'],data['status']))
                    else:raise ValueError('Неизвестная операция')
            await call(write)
        return response({'ok':True})

    from azella.studio.content_api import install as install_content
    install_content(app,repo,response)
    app.router.add_get('/api/quality',quality)
    app.router.add_post('/api/quality',quality)
    app.router.add_get('/api/users',accounts)
    app.router.add_post(r'/api/users/{id:\d+}',accounts)
    app.router.add_post('/api/account/password',password)
    app.router.add_post('/api/account/link',link)
    app.router.add_get('/api/collections',collections);app.router.add_post('/api/collections',collections)
    app.router.add_get(r'/api/collections/{id:\d+}/items',collection_items)
    app.router.add_get(r'/api/collections/{id:\d+}/digest',digest)
    app.router.add_get('/api/series',series);app.router.add_post('/api/series',series)
    app.router.add_post(r'/api/series/{id:\d+}',series_action)
    app.router.add_get('/api/operations',operations);app.router.add_post('/api/operations',operations)
    app.router.add_get('/api/legacy-schedules',legacy_schedules);app.router.add_post('/api/legacy-schedules',legacy_schedules)
    app.router.add_get('/api/sync',conflicts);app.router.add_post('/api/sync',conflicts)
    app.router.add_get(r'/api/items/{id:\d+}/preview',preview)
    app.router.add_get(r'/api/items/{id:\d+}/similar',similar)
    app.router.add_get('/api/me',personal);app.router.add_post('/api/me',personal_action)
