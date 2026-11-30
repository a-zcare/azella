"""Authenticated privacy self-service; erasure needs the linked Owner and reauth."""
import asyncio
import json
import os
from pathlib import Path
import secrets

from aiohttp import web
from azella import modules,privacy
from azella.studio.auth import password_hash


def studio_export(repo,user):
    ident=user['id'];telegram=user['telegram_id']
    result={'account':{k:user.get(k) for k in ('id','username','role','telegram_id','capabilities','group_scopes')}}
    with repo.connection() as db:
        queries={
            'library_audits':('SELECT selector,report,updated_at FROM studio_library_audits WHERE user_id=%s',(ident,)),
            'library_repair_previews':('SELECT token,selector,actions,status,created_at FROM studio_library_repairs WHERE user_id=%s',(ident,)),
            'link_checks':('SELECT item_id,revision,urls,status,result,created_at FROM studio_link_checks WHERE user_id=%s',(ident,)),
            'scoped_metadata_jobs':('SELECT source,source_record_id,source_revision,status,candidate,changes,images,created_at FROM studio_enrichment_jobs WHERE user_id=%s AND source IS NOT NULL',(ident,)),
            'scoped_metadata_policies':('SELECT source,kind,enabled,providers,auto_apply,auto_images,interval_hours,batch_limit,daily_budget FROM studio_scoped_policies WHERE user_id=%s',(ident,)),
            'table_views':('SELECT name,document,revision FROM studio_table_views WHERE user_id=%s',(ident,)),
            'notification_preferences':('SELECT document,revision FROM studio_notification_preferences WHERE user_id=%s',(ident,)),
            'personal_progress':('SELECT library_key,record_id,document,revision,viewed_at,updated_at FROM studio_record_personal WHERE telegram_id=%s',(telegram,)),
            'saved_searches':('SELECT name,query,revision FROM studio_saved_searches WHERE user_id=%s',(ident,)),
            'search_history':('SELECT query,updated_at FROM studio_search_history WHERE user_id=%s',(ident,)),
            'library_profiles':('SELECT id,name,description,visibility,categories,cover_media_id,revision,created_at,updated_at FROM studio_library_profiles WHERE owner_id=%s',(ident,)),
            'collections':('SELECT id,name,description,library,mode,filters,sort,parent_id,visibility,revision,created_at,updated_at FROM studio_collections WHERE user_id=%s',(ident,)),
            'collection_refs':('SELECT r.* FROM studio_collection_refs r JOIN studio_collections c ON c.id=r.collection_id WHERE c.user_id=%s',(ident,)),
            'collection_memberships':('SELECT collection_id,role FROM studio_collection_members WHERE user_id=%s',(ident,)),
            'collection_items':('SELECT ci.* FROM studio_collection_items ci JOIN studio_collections c ON c.id=ci.collection_id WHERE c.user_id=%s',(ident,)),
            'sources':('SELECT id,name,url,kind,enabled,interval_minutes,created_at FROM studio_sources WHERE user_id=%s',(ident,)),
            'posts':('SELECT id,item_id,body,channel,destination,thread_id,status,scheduled_at,created_at FROM studio_posts WHERE created_by=%s',(ident,)),
            'recommendations':('SELECT * FROM studio_recommendations WHERE actor IN (%s,%s)',('telegram:'+str(telegram),'studio:'+str(ident))),
        }
        for name,(query,params) in queries.items():
            rows=db.execute(query+' LIMIT 10001',params).fetchall()
            if len(rows)>10000:raise ValueError('Слишком большой экспорт Studio. Запроси полную выгрузку у владельца.')
            result[name]=rows
    return result


def erase_studio(repo,telegram):
    """Disable credentials and minimize personal/account tables, preserving shared audit FKs."""
    from azella_core.api.identity import erase as core_erase
    from azella_core.api.auth import Principal
    core_erase(repo,Principal('studio','telegram',frozenset()),{'user_id':str(telegram),'confirmation':'DELETE MY PLATFORM DATA'})
    with repo.connection() as db:
        user=db.execute('SELECT * FROM studio_users WHERE telegram_id=%s FOR UPDATE',(telegram,)).fetchone()
        db.execute('DELETE FROM studio_record_personal WHERE telegram_id=%s',(telegram,))
        db.execute('DELETE FROM studio_library_profiles WHERE library_key=%s',('personal:'+str(telegram),))
        if not user:return dict(status='no_linked_account')
        ident=user['id']
        # Immutable transfer snapshots can contain unpublished private content.
        db.execute('DELETE FROM studio_transfers WHERE user_id=%s',(ident,))
        db.execute('DELETE FROM studio_storage_previews WHERE actor=%s',(ident,))
        db.execute('DELETE FROM studio_stepup_attempts WHERE user_id=%s',(ident,))
        db.execute('DELETE FROM studio_sessions WHERE user_id=%s',(ident,))
        db.execute('DELETE FROM studio_link_codes WHERE user_id=%s',(ident,))
        db.execute('DELETE FROM studio_library_audits WHERE user_id=%s',(ident,))
        db.execute('DELETE FROM studio_library_repairs WHERE user_id=%s',(ident,))
        db.execute('DELETE FROM studio_link_checks WHERE user_id=%s',(ident,))
        db.execute('DELETE FROM studio_collection_items WHERE collection_id IN(SELECT id FROM studio_collections WHERE user_id=%s)',(ident,))
        db.execute('DELETE FROM studio_collection_members WHERE user_id=%s',(ident,))
        db.execute('DELETE FROM studio_collections WHERE user_id=%s',(ident,))
        for table in ('studio_scoped_policies','studio_notification_preferences','studio_table_views','studio_action_tokens'):
            db.execute('DELETE FROM '+table+' WHERE user_id=%s',(ident,))
        db.execute('DELETE FROM studio_enrichment_jobs WHERE user_id=%s AND source IS NOT NULL',(ident,))
        db.execute('DELETE FROM studio_saved_searches WHERE user_id=%s',(ident,))
        db.execute('DELETE FROM studio_search_history WHERE user_id=%s',(ident,))
        db.execute('DELETE FROM studio_source_seen WHERE source_id IN(SELECT id FROM studio_sources WHERE user_id=%s)',(ident,))
        db.execute('DELETE FROM studio_source_runs WHERE source_id IN(SELECT id FROM studio_sources WHERE user_id=%s)',(ident,))
        db.execute('DELETE FROM studio_sources WHERE user_id=%s',(ident,))
        db.execute('DELETE FROM studio_imports WHERE user_id=%s',(ident,))
        db.execute('DELETE FROM studio_recommendations WHERE actor IN(%s,%s)',('telegram:'+str(telegram),'studio:'+str(ident)))
        db.execute('UPDATE studio_series SET enabled=false WHERE user_id=%s',(ident,))
        db.execute("UPDATE studio_posts SET status='cancelled',scheduled_at=NULL WHERE created_by=%s AND status IN('draft','approved','scheduled')",(ident,))
        db.execute("UPDATE studio_enrichment_jobs SET status='dismissed',candidate=NULL,changes='[]'::jsonb,note='' WHERE user_id=%s AND status IN('queued','processing','proposed')",(ident,))
        db.execute("DELETE FROM studio_batches WHERE user_id=%s AND status='preview'",(ident,))
        # Keep the surrogate user ID because shared content/audit FKs need it,
        # replace credentials and direct account identifiers with random values.
        pseudonym='deleted-'+str(ident)+'-'+secrets.token_hex(8)
        db.execute("UPDATE studio_users SET username=%s,password=%s,telegram_id=NULL,enabled=false,capabilities='{}'::jsonb,group_scopes='[]'::jsonb WHERE id=%s",(pseudonym,password_hash(secrets.token_urlsafe(32)),ident))
        repo.audit(db,None,'privacy_account_minimized',{'account_id':ident,'retained':'shared content and audit require operator review'})
        return dict(status='disabled_and_minimized',account_id=ident,retained='shared authored content, published messages and historical audit/version snapshots')


def install(app,repo,response):
    async def call(fn,*args,**kwargs):return await asyncio.to_thread(fn,*args,**kwargs)
    def database():
        path=modules.database()
        if not Path(path).is_file():raise ValueError('База Telegram ещё не подключена')
        return path
    def own(request):
        ident=request['user'].get('telegram_id')
        if type(ident) is not int or ident<=0:raise web.HTTPForbidden(reason='Сначала свяжи свой Telegram в настройках')
        return ident
    def owner(request):
        actor=own(request);value=os.getenv('OWNER_ID','')
        if not value.isdigit() or actor!=int(value) or request['user']['role']!='admin':raise web.HTTPForbidden(reason='Только владелец может обрабатывать заявки')
        return actor
    async def status(request):
        ident=request['user'].get('telegram_id')
        return response(dict(linked=bool(ident),requests=await call(privacy.requests,database(),int(ident)) if ident else [],retained_domains=privacy.RETAINED,owner=bool(ident and str(ident)==os.getenv('OWNER_ID') and request['user']['role']=='admin')))
    async def export(request):
        ident=own(request)
        result=await call(privacy.export_personal,database(),ident)
        result['studio']=await call(studio_export,repo,request['user'])
        from azella_core.api.identity import export as core_export
        from azella_core.api.auth import Principal
        result['core']=await call(core_export,repo,Principal('studio','telegram',frozenset()),{'user_id':str(ident)})
        # The path and identity are derived by the server, never query parameters.
        try:
            from azella.personal_libraries import export_personal_library
        except ImportError:
            result['limitations'].append('Separate personal content library export is not integrated; contact the operator.')
        else:
            result['personal_library']=await call(export_personal_library,database(),ident)
        body=json.dumps(result,ensure_ascii=False,default=str)
        if len(body.encode())>privacy.MAX_EXPORT_BYTES:raise ValueError('Экспорт больше 16 МБ. Обратись к владельцу.')
        return web.Response(text=body,content_type='application/json',headers={'Content-Disposition':'attachment; filename="azella-personal-data.json"'})
    async def request_deletion(request):
        ident=own(request);data=await request.json()
        if str(ident)==os.getenv('OWNER_ID'):raise ValueError('Удаление владельца выполняется отдельной локальной процедурой')
        return response(await call(privacy.request_deletion,database(),ident,confirmation=data.get('confirmation'),cooldown=int(os.getenv('AZELLA_PRIVACY_REQUEST_COOLDOWN_SECONDS','86400'))))
    async def review(request):
        owner(request)
        return response(await call(privacy.requests,database()))
    async def decide(request):
        actor=owner(request);data=await request.json()
        from azella.studio import reauth
        result=await call(reauth.confirm,repo,request.cookies.get('studio_session',''),request['user']['id'],data.get('password',''))
        if result=='throttled':raise web.HTTPTooManyRequests(reason='Подожди 15 минут перед повторной проверкой пароля')
        if result!='ok':raise web.HTTPForbidden(reason='Подтверди действие текущим паролем Studio')
        if data.get('approve') is True and data.get('confirmation')!='ERASE PERSONAL DATA':raise ValueError('Для удаления введи ERASE PERSONAL DATA')
        try:
            from azella.personal_libraries import erase_personal_library
        except ImportError:
            erase_library=None
        else:
            erase_library=lambda ident:erase_personal_library(database(),ident)
        try:result=await call(privacy.decide,database(),int(request.match_info['id']),actor=actor,owner_id=actor,approve=data.get('approve'),note=data.get('note',''),erase_studio=lambda ident:erase_studio(repo,ident),erase_library=erase_library)
        except PermissionError:raise web.HTTPForbidden()
        return response(result)
    app.router.add_get('/api/privacy',status)
    app.router.add_get('/api/privacy/export',export)
    app.router.add_post('/api/privacy/request',request_deletion)
    app.router.add_get('/api/privacy/requests',review)
    app.router.add_post(r'/api/privacy/requests/{id:\d+}',decide)
