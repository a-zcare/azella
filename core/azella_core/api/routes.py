"""Install the private Core v1 surface in the existing Studio process."""
import asyncio
import json
from psycopg import sql
from aiohttp import web
from . import auth,service
from .ai import AIService

def install(app,repo,response):
    ai=AIService(repo)
    active=0
    def route(scope,fn):
        async def handle(request):
            nonlocal active
            if active>=4:return response({'error':'Core busy','code':'busy'},429)
            active+=1
            try:
                if request.remote not in ('127.0.0.1','::1') and not request.secure:raise PermissionError('Private transport required')
                if request.headers.get('X-Azella-Key','') not in auth.credentials():raise PermissionError()
                chunks=bytearray()
                async with asyncio.timeout(10):
                    async for chunk in request.content.iter_chunked(8192):
                        chunks.extend(chunk)
                        maximum=7*1024*1024 if request.path=='/core/v1/ai/ask' else 32768
                        if len(chunks)>maximum:raise web.HTTPRequestEntityTooLarge(max_size=maximum,actual_size=len(chunks))
                raw=bytes(chunks)
                p=await asyncio.to_thread(auth.verify,repo,request.headers,request.method,request.raw_path,raw)
                if scope not in p.scopes:raise PermissionError('Service scope denied')
                data=json.loads(raw) if raw else dict(request.query)
                if not isinstance(data,dict):raise ValueError('JSON object required')
                if data.get('user_id'):await asyncio.to_thread(auth.user_rate,repo,p,data['user_id'])
                return await fn(request,p,data)
            except PermissionError:return response({'error':'Access denied'},403)
            except BlockingIOError:return response({'error':'Rate or quota limit reached'},429)
            except LookupError:return response({'error':'Resource unavailable'},404)
            except (ValueError,TypeError):return response({'error':'Invalid request'},400)
            except asyncio.TimeoutError:return response({'error':'Core request timed out','code':'timeout'},504)
            finally:active-=1
        return handle
    async def discover(r,p,d):
        if p.platform!='discord':raise PermissionError()
        return response(await asyncio.to_thread(service.discover,repo,d))
    async def counts(r,p,d):
        if p.platform!='discord':raise PermissionError()
        values=d.get('guilds')
        if not isinstance(values,list) or len(values)>100:raise ValueError('At most 100 observed guild counts')
        def save():
            with repo.connection() as db:
                for value in values:
                    guild=service.external_id(value.get('id'));count=value.get('members')
                    if type(count) is not int or not 0<=count<=1000000:raise ValueError('Invalid member count')
                    db.execute('UPDATE azella_guilds SET member_count=%s,members_observed_at=now() WHERE id=%s',(count,guild))
        await asyncio.to_thread(save);return response({'ok':True})
    async def observe(r,p,d):
        if p.platform!='discord':raise PermissionError()
        guild=service.external_id(d.get('guild_id'));channels=d.get('channels')
        if not isinstance(channels,list) or len(channels)>25:raise ValueError('Observe up to 25 channels per request')
        clean=[]
        for c in channels:
            if not isinstance(c,dict) or set(c)!={'id','name'} or not isinstance(c['name'],str) or len(c['name'])>100:raise ValueError('Invalid observed channel')
            clean.append({'id':service.external_id(c['id']),'name':c['name']})
        def save():
            with repo.connection() as db:
                row=db.execute('SELECT known_channels FROM azella_guilds WHERE id=%s FOR UPDATE',(guild,)).fetchone()
                if not row:raise LookupError()
                existing={c['id']:c for c in row['known_channels']}
                existing.update({c['id']:c for c in clean})
                if len(existing)>500:raise ValueError('Channel inventory limit reached')
                db.execute('UPDATE azella_guilds SET known_channels=%s::jsonb WHERE id=%s',(json.dumps(list(existing.values())),guild))
        await asyncio.to_thread(save);return response({'ok':True})
    async def config(r,p,d):
        if p.platform!='discord':raise PermissionError()
        g=await asyncio.to_thread(service.guild_access,repo,d.get('guild_id'))
        if d.get('for_settings'):
            if 'settings' not in g['commands']:raise PermissionError('Settings command disabled')
            from .policies import require_role
            await asyncio.to_thread(require_role,repo,p,d,'guild_admin',g)
        return response({k:g[k] for k in ('id','state','commands','channels','library_enabled','revision','ai_mentions','ai_channels','role_mappings')})
    async def heartbeat(r,p,d):
        if type(d.get('connected')) is not bool:raise ValueError()
        await asyncio.to_thread(repo.query,'INSERT INTO azella_runtime_health(platform,connected) VALUES(%s,%s) ON CONFLICT(platform) DO UPDATE SET connected=excluded.connected,updated_at=now()',(p.platform,d['connected']))
        return response({'ok':True})
    async def find(r,p,d):
        mode=r.match_info['mode']
        await asyncio.to_thread(service.scope_access,repo,p,d,'random' if mode=='random' else 'search',library=True)
        return response(await asyncio.to_thread(service.library,repo,d,mode))
    async def image(r,p,d):
        await asyncio.to_thread(service.scope_access,repo,p,d,library=True)
        body,mime=await asyncio.to_thread(service.media,repo,d.get('id'))
        return web.Response(body=body,content_type=mime,headers={'Cache-Control':'private, no-store'})
    async def taxonomy(r,p,d):
        await asyncio.to_thread(service.scope_access,repo,p,d,'library',library=True)
        return response({'categories':await asyncio.to_thread(repo.query,sql.SQL('SELECT DISTINCT kind FROM studio_items WHERE {} ORDER BY kind').format(sql.SQL(service.VISIBLE))),'tags':await asyncio.to_thread(repo.query,sql.SQL('SELECT DISTINCT t.name FROM studio_tags t JOIN studio_item_tags it ON it.tag_id=t.id JOIN studio_items i ON i.id=it.item_id WHERE {} ORDER BY t.name LIMIT 200').format(sql.SQL(service.VISIBLE)))})
    async def ask(r,p,d):return response(await ai.ask(p,d))
    async def cancel_ai(r,p,d):
        from .ai import cancel
        return response(await asyncio.to_thread(cancel,repo,p,d))
    async def prepare_ai(r,p,d):
        from .ai import prepare
        if not isinstance(d.get('question'),str) or not 1<=len(d['question'])<=3000:raise ValueError('Bounded question required')
        return response(await asyncio.to_thread(prepare,repo,p,d))
    async def memory(r,p,d):
        from . import conversations
        from .ai import authorize
        service.external_id(d.get('user_id'))
        clearing=d.get('operation')=='clear' or d.get('enabled') is False
        if not clearing:
            await asyncio.to_thread(authorize,repo,p,d)
            grants=await asyncio.to_thread(repo.query,'SELECT 1 FROM azella_ai_grants WHERE platform=%s AND user_id=%s AND scope=%s AND enabled AND (expires_at IS NULL OR expires_at>now())',(p.platform,d['user_id'],d.get('guild_id') or 'dm'))
            if not grants:raise PermissionError()
        fn=conversations.clear if d.get('operation')=='clear' else conversations.configure
        return response(await asyncio.to_thread(fn,repo,p,d))
    async def private_records(r,p,d):
        mode=r.match_info['mode']
        result=await asyncio.to_thread(service.private_library,repo,p,d,mode)
        if mode=='image':return web.Response(body=result[0],content_type=result[1],headers={'Cache-Control':'private, no-store'})
        return response(result)
    async def profile(r,p,d):return response(await asyncio.to_thread(service.preferences,repo,p,d))
    async def favorite(r,p,d):return response(await asyncio.to_thread(service.favorites,repo,p,d))
    async def write(r,p,d):return response(await asyncio.to_thread(service.write_record,repo,p,d))
    async def privacy(r,p,d):
        from . import identity
        if d.get('guild_id') or d.get('private') is not True:raise PermissionError()
        fn=identity.erase if d.get('operation')=='delete' else identity.export
        return response(await asyncio.to_thread(fn,repo,p,d))
    async def guild_update(r,p,d):
        from . import policies
        g=await asyncio.to_thread(service.guild_access,repo,d.get('guild_id'))
        if 'settings' not in g['commands']:raise PermissionError('Settings command disabled')
        await asyncio.to_thread(policies.require_role,repo,p,d,'guild_admin',g)
        channels=d.get('channels')
        if not isinstance(channels,dict) or len(channels)>30:raise ValueError('Invalid channels')
        for k,v in channels.items():
            if not isinstance(k,str) or len(k)>64:raise ValueError()
            service.external_id(v)
        rows=await asyncio.to_thread(repo.query,'UPDATE azella_guilds SET channels=%s::jsonb,revision=revision+1 WHERE id=%s AND revision=%s RETURNING revision',(json.dumps(channels),g['id'],d.get('revision')))
        if not rows:raise ValueError('Refresh configuration')
        return response(rows[0])
    async def link(r,p,d):
        if d.get('guild_id') or d.get('private') is not True:raise PermissionError()
        fn={'start':service.link_start,'complete':service.link_complete,'unlink':service.unlink}[r.match_info['operation']]
        return response(await asyncio.to_thread(fn,repo,p,d))
    async def work(r,p,d):
        if p.platform!='discord':raise PermissionError()
        from . import delivery
        operation=r.match_info['operation']
        fn={'claim':delivery.claim,'receipt':delivery.receipt,'authorize':delivery.authorize}[operation]
        result=await asyncio.to_thread(fn,repo) if operation=='claim' else await asyncio.to_thread(fn,repo,d)
        return response({'job':result} if r.match_info['operation']=='claim' else result)
    async def delivery_image(r,p,d):
        if p.platform!='discord':raise PermissionError()
        import secrets
        rows=await asyncio.to_thread(repo.query,"SELECT * FROM azella_platform_deliveries WHERE id=%s AND state='sending'",(d.get('id'),))
        if not rows or not secrets.compare_digest(rows[0]['claim_token'] or '',str(d.get('claim_token',''))):raise PermissionError()
        await asyncio.to_thread(service.guild_access,repo,rows[0]['guild_id'],library=True)
        item=await asyncio.to_thread(service.record,repo,rows[0]['item_id'])
        if item['revision']!=rows[0]['revision']:raise PermissionError()
        body,mime=await asyncio.to_thread(service.media,repo,rows[0]['item_id'])
        return web.Response(body=body,content_type=mime,headers={'Cache-Control':'private, no-store'})
    app.router.add_post('/core/v1/delivery/image',route('delivery:work',delivery_image))
    app.router.add_post('/core/v1/delivery/{operation:claim|receipt|authorize}',route('delivery:work',work))
    app.router.add_post('/core/v1/guilds/counts',route('guild:register',counts))
    app.router.add_post('/core/v1/guilds/observe',route('guild:register',observe))
    app.router.add_post('/core/v1/guilds/discover',route('guild:register',discover))
    app.router.add_post('/core/v1/guilds/config',route('guild:register',config))
    app.router.add_post('/core/v1/runtime/heartbeat',route('runtime:write',heartbeat))
    app.router.add_post('/core/v1/library/{mode:search|random|record}',route('library:read',find))
    app.router.add_post('/core/v1/library/image',route('library:read',image))
    app.router.add_post('/core/v1/library/taxonomy',route('library:read',taxonomy))
    app.router.add_post('/core/v1/guilds/update',route('guild:register',guild_update))
    app.router.add_post('/core/v1/library/write',route('library:write',write))
    app.router.add_post('/core/v1/personal/{mode:search|record|image}',route('library:read',private_records))
    app.router.add_post('/core/v1/profile/preferences',route('library:read',profile))
    app.router.add_post('/core/v1/favorites',route('library:read',favorite))
    app.router.add_post('/core/v1/privacy',route('identity:link',privacy))
    app.router.add_post('/core/v1/ai/cancel',route('ai:ask',cancel_ai))
    app.router.add_post('/core/v1/ai/prepare',route('ai:ask',prepare_ai))
    app.router.add_post('/core/v1/ai/memory',route('ai:ask',memory))
    app.router.add_post('/core/v1/ai/ask',route('ai:ask',ask))
    app.router.add_post('/core/v1/identity/{operation:start|complete|unlink}',route('identity:link',link))
