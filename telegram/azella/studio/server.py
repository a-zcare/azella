"""Local Studio HTTP server. Run with python -m azella.studio."""
import asyncio
from collections import defaultdict, deque
from datetime import datetime
import hmac
import json
import logging
import os
from pathlib import Path
import time

from aiohttp import web
from azella.studio.auth import verify
from azella.studio.domain import MAX_FILE, preview, read_import, text
from azella.studio.repository import Repository
from azella.studio.accounts import can_view_unreviewed
from azella.studio.visibility import MEDIA_VISIBLE,VISIBLE_POST

STATIC = Path(__file__).with_name('static')
LOG = logging.getLogger('studio')


def response(value, status=200):
    return web.Response(text=json.dumps(value, ensure_ascii=False, default=str), status=status,
                        content_type='application/json')


async def dbcall(function, *args, **kwargs):
    return await asyncio.to_thread(function, *args, **kwargs)


def create_app(repo=None, *, publish=False):
    repo = repo or Repository(os.getenv('STUDIO_DATABASE_URL'))
    attempts = defaultdict(deque)
    heavy_slots=asyncio.Semaphore(1)
    heavy_waiters=0
    allowed_hosts = {h.strip() for h in os.getenv('STUDIO_ALLOWED_HOSTS', 'localhost,127.0.0.1,::1,studio').split(',')}

    @web.middleware
    async def security(request, handler):
        nonlocal heavy_waiters
        try:
            if request.url.host not in allowed_hosts:
                raise web.HTTPForbidden(text='Host not allowed')
            if request.method not in ('GET', 'HEAD', 'OPTIONS'):
                origin = request.headers.get('Origin')
                expected_origin = os.getenv('STUDIO_PUBLIC_ORIGIN') or f'{request.scheme}://{request.host}'
                if origin and origin != expected_origin:
                    raise web.HTTPForbidden(text='Origin rejected')
            protected = request.path.startswith('/api/') and request.path not in ('/api/login', '/api/health')
            if protected:
                user = await dbcall(repo.session, request.cookies.get('studio_session', ''))
                if not user:
                    return response({'error': 'Войди в Studio'}, 401)
                request['user'] = user
                if user['role']=='group_admin' and request.path not in ('/api/me','/api/session','/api/logout','/api/platform/me') and not request.path.startswith(('/api/modules','/api/control','/api/commands','/api/universal','/api/account/','/api/organizer','/api/personal-library','/api/taxonomy','/api/search/','/api/privacy','/api/recycle/groups','/api/library-quality','/api/automation','/api/library2','/api/transfers','/api/stickers')):
                    raise web.HTTPForbidden(text='Для администратора группы доступны только назначенные области')
                from azella.platform_access import AccessEngine, enabled as private_enabled
                selector_checked=request.path.startswith(('/api/automation/scoped-jobs','/api/automation/scoped-policy','/api/automation/scoped-primary')) or request.path in ('/api/automation/lookup','/api/automation/assistant','/api/automation/catalog','/api/automation/media-info','/api/automation/images','/api/automation/views','/api/automation/preferences','/api/automation/recommendations','/api/automation/alerts','/api/automation/typed-proposal','/api/automation/proposal','/api/automation/apply') or request.path.startswith(('/api/library2','/api/transfers','/api/library-quality')) or (request.path=='/api/search/all' and request.method=='GET' and request.query.get('scope')=='all')
                if private_enabled() and not selector_checked and not request.path.startswith('/api/privacy') and request.path not in ('/api/me','/api/session','/api/logout','/api/platform/me','/api/account/link','/api/account/reauth'):
                    from azella import modules as platform_modules
                    access=AccessEngine(platform_modules.database())
                    await dbcall(access.initialize)
                    telegram_id=user.get('telegram_id')
                    from azella.modules import api_module as access_module
                    scoped_module=access_module(request.path)
                    action={'library':'search','media':'search','quality':'search','enrichment':'search','covers':'search','sources':'search','publishing':'schedulepost','ai':'ask','organizer':'hub','photos':'photo','imports':'studio_add','collections':'studio_collections','recipes':'recipes','personal':'favorites'}.get(scoped_module,'read')
                    writing=request.method not in ('GET','HEAD','OPTIONS')
                    # Navigation metadata still checks identity, password, blocks,
                    # subscription and maintenance, but needs no content command.
                    # The administrative override below protects full settings.
                    if (request.path=='/api/modules' and not writing) or (request.path=='/api/integrations' and not writing and user['role']!='admin') or request.path=='/api/account/password':action='access'
                    if writing and scoped_module in ('library','media','quality','enrichment','covers','sources'):
                        action='studio_add'
                    if writing and scoped_module=='publishing' and request.path in ('/api/posts','/api/series'):
                        action='studio_add'
                    # Group entitlement is admissible only for handlers whose complete
                    # operation is bound to that assigned group. Global routes
                    # cannot borrow an unrelated group subscription via ?scope.
                    group_scope=None
                    group_bound=('/api/modules','/api/commands','/api/universal','/api/search/','/api/recycle/groups')
                    if request.path.startswith(group_bound) and request.query.get('scope'):
                        selected=int(request.query['scope'])
                        if selected<0:
                            if user['role']!='admin' and selected not in user.get('group_scopes',[]):
                                return response({'error':'Эта группа не назначена'},403)
                            group_scope=selected
                    # A legacy Studio role cannot elevate a lower platform role.
                    global_administration=(user['role']=='admin' and request.path=='/api/integrations') or request.path.startswith(('/api/users','/api/operations','/api/sync','/api/control','/api/catalog-publishing/settings')) or (group_scope is None and request.path.startswith(('/api/commands','/api/universal'))) or (group_scope is None and user['role']=='admin' and request.path.startswith('/api/modules'))
                    administrative_write=request.method not in ('GET','HEAD','OPTIONS') and request.path.startswith(('/api/modules','/api/commands','/api/universal'))
                    if request.path in ('/api/automation/providers','/api/automation/policies') and writing:global_administration=True
                    if global_administration or administrative_write:action='admin'
                    minimum='Admin' if global_administration else 'Moderator' if writing and scoped_module=='publishing' and request.path not in ('/api/posts','/api/series') else 'User'
                    admission=await dbcall(access.authorize,int(telegram_id or 0),action,group_id=group_scope,module_override=scoped_module,minimum=minimum)
                    if not admission.allowed:
                        return response({'error':'Доступ Azella недоступен: '+admission.reason},403)
                from azella.modules import api_module,enabled
                module=api_module(request.path)
                if module and not await dbcall(enabled,module):
                    return response({'error':'Этот модуль выключен администратором'},403)
                if request.path.startswith('/api/modules') and request.method!='GET' and user['role'] not in ('admin','group_admin'):
                    return response({'error':'Нужны права администратора'},403)
                if request.path.startswith(('/api/users','/api/operations','/api/sync')) and user['role']!='admin':
                    return response({'error':'Нужны права администратора'},403)
                if request.method not in ('GET', 'HEAD'):
                    if not hmac.compare_digest(request.headers.get('X-CSRF-Token', ''), user['csrf']):
                        return response({'error': 'Сессия устарела. Обнови страницу.'}, 403)
                    from azella.studio.accounts import allows
                    personal=request.path in ('/api/account/discord-link','/api/account/reauth','/api/logout','/api/ai','/api/account/password','/api/account/link','/api/collections','/api/me','/api/organizer','/api/personal-library')
                    capability='ai' if request.path=='/api/ai/rewrite' else 'draft' if request.path in ('/api/posts','/api/series') or request.path.startswith('/api/series/') else 'library'
                    managed=request.path.startswith(('/api/privacy','/api/personal-library','/api/platform','/api/finance','/api/modules','/api/control','/api/commands','/api/universal','/api/catalog-publishing','/api/automation','/api/library2','/api/transfers','/api/library-quality','/api/recycle/groups')) or request.path.startswith(('/api/users','/api/operations','/api/sync','/api/posts/')) or request.path in ('/api/legacy-schedules','/api/search/capture')
                    if not personal and not managed and not allows(user,capability):
                        return response({'error':'Недостаточно прав для этого действия'},403)
                from azella.studio import reauth
                if reauth.required(request.path,request.method) and not await dbcall(reauth.valid,repo,request.cookies.get('studio_session',''),user['id']):
                    return response({'error':'Подтверди действие текущим паролем Studio','code':'reauth_required'},428)
            heavy=request.path in ('/api/automation/lookup','/api/automation/images','/api/library2/archive','/api/library2/image') or request.method=='POST' and (request.path.startswith(('/api/media','/api/import','/api/operations/group-avatar')) or request.path.startswith('/api/personal-library') and (request.path.endswith('/images') or '/images/' in request.path or '/import/preview' in request.path))
            if heavy:
                if heavy_waiters>=5:return response({'error':'Очередь обработки заполнена. Повтори позже.'},429)
                heavy_waiters+=1
                try:
                    async with heavy_slots:result=await handler(request)
                finally:heavy_waiters-=1
            else:result=await handler(request)
        except web.HTTPException as exc:
            result = response({'error': exc.reason}, exc.status)
        except (ValueError, TypeError, KeyError, UnicodeError) as exc:
            result = response({'error': str(exc)[:300]}, 400)
        except Exception as exc:
            # DB constraint exceptions are conflicts; no SQL, DSN or secrets in responses/logs.
            if getattr(exc, 'sqlstate', '') in ('23503', '23505', '23514'):
                result = response({'error': 'Конфликт данных: проверь тип, связи и дубликаты'}, 409)
            else:
                LOG.error('request_failed %s', type(exc).__name__)
                result = response({'error': 'Сервис временно недоступен'}, 503)
        result.headers.update({
            'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
            'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer',
            'X-Frame-Options': 'DENY'})
        result.headers.setdefault('Cache-Control', 'no-store')
        return result

    app = web.Application(client_max_size=MAX_FILE + 1024 * 1024, middlewares=[security])

    async def health(request):
        await dbcall(repo.query, 'SELECT 1')
        stopped = [task.get_name() for task in app.get('background', []) if task.done()]
        if app.get('worker') and app['worker'].done(): stopped.append('publications')
        if app.get('private_import_worker') and app['private_import_worker'].done():stopped.append('private-imports')
        return response({'status': 'degraded' if stopped else 'ok', 'stopped_workers': stopped}, 503 if stopped else 200)

    async def login(request):
        now, key = time.monotonic(), request.remote or 'unknown'
        if len(attempts) > 1000:
            for address in list(attempts):
                if not attempts[address] or attempts[address][-1] < now - 900:
                    del attempts[address]
            if len(attempts) > 1000:
                return response({'error': 'Попробуй позже'}, 429)
        queue = attempts[key]
        while queue and queue[0] < now - 900:
            queue.popleft()
        if len(queue) >= 8:
            return response({'error': 'Слишком много попыток. Подожди 15 минут.'}, 429)
        queue.append(now)
        from azella.studio import reauth
        if not await dbcall(reauth.reserve_login,repo,key):return response({'error':'Слишком много попыток. Подожди 15 минут.'},429)
        data = await request.json()
        username, password = text(data.get('username'), 80), data.get('password', '')
        user = await dbcall(repo.user, username)
        from azella.studio.auth import password_hash
        encoded = user['password'] if user else await dbcall(password_hash, 'unavailable-user-password', '00' * 16)
        valid = await dbcall(verify, password, encoded)
        if not user or not valid:
            return response({'error': 'Неверный логин или пароль'}, 401)
        try:token, csrf = await dbcall(repo.login, user)
        except PermissionError:return response({'error':'Неверный логин или пароль'},401)
        await dbcall(reauth.finish_login,repo,key)
        queue.clear()
        from azella.studio import reauth
        await dbcall(reauth.grant,repo,token,user)
        result = response({'id':user['id'],'csrf': csrf, 'role': user['role'], 'username': user['username'],'capabilities':user['capabilities'],'telegram_id':user['telegram_id'],'group_scopes':user.get('group_scopes',[])})
        result.set_cookie('studio_session', token, httponly=True, samesite='Strict', max_age=28800,
                          secure=os.getenv('STUDIO_COOKIE_SECURE', 'false').lower() == 'true')
        return result

    async def reauthenticate(request):
        from azella.studio import reauth
        data=await request.json()
        outcome=await dbcall(reauth.confirm,repo,request.cookies.get('studio_session',''),request['user']['id'],data.get('password',''))
        if outcome=='throttled':return response({'error':'Слишком много попыток. Подожди 15 минут.'},429)
        if outcome!='ok':return response({'error':'Неверный пароль или изменились права сессии'},403)
        return response({'ok':True,'expires_in':300})

    async def bot_tools(request):
        if request['user']['role']!='admin':
            return response({'error':'Нужны права администратора'},403)
        from azella.studio.bot_tools import sticker_link
        return response(await sticker_link())

    async def session(request):
        return response(request['user'])

    async def logout(request):
        await dbcall(repo.logout, request.cookies.get('studio_session', ''))
        result = response({'ok': True}); result.del_cookie('studio_session')
        return result

    async def dashboard(request):
        return response(await dbcall(repo.dashboard,reviewed_only=not can_view_unreviewed(request['user'])))

    async def items(request):
        if request.method == 'POST':
            data=await request.json()
            return response(await dbcall(repo.create_reviewed,data,request['user']['id']))
        p = request.query
        result=await dbcall(repo.items, p.get('q', ''), p.get('kind', ''),
                                    tags=p.getall('tag', []), attributes=json.loads(p.get('attributes', '{}')),
                                    sort=p.get('sort','newest'), missing_cover=p.get('missing_cover')=='true', editorial_state=p.get('editorial_state'), include_archived=p.get('include_archived')=='true', category=p.get('category'), limit=int(p.get('limit', 60)), offset=int(p.get('offset', 0)), reviewed_only=not can_view_unreviewed(request['user']))
        if p.get('q','').strip():
            try:
                from azella.studio.usage import search
                await dbcall(search,repo,p.get('kind',''))
            except Exception:LOG.warning('search_counter_unavailable')
        return response(result)

    async def item(request):
        if request.method == 'POST':
            data = await request.json()
            await dbcall(repo.update, int(request.match_info['id']), data, data['revision'],
                         request['user']['id'], archive=data.get('operation') == 'archive')
            return response({'ok': True})
        value = await dbcall(repo.item, int(request.match_info['id']),reviewed_only=not can_view_unreviewed(request['user']))
        if not value:
            raise web.HTTPNotFound()
        value['media'] = await dbcall(repo.query, 'SELECT m.* FROM studio_media m WHERE m.id IN (SELECT media_id FROM studio_item_media WHERE item_id=%s)'+('' if can_view_unreviewed(request['user']) else ' AND '+MEDIA_VISIBLE), (value['id'],))
        if can_view_unreviewed(request['user']):
            value['relations'] = await dbcall(repo.query, 'SELECT * FROM studio_relations WHERE source_id=%s OR target_id=%s', (value['id'], value['id']))
        else:
            value['relations'] = await dbcall(repo.query, "SELECT r.* FROM studio_relations r JOIN studio_items a ON a.id=r.source_id JOIN studio_items b ON b.id=r.target_id WHERE (r.source_id=%s OR r.target_id=%s) AND a.trashed_at IS NULL AND b.trashed_at IS NULL AND NOT a.archived AND NOT b.archived AND a.lifecycle IN ('approved','published') AND b.lifecycle IN ('approved','published')",(value['id'],value['id']))
        value['tags'] = [r['name'] for r in await dbcall(repo.query, 'SELECT t.name FROM studio_tags t JOIN studio_item_tags it ON it.tag_id=t.id WHERE it.item_id=%s', (value['id'],))]
        return response(value)

    async def taxonomy(request):
        if request.method == 'GET':
            return response(await dbcall(repo.taxonomy,reviewed_only=not can_view_unreviewed(request['user'])))
        data, user = await request.json(), request['user']['id']
        operation = data.get('operation')
        if operation == 'type':
            await dbcall(repo.create_type, data['name'], data.get('fields', []), user)
        elif operation == 'category':
            await dbcall(repo.category, data['name'], data.get('parent_id'), user)
        elif operation == 'categorize':
            await dbcall(repo.categorize, data['item_id'], data['category_id'], user)
        elif operation == 'link':
            await dbcall(repo.link, data['source_id'], data['target_id'], data['relation'], user)
        else:
            raise ValueError('Неизвестная операция')
        return response({'ok': True})

    async def genres(request):
        from azella.studio.genres import suggestions
        kind = request.query.get('kind', '')
        visible=" AND trashed_at IS NULL AND NOT archived"+(" AND lifecycle IN ('approved','published')" if not can_view_unreviewed(request['user']) else '')
        values = await dbcall(repo.query, "SELECT attributes->'genres' AS genres FROM studio_items WHERE kind=%s"+visible, (kind,))
        return response(suggestions(kind, [row['genres'] for row in values]))

    async def tag_suggestions(request):
        rows = await dbcall(repo.query, '''SELECT DISTINCT t.name FROM studio_tags t
            JOIN studio_item_tags it ON it.tag_id=t.id JOIN studio_items i ON i.id=it.item_id
            WHERE i.kind=%s AND i.trashed_at IS NULL AND NOT i.archived AND (%s OR i.lifecycle IN ('approved','published')) ORDER BY t.name LIMIT 500''', (request.query.get('kind', ''),can_view_unreviewed(request['user'])))
        return response([row['name'] for row in rows])

    async def covers(request):
        if not can_view_unreviewed(request['user']):raise web.HTTPForbidden()
        from azella.studio.covers import configure, report
        if request.method == 'POST':
            if request['user']['role'] != 'admin':
                raise web.HTTPForbidden()
            data = await request.json()
            await dbcall(configure, repo, request['user']['id'], data.get('enabled'), data.get('retry') is True,data.get('rights_confirmed') is True,data.get('rights_basis',''))
        return response(await dbcall(report, repo))

    async def upload_parts(request):
        reader = await request.multipart()
        fields, data, name, total = {}, None, None, 0
        async for part in reader:
            # Use bounded reads for every part, not only the declared file.
            value = bytearray()
            while chunk := await part.read_chunk(65536):
                total += len(chunk)
                if total > MAX_FILE:
                    raise ValueError('Общий размер загрузки: до 12 МБ')
                value.extend(chunk)
            if part.filename:
                if data is not None:
                    raise ValueError('Загрузи один файл или ZIP')
                name, data = Path(part.filename).name, bytes(value)
            else:
                fields[part.name] = bytes(value).decode('utf-8')
        if data is None:
            raise ValueError('Выбери файл')
        return name, data, fields

    async def resource_reservation(request,action,event_key,**amounts):
        from azella import quota_context, modules as quota_modules
        try:
            return await dbcall(quota_context.reserve,quota_modules.database(),int(request['user'].get('telegram_id') or 0),action,event_key,**amounts)
        except PermissionError as exc:raise web.HTTPForbidden(reason='Лимит или доступ: '+str(exc))

    async def quota_media_store(request,filename,content,*,event_key):
        import hashlib
        from azella.studio.media import store
        digest=hashlib.sha256(content).hexdigest()
        reservation=await resource_reservation(request,'access',event_key,media=1,storage_bytes=len(content),object_key='global:'+digest,module='media')
        folder=os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media')
        try:
            key=await dbcall(store,folder,filename,content)
        except ValueError:
            # A known capacity/validation rejection that wrote no asset releases
            # its reservation. Ambiguous disk/worker failures remain reserved.
            if not (Path(folder)/digest).exists():await dbcall(reservation.complete,success=False)
            raise
        return key,reservation

    async def import_preview(request):
        name, data, fields = await upload_parts(request)
        try:
            rows = await dbcall(read_import, name, data,
                                telegram_topics=json.loads(fields.get('telegram_topics', '{}')),
                                telegram_default_kind=fields.get('telegram_default_kind', ''))
        except (OSError, EOFError, StopIteration):
            raise ValueError('Не удалось прочитать файл импорта') from None
        mapping = json.loads(fields.get('mapping', '{}'))
        report = await dbcall(preview, rows, mapping, await dbcall(repo.identities),preserve_duplicates=False)
        from azella.studio.selective_import import configure_report
        report=await dbcall(configure_report,repo,report,json.loads(fields['kinds']) if fields.get('kinds') else None,fields.get('duplicate_mode','update' if fields.get('telegram_fill_missing')=='true' else 'skip'))
        telegram = None
        if hasattr(rows, 'summary'):
            from azella.studio.telegram_import import reconciliation
            # Keep Telegram provenance immutable through column mapping.
            if mapping:
                raise ValueError('Для Telegram используй настройки тем, а не сопоставление колонок')
            existing = await dbcall(repo.query, 'SELECT * FROM studio_items ORDER BY id')
            report = await dbcall(reconciliation, report, existing,
                                  fill_missing=fields.get('telegram_fill_missing') == 'true',preserve_duplicates=True)
            telegram = {'summary': dict(rows.summary), 'skipped': rows.skipped}
        if telegram:
            report=await dbcall(configure_report,repo,report,json.loads(fields['kinds']) if fields.get('kinds') else None,fields.get('duplicate_mode','update' if fields.get('telegram_fill_missing')=='true' else 'skip'))
        if hasattr(rows, 'media_assets'):
            from azella.studio.media import store
            for entry in report:
                asset = rows.media_assets.get(entry['row'])
                if asset and entry['status'] in ('ready','update'):
                    staged=[]
                    for asset_index,(filename,content,mime) in enumerate(asset if isinstance(asset,list) else [asset]):
                        import hashlib
                        digest,reservation=await quota_media_store(request,filename,content,event_key='studio-preview-media:'+str(request['user']['id'])+':'+hashlib.sha256(content).hexdigest())
                        await dbcall(reservation.complete,success=True)
                        metadata=getattr(rows,'media_metadata',{}).get(entry['row'],[])
                        details=metadata[asset_index] if asset_index<len(metadata) else {}
                        staged.append(dict(digest=digest,filename=filename,mime=mime,size=len(content),**details))
                    if isinstance(asset,list):entry['staged_media_assets']=staged
                    else:entry['staged_media']=staged[0]
        ident = await dbcall(repo.save_preview, rows, report, request['user']['id'])
        return response({'id': ident, 'columns': list(rows[0]) if rows else [], 'report': report,
                         'telegram': telegram})

    async def source_preview(request):
        from azella.studio.source_import import fetch, parse_source
        data=await request.json()
        if data.get('consent') is not True:raise ValueError('Подтверди чтение источника')
        url=text(data.get('url'),2000)
        kind=data.get('kind','article')
        if not await dbcall(repo.query,'SELECT 1 FROM studio_types WHERE name=%s',(kind,)):raise ValueError('Неизвестный тип')
        body,content_type=await dbcall(fetch,url)
        rows=await dbcall(parse_source,body,content_type,url,kind)
        report=await dbcall(preview,rows,{},await dbcall(repo.identities),preserve_duplicates=False)
        ident=await dbcall(repo.save_preview,rows,report,request['user']['id'])
        return response({'id':ident,'report':report})

    async def monitored_sources(request):
        from azella.studio.source_monitor import sources,configure
        if request.method=='GET':return response(await dbcall(sources,repo,request['user']['id']))
        return response({'id':await dbcall(configure,repo,request['user']['id'],await request.json())})

    async def saved_import(request):
        from azella.studio.source_monitor import import_report
        return response(await dbcall(import_report,repo,request['user']['id'],request.match_info['id']))

    async def import_commit(request):
        ident=(await request.json())['id']
        if not isinstance(ident,str) or not 1<=len(ident)<=100:raise ValueError('Некорректный импорт')
        jobs=await dbcall(repo.query,'SELECT report,status FROM studio_imports WHERE id=%s AND user_id=%s',(ident,request['user']['id']))
        if not jobs or jobs[0]['status']!='preview':raise ValueError('Импорт уже выполнен или недоступен')
        planned=sum(entry.get('status') in ('ready','update') for entry in jobs[0]['report'])
        reservation=await resource_reservation(request,'studio_add','studio-import:'+str(request['user']['id'])+':'+ident,imports=planned,module='imports')
        try:result=await dbcall(repo.commit_import,ident,request['user']['id'],details=True)
        except ValueError:
            await dbcall(reservation.complete,success=False)
            raise
        # The PostgreSQL import transaction is the durable receipt. A lost
        # response conservatively retains its admission reservation.
        await dbcall(reservation.complete,success=True,imports=result['count'])
        return response(result)

    async def export(request):
        # Paginated reads avoid silent truncation of large libraries.
        from azella.studio.selective_import import categories
        selected=await dbcall(categories,repo,request.query.getall('kind',[]) or None)
        rows=[]
        for kind in selected or ['']:
            offset=0
            while True:
                batch=await dbcall(repo.items,kind=kind,limit=2000,offset=offset,include_archived=can_view_unreviewed(request['user']),reviewed_only=not can_view_unreviewed(request['user']))
                # Export only portable public record data, not sync IDs or queue state.
                rows.extend({k:row[k] for k in ('id','kind','title','description','attributes','sources','tags')} for row in batch)
                if len(batch)<2000:break
                offset+=2000
        result = response(rows)
        result.headers['Content-Disposition'] = 'attachment; filename="azella-library.json"'
        return result

    async def media(request):
        from azella.studio.media import unpack, store
        if request.method == 'GET':
            if can_view_unreviewed(request['user']):return response(await dbcall(repo.query, 'SELECT * FROM studio_media ORDER BY id DESC LIMIT 200'))
            return response(await dbcall(repo.query,'SELECT m.id,m.mime,m.size FROM studio_media m WHERE '+MEDIA_VISIBLE+' ORDER BY m.id DESC LIMIT 200'))
        name, data, fields = await upload_parts(request)
        try:
            assets = await dbcall(unpack, name, data)
        except (OSError, EOFError):
            raise ValueError('Файл повреждён или имеет неверный формат') from None
        import secrets,hashlib
        retry=request.headers.get('Idempotency-Key') or secrets.token_urlsafe(24)
        if len(retry)>200:raise ValueError('Слишком длинный ключ повтора')
        batch=hashlib.sha256(retry.encode()).hexdigest()
        ids=[]
        for index,(filename,content,mime) in enumerate(assets):
            event_key='studio-media:'+str(request['user']['id'])+':'+batch+':'+str(index)
            key,reservation=await quota_media_store(request,filename,content,event_key=event_key)
            ids.append(await dbcall(repo.media,key,filename,mime,len(content),fields,request['user']['id']))
            await dbcall(reservation.complete,success=True)
        return response({'ids': ids})

    async def media_url(request):
        from azella.studio.media import download_image
        data=await request.json()
        if data.get('consent') is not True:raise ValueError('Подтверди скачивание изображения')
        ident=int(data.get('item_id',0))
        item=await dbcall(repo.item,ident)
        if not item:raise ValueError('Сначала сохрани карточку')
        if item['revision']!=data.get('revision'):raise ValueError('Карточка изменилась. Открой заново.')
        url=data.get('url')
        filename,content,mime=await dbcall(download_image,url)
        import hashlib
        key,reservation=await quota_media_store(request,filename,content,event_key='studio-url-image:'+str(request['user']['id'])+':'+str(ident)+':'+hashlib.sha256(content).hexdigest())
        media_id=await dbcall(repo.media,key,filename,mime,len(content),{'item_id':ident,'source_url':url,'license':data.get('license',''),'attribution':data.get('attribution',''),'revision':item['revision']},request['user']['id'])
        await dbcall(reservation.complete,success=True)
        return response({'id':media_id})

    async def media_file(request):
        clause='' if can_view_unreviewed(request['user']) else ' AND '+MEDIA_VISIBLE
        rows = await dbcall(repo.query, 'SELECT m.* FROM studio_media m WHERE m.id=%s'+clause, (int(request.match_info['id']),))
        if not rows:
            raise web.HTTPNotFound()
        value = rows[0]
        path = Path(os.getenv('STUDIO_MEDIA_DIRECTORY', 'data/studio-media')) / value['digest']
        if not path.is_file() or path.is_symlink() or path.parent.is_symlink():
            raise web.HTTPNotFound()
        width = request.query.get('width')
        if width is not None:
            if value['mime'] not in ('image/jpeg', 'image/png', 'image/webp') or width not in ('320', '640'):
                raise ValueError('Превью изображения: ширина 320 или 640')
            from azella.studio.media import thumbnail
            path = await dbcall(thumbnail, path.parent, value['digest'], int(width))
            return web.FileResponse(path, headers={
                'Content-Type': 'image/webp',
                'Cache-Control': 'private, no-store',
            })
        result = web.FileResponse(path,headers={'Cache-Control':'private, no-store'})
        result.content_type = value['mime']
        if value['mime'] not in ('image/jpeg', 'image/png', 'image/webp'):
            result.headers['Content-Disposition'] = 'attachment; filename="azella-file"'
        return result

    async def ai(request):
        from azella.studio.recommendations import recommend
        data = await request.json()
        question = text(data.get('question'), 700)
        actor='telegram:'+str(request['user']['telegram_id']) if request['user'].get('telegram_id') else 'studio:'+str(request['user']['id'])
        excluded=[]
        if request['user'].get('telegram_id') and Path(os.getenv('DATABASE_PATH','data/azella.sqlite3')).is_file():
            def ignored():
                from azella_core.catalog_storage import reading
                with reading(os.getenv('DATABASE_PATH','data/azella.sqlite3')) as db:
                    return [r[0] for r in db.execute("SELECT json_extract(i.payload,'$._studio_id') FROM items i JOIN statuses s ON s.item_id=i.id WHERE s.user_id=? AND s.status IN ('done','skip') AND json_valid(i.payload)",(request['user']['telegram_id'],)) if r[0] is not None]
            excluded=await dbcall(ignored)
        return response(await dbcall(recommend, repo, question,actor,excluded,reviewed_only=not can_view_unreviewed(request['user'])))

    async def enrich(request):
        from azella.studio.ai import enrichment
        data = await request.json()
        value = await dbcall(repo.item, int(data['item_id']),reviewed_only=not can_view_unreviewed(request['user']))
        if not value:
            raise web.HTTPNotFound()
        value['tags'] = [r['name'] for r in await dbcall(repo.query, 'SELECT t.name FROM studio_tags t JOIN studio_item_tags it ON it.tag_id=t.id WHERE it.item_id=%s', (value['id'],))]
        from azella.studio.platform_automation import require_legacy_provider
        await dbcall(require_legacy_provider,repo,value)
        return response(await enrichment(value))

    async def metadata(request):
        from azella.studio.metadata import lookup
        data = await request.json()
        if data.get('consent') is not True:
            raise ValueError('Подтверди поиск во внешнем источнике')
        kind=data.get('item',{}).get('kind')
        provider=(data.get('selection') or {}).get('provider') or {'movie':'tmdb','series':'tmdb','anime':'tmdb','book':'openlibrary'}.get(kind,'source')
        cfg=await dbcall(repo.query,'SELECT enabled,terms_acknowledged FROM studio_metadata_providers WHERE name=%s',(provider,))
        if not cfg or not cfg[0]['enabled'] or not cfg[0]['terms_acknowledged']:raise ValueError('Провайдер выключен администратором')
        return response(await lookup(data.get('item', {}), data.get('selection')))

    async def enrich_draft(request):
        from azella.studio.ai import enrichment
        from azella.studio.domain import validate_item
        data = await request.json()
        if data.get('consent') is not True:
            raise ValueError('Подтверди поиск метаданных во внешнем источнике')
        value = validate_item(data.get('item', {}))
        from azella.studio.platform_automation import require_legacy_provider
        await dbcall(require_legacy_provider,repo,value)
        return response(await enrichment(value))

    async def ai_rewrite(request):
        from azella.studio.ai import rewrite
        data = await request.json()
        value = await dbcall(repo.item, int(data['item_id']),reviewed_only=not can_view_unreviewed(request['user']))
        if not value:
            raise web.HTTPNotFound()
        result = await rewrite(value, data.get('consent'),telegram_user=request['user'].get('telegram_id'))
        with_user = request['user']['id']
        def record():
            with repo.connection() as db:
                repo.audit(db, with_user, 'ai_draft_generated', {'item_id': value['id'], 'provider': result['provider']})
        await dbcall(record)
        return response({key:value for key,value in result.items() if key!='provider'})

    async def posts(request):
        if request.method == 'GET':
            return response(await dbcall(repo.query, "SELECT p.*,(SELECT count(*) FROM studio_post_media pm WHERE pm.post_id=p.id) AS album_count FROM studio_posts p WHERE %s OR (p.status='sent' AND "+VISIBLE_POST+") ORDER BY id DESC LIMIT 200",(can_view_unreviewed(request['user']),)))
        from azella.studio.publications import allowed_destination
        data = await request.json()
        data.setdefault('channel', 'telegram')
        if not allowed_destination(data):
            raise ValueError('Адресат не разрешён в настройках интеграции')
        return response({'id': await dbcall(repo.post, data, request['user']['id'])})

    async def post_action(request):
        data = await request.json()
        from azella.studio.accounts import allows
        if data['action']=='edit':
            rows=await dbcall(repo.query,'SELECT created_by FROM studio_posts WHERE id=%s',(int(request.match_info['id']),))
            if not allows(request['user'],'draft') or not rows or(request['user']['role']!='admin' and rows[0]['created_by']!=request['user']['id']):raise web.HTTPForbidden()
            await dbcall(repo.edit_post,int(request.match_info['id']),data,request['user']['id'])
            return response({'ok':True})
        if not allows(request['user'],'publish'):raise web.HTTPForbidden()
        if data['action'] == 'reconcile':
            if data.get('verified') is not True:
                raise ValueError('Сначала проверь публикацию в канале')
            await dbcall(repo.reconcile, int(request.match_info['id']), request['user']['id'], data.get('remote_id'))
            return response({'ok': True})
        await dbcall(repo.transition, int(request.match_info['id']), data['action'], request['user']['id'], data.get('when'))
        return response({'ok': True})

    async def integrations(request):
        if request['user']['role']!='admin':return response({'role':request['user']['role']})
        return response({'telegram': bool(os.getenv('BOT_TOKEN')), 'destinations': os.getenv('STUDIO_TELEGRAM_DESTINATIONS', ''),
                         'facebook': bool(os.getenv('META_PAGE_ACCESS_TOKEN')), 'page_id': os.getenv('META_PAGE_ID', ''),
                         'graph_version': os.getenv('META_GRAPH_VERSION', ''), 'ai_provider': os.getenv('AI_PROVIDER', 'none'),
                         'publishing': publish, 'role': request['user']['role']})

    async def users(request):
        data = await request.json()
        return response({'id': await dbcall(repo.create_user, data['username'], data['password'], data['role'],data.get('group_scopes',[]))})

    async def static(request):
        name = request.match_info.get('name', 'index.html')
        if name not in ('index.html', 'app.js', 'workspace.js', 'content.js', 'library-tools.js', 'automation.js', 'admin.js', 'control.js','universal.js', 'access.js', 'privacy.js', 'finance.js', 'personal-library.js', 'jobs.js', 'navigation.js', 'recycle.js', 'storage.js', 'transfers.js', 'review.js', 'group-recycle.js', 'catalog-publishing.js', 'grid-editor.js','library2.js','automation-center.js','platform-completion.js','platforms.js','group-avatar.js', 'style.css'):
            raise web.HTTPNotFound()
        return web.FileResponse(STATIC / name)

    app.router.add_get('/api/health', health)
    app.router.add_post('/api/login', login)
    app.router.add_post('/api/account/reauth', reauthenticate)
    app.router.add_get('/api/session', session)
    app.router.add_get('/api/bot/tools',bot_tools)
    app.router.add_post('/api/logout', logout)
    app.router.add_get('/api/dashboard', dashboard)
    app.router.add_get('/api/items', items)
    app.router.add_post('/api/items', items)
    app.router.add_get(r'/api/items/{id:\d+}', item)
    app.router.add_post(r'/api/items/{id:\d+}', item)
    app.router.add_get('/api/taxonomy', taxonomy)
    app.router.add_get('/api/genres', genres)
    app.router.add_get('/api/tags', tag_suggestions)
    app.router.add_get('/api/covers', covers)
    app.router.add_post('/api/covers', covers)
    app.router.add_post('/api/taxonomy', taxonomy)
    app.router.add_post('/api/import/preview', import_preview)
    app.router.add_post('/api/import/commit', import_commit)
    app.router.add_post('/api/import/source', source_preview)
    app.router.add_get('/api/sources',monitored_sources)
    app.router.add_post('/api/sources',monitored_sources)
    app.router.add_get('/api/import/saved/{id}',saved_import)
    app.router.add_get('/api/export', export)
    app.router.add_get('/api/media', media)
    app.router.add_post('/api/media', media)
    app.router.add_post('/api/media/url',media_url)
    app.router.add_get(r'/api/media/{id:\d+}', media_file)
    app.router.add_post('/api/ai', ai)
    app.router.add_post('/api/ai/rewrite', ai_rewrite)
    app.router.add_post('/api/enrich', enrich)
    app.router.add_post('/api/enrich-draft', enrich_draft)
    app.router.add_post('/api/metadata', metadata)
    app.router.add_get('/api/posts', posts)
    app.router.add_post('/api/posts', posts)
    app.router.add_post(r'/api/posts/{id:\d+}', post_action)
    app.router.add_get('/api/integrations', integrations)
    app.router.add_post('/api/users', users)
    from azella.studio.workspace_api import install as install_workspace
    install_workspace(app,repo,response)
    from azella.studio.universal_api import install as install_universal
    install_universal(app,repo,response)
    from azella.studio.admin_api import install as install_admin
    install_admin(app,repo,response)
    from azella.studio.platform_api import install as install_platform
    install_platform(app,repo,response)
    from azella.studio.finance_api import install as install_finance
    install_finance(app,repo,response)
    from azella.studio.personal_library_api import install as install_personal_library
    install_personal_library(app,repo,response)
    from azella.studio.jobs_api import install as install_jobs
    install_jobs(app,repo,response)
    from azella.studio.privacy_api import install as install_privacy
    install_privacy(app,repo,response)
    from azella.studio.recycle_api import install as install_recycle
    install_recycle(app,repo,response)
    from azella.studio.transfer_api import install as install_transfers
    install_transfers(app,repo,response)
    from azella.studio.library2_api import install as install_library2
    install_library2(app,repo,response)
    from azella.studio.automation_api import install as install_automation
    install_automation(app,repo,response,quota_media_store)
    from azella.studio.review_api import install as install_review
    install_review(app,repo,response)
    from azella.studio.storage_api import install as install_storage
    install_storage(app,repo,response)
    from azella.studio.group_recycle_api import install as install_group_recycle
    install_group_recycle(app,repo,response)
    from azella.studio.library_quality_api import install as install_library_quality
    install_library_quality(app,repo,response)
    from azella.studio.catalog_publishing_api import install as install_catalog_publishing
    install_catalog_publishing(app,repo,response)
    from azella.studio.release_center_api import install as install_release_center
    install_release_center(app,repo,response)
    from azella.studio.avatar_api import install as install_group_avatar
    install_group_avatar(app,response)
    from azella_core.api.routes import install as install_core
    from azella_core.api.studio import install as install_core_studio
    install_core(app,repo,response)
    install_core_studio(app,repo,response)
    # Additional scoped handlers are installed with their own authorization.
    app.router.add_get('/', static)
    app.router.add_get('/{name}', static)

    async def startup(app):
        await dbcall(repo.migrate)
        app['background']=[]
        from azella.studio.covers import worker as cover_worker
        if os.getenv('STUDIO_COVERS_ENABLED','true').lower()=='true':
            app['background'].append(asyncio.create_task(cover_worker(repo),name="covers"))
        database=os.getenv('DATABASE_PATH','data/azella.sqlite3')
        if os.getenv('STUDIO_SYNC_ENABLED','true')=='true':
            from azella.studio.sync import sync_worker
            app['background'].append(asyncio.create_task(sync_worker(repo,database,ensure_schema=False),name="sync"))
        from azella.studio.enrichment_queue import worker as enrichment_worker
        if os.getenv('STUDIO_ENRICHMENT_ENABLED','true').lower()=='true':
            app['background'].append(asyncio.create_task(enrichment_worker(repo),name="enrichment"))
        if os.getenv('STUDIO_SOURCES_ENABLED','true').lower()=='true':
            from azella.studio.source_monitor import worker as source_worker
            app['background'].append(asyncio.create_task(source_worker(repo),name='sources'))
        from azella.studio.recycle import worker as recycle_worker
        if os.getenv('STUDIO_RECYCLE_PURGE_ENABLED','false') == 'true':
            app['background'].append(asyncio.create_task(recycle_worker(repo),name='recycle'))
            from azella.group_recycle import retention_worker as group_recycle_worker
            app['background'].append(asyncio.create_task(group_recycle_worker(database,int(os.getenv('TARGET_CHAT_ID','0') or 0)),name='group-recycle'))
        if os.getenv('STUDIO_QUALITY_ENABLED','true').lower()=='true':
            from azella.studio.quality_review import worker as quality_worker
            app['background'].append(asyncio.create_task(quality_worker(repo),name='link-checks'))
            from azella.studio.library_audit import worker as library_audit_worker
            app['background'].append(asyncio.create_task(library_audit_worker(repo,database),name='library-audits'))
        from azella.studio.operations import maintenance
        app['background'].append(asyncio.create_task(maintenance(repo,database),name="maintenance"))
        if publish:
            from azella.studio.publications import worker
            app['worker'] = asyncio.create_task(worker(repo))

    async def cleanup(app):
        for task in app.get('background',[]):task.cancel()
        await asyncio.gather(*app.get('background',[]),return_exceptions=True)
        if 'worker' in app:
            app['worker'].cancel()
            try:
                await app['worker']
            except asyncio.CancelledError:
                pass

    app.on_startup.append(startup)
    app.on_cleanup.append(cleanup)
    return app
