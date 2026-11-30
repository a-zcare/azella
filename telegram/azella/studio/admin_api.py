"""Administration and personal organizer API; authorization independent of presentation."""
import asyncio
import os
from aiohttp import web
from azella.studio.accounts import can_view_unreviewed
from azella import modules,organizer


def install(app,repo,response):
    async def call(fn,*args,**kwargs):return await asyncio.to_thread(fn,*args,**kwargs)
    def telegram(request):
        ident=request['user'].get('telegram_id')
        if not ident:raise ValueError('Сначала свяжи Telegram в настройках профиля')
        return int(ident)
    def path():
        from pathlib import Path
        value=modules.database()
        if not Path(value).is_file():raise ValueError('Подключи существующую базу Telegram через DATABASE_PATH')
        return value

    def group_access(request,scope,write=False):
        from azella.studio.accounts import manages_group
        current=request['user']
        if current['role']=='group_admin' and scope and not manages_group(current,scope):raise web.HTTPForbidden()
        if write and not manages_group(current,scope):raise web.HTTPForbidden()

    def group_data(scope,data):
        if scope and set(data.get('enabled',{}))-modules.GROUP_MODULES:raise ValueError('Этот модуль настраивается глобально')
        return data

    async def module_state(request):
        scope=int(request.query.get('scope','0'));group_access(request,scope,request.method=='POST')
        if scope>0:raise ValueError('Нужен отрицательный ID группы')
        if request.method=='POST':
            data=group_data(scope,await request.json())
            await call(modules.update,path(),scope,data,'studio:'+str(request['user']['id']))
        full=request['user']['role']=='admin' or(request['user']['role']=='group_admin' and scope<0)
        if full:
            result=await call(modules.snapshot,modules.database(),scope)
            if request['user']['role']!='admin':result['fields']={};result['settings']={}
            return response(result)
        return response({'modules':[{'id':k,'effective':await call(modules.enabled,k,modules.database(),scope)} for k in modules.MODULES]})

    async def module_preview(request):
        scope=int(request.query.get('scope','0'));group_access(request,scope,True)
        data=group_data(scope,await request.json())
        return response(await call(modules.preview,path(),scope,data,'studio:'+str(request['user']['id'])))

    async def module_apply(request):
        scope=int(request.query.get('scope','0'));group_access(request,scope,True)
        data=await request.json()
        await call(modules.apply_preview,path(),scope,data.get('token'),'studio:'+str(request['user']['id']))
        return response({'ok':True})

    def admin(request):
        if request['user']['role']!='admin':raise web.HTTPForbidden()
        return request['user']['id']

    async def control_overview(request):
        from azella.studio.control import overview
        admin(request);return response(await call(overview,repo,modules.database()))

    async def diagnostics(request):
        from azella.studio.control import execute_probe
        actor=admin(request)
        return response(await execute_probe(repo,modules.database(),actor,await request.json()))

    async def access(request):
        admin(request)
        return response(dict(users=await call(repo.list_users),sessions=await call(repo.active_sessions,request.cookies.get('studio_session',''))))

    async def revoke(request):
        await call(repo.revoke_session,admin(request),int(request.match_info['id']))
        return response({'ok':True})

    async def audit(request):
        admin(request);offset=max(0,int(request.query.get('offset','0')))
        rows=await call(repo.query,'SELECT a.id,a.action,a.created_at,a.details,u.username FROM studio_audit a LEFT JOIN studio_users u ON u.id=a.user_id ORDER BY a.id DESC LIMIT 51 OFFSET %s',(offset,))
        return response(dict(rows=rows[:50],has_more=len(rows)>50,offset=offset))

    async def similar_matches(request):
        if not can_view_unreviewed(request['user']):raise web.HTTPForbidden()
        from azella.studio.control import matches
        return response(await call(matches,repo,int(request.match_info['id']),request['user']['id']))

    async def duplicate_decision(request):
        from azella.studio.accounts import allows
        from azella.studio.control import keep_both
        if not allows(request['user'],'library'):raise web.HTTPForbidden()
        return response(await call(keep_both,repo,request['user']['id'],await request.json()))

    async def commands(request):
        from azella import bot_commands
        scope=int(request.query.get('scope','0'));group_access(request,scope,True)
        return response(await call(bot_commands.snapshot,path(),scope))

    async def commands_preview(request):
        from azella import bot_commands
        scope=int(request.query.get('scope','0'));group_access(request,scope,True)
        return response(await call(bot_commands.preview,path(),scope,await request.json(),'studio:'+str(request['user']['id'])))

    async def commands_apply(request):
        from azella import bot_commands
        scope=int(request.query.get('scope','0'));group_access(request,scope,True)
        return response(await call(bot_commands.apply,path(),scope,(await request.json()).get('token'),'studio:'+str(request['user']['id'])))

    async def hub_entry(request):
        return response(await call(organizer.entry,path(),telegram(request),int(request.match_info['id'])))

    async def hub(request):
        user=telegram(request);database=path()
        if request.method=='POST':
            data=await request.json()
            return response(await call(organizer.action,database,user,data))
        return response(await call(organizer.view,database,user,request.query.get('q',''),int(request.query.get('offset','0')),request.query.get('state','all'),int(request.query['list_id']) if request.query.get('list_id') else None,int(request.query['member']) if request.query.get('member') else None))

    async def search_scopes(request):
        from azella.studio.library_transfers import accessible_libraries
        libraries=await call(accessible_libraries,modules.database(),request['user'])
        return response([dict(id=s.get('group_id',0),title='Общий каталог' if s['kind']=='global' else 'Группа '+str(s['group_id'])) for s in libraries if s['kind']!='personal'])

    def individual_organizer(user):
        if not user.get('telegram_id'):return False
        from azella.platform_access import enabled,AccessEngine
        if not enabled():return True
        engine=AccessEngine(modules.database());engine.initialize()
        return engine.authorize(int(user['telegram_id']),'hub',module_override='organizer').allowed

    async def search_rows(request):
        from azella.studio.universal_api import check,group_database,primary
        from azella_core.search import SearchIndex
        from azella_core.catalog_storage import reading
        import json
        q=request.query.get('q','').strip()[:200];scope=int(request.query.get('scope','0'));kind=request.query.get('kind','')
        from azella.studio.library_transfers import resolve_library
        try:await call(resolve_library,modules.database(),request['user'],{'kind':'group','group_id':scope} if scope else {'kind':'global'})
        except PermissionError:raise web.HTTPForbidden() from None
        result={'library':[],'personal':None,'personal_library':[],'scope':scope}
        if await call(modules.enabled,'library',modules.database(),scope):
            if scope:
                source=group_database(modules.database(),scope)
                if __import__('pathlib').Path(source).is_file():
                    with reading(source) as db:rows=[dict(r) for r in db.execute('SELECT * FROM items')]
                    result['library']=[dict(r,kind=r['category'],description=json.loads(r['payload']).get('description',''),group_scope=scope) for r in SearchIndex(rows).find(q,categories={kind} if kind else None,limit=30)]
            else:result['library']=await asyncio.to_thread(repo.items,query=q,kind=kind,limit=30,reviewed_only=not can_view_unreviewed(request['user']))
        if await call(individual_organizer,request['user']) and await call(modules.enabled,'organizer'):
            result['personal']=await call(organizer.view,path(),telegram(request),q,0,'active')
        if request['user'].get('telegram_id') and await call(modules.enabled,'library'):
            from azella.personal_libraries import PersonalLibrary
            try:
                await call(resolve_library,modules.database(),request['user'],{'kind':'personal'})
                private=PersonalLibrary(modules.database(),telegram(request))
                result['personal_library']=(await call(private.list,q,kind,limit=30))['rows']
            except PermissionError:pass
        return result

    async def search(request):
        if request.query.get('scope')=='all':
            from azella.studio.unified_search import search as unified
            q=request.query
            result=await asyncio.to_thread(unified,repo,modules.database(),request['user'],q.get('q',''),kind=q.get('kind',''),year=q.get('year',''),tag=q.get('tag',''),source=q.get('source',''),sort=q.get('sort','title'),offset=int(q.get('offset','0')),limit=int(q.get('limit','30')))
            result['personal']=None
            if await call(individual_organizer,request['user']) and await call(modules.enabled,'organizer'):
                result['personal']=await call(organizer.view,path(),telegram(request),q.get('q',''),0,'active')
            return response(result)
        return response(await search_rows(request))

    async def search_capture(request):
        from azella.studio.universal_api import check,group_database
        from azella_core.catalog_storage import reading
        import json
        if not await call(modules.enabled,'organizer') or not await call(individual_organizer,request['user']):raise web.HTTPForbidden()
        data=await request.json();scope=int(data.get('scope',0));ident=int(data['id'])
        from azella.studio.library_transfers import resolve_library
        try:await call(resolve_library,modules.database(),request['user'],{'kind':'group','group_id':scope} if scope else {'kind':'global'})
        except PermissionError:raise web.HTTPForbidden() from None
        if not await call(modules.enabled,'library',modules.database(),scope):raise web.HTTPForbidden()
        if scope:
            with reading(group_database(modules.database(),scope)) as db:row=db.execute('SELECT * FROM items WHERE id=?',(ident,)).fetchone()
            if not row:raise ValueError('Запись не найдена')
            payload=json.loads(row['payload'])
            if payload.get('_studio_archived') or payload.get('_studio_group_trashed_at'):raise ValueError('Запись не найдена')
            payload={k:v for k,v in payload.items() if not k.startswith('_') and k not in ('local_image','image_path','file_id')}
            title=row['title'];body=payload.get('description','')+'\n'+json.dumps(payload,ensure_ascii=False)
        else:
            row=await call(repo.item,ident,reviewed_only=not can_view_unreviewed(request['user']))
            if not row or row.get('archived'):raise ValueError('Запись не найдена')
            title=row['title'];body=row['description']+'\n'+json.dumps(row['attributes'],ensure_ascii=False)
        result=await call(organizer.action,path(),telegram(request),dict(operation='create',kind='capture',title=title,body=body[:8000],due=data.get('due'),source_key='studio-search:'+str(scope)+':'+str(ident)+(':'+str(data['due']) if data.get('due') else '')))
        return response(result)

    app.router.add_post('/api/modules/preview',module_preview);app.router.add_post('/api/modules/apply',module_apply)
    app.router.add_get('/api/control/overview',control_overview)
    app.router.add_post('/api/control/diagnostics',diagnostics)
    app.router.add_get('/api/control/access',access)
    app.router.add_post(r'/api/control/sessions/{id:\d+}',revoke)
    app.router.add_get('/api/control/audit',audit)
    app.router.add_get(r'/api/items/{id:\d+}/matches',similar_matches)
    app.router.add_post('/api/content/duplicate-decisions',duplicate_decision)
    app.router.add_get('/api/commands',commands)
    app.router.add_post('/api/commands/preview',commands_preview);app.router.add_post('/api/commands/apply',commands_apply)
    app.router.add_get('/api/modules',module_state);app.router.add_post('/api/modules',module_state)
    app.router.add_get(r'/api/organizer/{id:\d+}',hub_entry)
    app.router.add_get('/api/organizer',hub);app.router.add_post('/api/organizer',hub)
    app.router.add_get('/api/search/all',search)
    app.router.add_get('/api/search/scopes',search_scopes)
    app.router.add_post('/api/search/capture',search_capture)
