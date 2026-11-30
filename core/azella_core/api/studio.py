"""Owner-controlled admission. Reuses Studio session, CSRF, audit and owner policy."""
import asyncio
import json
from psycopg import sql
from aiohttp import web
from azella_core.api.service import external_id

def owner(repo,user):
    if user.get('role')!='admin':raise PermissionError('Owner required')
    current=repo.query('SELECT id,role,telegram_id FROM studio_users WHERE id=%s AND enabled',(user.get('id'),))
    if not current or current[0]['role']!='admin' or current[0]['telegram_id']!=user.get('telegram_id'):raise PermissionError('Current owner session required')
    from azella.studio.release_center import require_owner
    require_owner(user)

def overview(repo,user):
    owner(repo,user)
    extra=administrative_state(repo)
    return dict(**extra,runtimes=repo.query("SELECT platform,connected,updated_at,updated_at>now()-interval '90 seconds' AS fresh FROM azella_runtime_health"),guilds=repo.query('SELECT * FROM azella_guilds ORDER BY discovered_at DESC LIMIT 100'),library=repo.query("SELECT kind,count(*) AS count FROM studio_items WHERE trashed_at IS NULL AND NOT archived GROUP BY kind"),ai_policy=repo.query('SELECT * FROM azella_ai_policy')[0],ai_grants=repo.query('SELECT * FROM azella_ai_grants ORDER BY platform,user_id LIMIT 100'),ai_usage=repo.query("SELECT platform,status,count(*) AS count,sum(actual_tokens) AS tokens FROM azella_ai_requests WHERE day=(now() AT TIME ZONE 'UTC')::date GROUP BY platform,status"),delivery_policy=repo.query('SELECT * FROM azella_discord_delivery_policy')[0],deliveries=repo.query('SELECT id,item_id,revision,guild_id,channel_id,state,receipt,error FROM azella_platform_deliveries ORDER BY id DESC LIMIT 100'),audit=repo.query("SELECT action,created_at,details FROM studio_audit WHERE action LIKE 'core.%%' ORDER BY id DESC LIMIT 30"))

def configure(repo,user,data):
    owner(repo,user);op=data.get('operation')
    if op in ('multi-preview','multi-queue'):
        from . import orchestration
        return (orchestration.preview if op=='multi-preview' else orchestration.enqueue)(repo,user,data)
    if op=='preview':
        from .delivery import preview
        return preview(repo,user,data)
    if op in ('retry','reconcile'):
        from .delivery import control
        return control(repo,user,data)
    if op in ('plan','subscription','subscription-action'):
        from .policies import engine
        e=engine();actor=user['telegram_id']
        if op=='plan':return {'id':e.create_plan(actor,data['name'],data['terms'])}
        if op=='subscription':return {'id':e.grant(actor,data['kind'],external_id(data['subject']),plan_id=data.get('plan_id'),amount=data.get('amount',30),unit=data.get('unit','days'),renew_free=data.get('renew_free',False))}
        e.subscription_action(actor,int(data['id']),data['action'],amount=data.get('amount'),unit=data.get('unit','days'))
        return {'ok':True}
    if op=='queue':
        from .delivery import enqueue
        return enqueue(repo,user,data)
    with repo.connection() as db:
        if op=='guild':
            ident=external_id(data.get('guild_id'));state=data.get('state')
            if state not in ('approved','rejected','suspended','removed'):raise ValueError('Invalid state')
            channels=data.get('channels',{});commands=data.get('commands',[])
            if not isinstance(channels,dict) or len(channels)>30 or any(not isinstance(k,str) or len(k)>50 for k in channels):raise ValueError('Invalid mappings')
            for channel in channels.values():external_id(channel)
            if not isinstance(commands,list) or set(commands)-{'help','menu','search','random','library','ask','settings'}:raise ValueError('Invalid commands')
            if type(data.get('library_enabled')) is not bool:raise ValueError('Explicit library flag required')
            row=db.execute('UPDATE azella_guilds SET state=%s,library_enabled=%s,channels=%s::jsonb,commands=%s::jsonb,revision=revision+1,updated_at=now() WHERE id=%s AND revision=%s RETURNING id',(state,data['library_enabled'] if state=='approved' else False,json.dumps(channels),json.dumps(commands),ident,data.get('revision'))).fetchone()
            if not row:raise ValueError('Guild changed; refresh before saving')
            old=db.execute('SELECT * FROM azella_guilds WHERE id=%s',(ident,)).fetchone()
            mapping=data.get('role_mappings',old['role_mappings']);ai_channels=data.get('ai_channels',old['ai_channels'])
            if not isinstance(mapping,dict) or len(mapping)>100 or any(r not in ('user','moderator','guild_admin') for r in mapping.values()):raise ValueError('Only scoped Discord roles are allowed')
            for rid in mapping:external_id(rid)
            if not isinstance(ai_channels,list) or len(ai_channels)>30:raise ValueError('At most 30 conversational channels')
            for cid in ai_channels:external_id(cid)
            flags={k:data.get(k,old[k]) for k in ('subscription_required','ai_mentions','ai_library_tools')}
            if any(type(v) is not bool for v in flags.values()):raise ValueError('Boolean configuration required')
            db.execute('UPDATE azella_guilds SET subscription_required=%s,ai_mentions=%s,ai_library_tools=%s,ai_channels=%s::jsonb,role_mappings=%s::jsonb WHERE id=%s',(flags['subscription_required'],flags['ai_mentions'],flags['ai_library_tools'],json.dumps(ai_channels),json.dumps(mapping),ident))
            if state!='approved':
                db.execute("UPDATE azella_platform_deliveries SET state='cancelled',updated_at=now() WHERE guild_id=%s AND state='queued'",(ident,))
            if state=='removed':
                db.execute("UPDATE azella_guilds SET channels='{}',commands='[]' WHERE id=%s",(ident,))
                db.execute("UPDATE azella_ai_grants SET enabled=false WHERE platform='discord' AND scope=%s",(ident,))
        elif op=='delivery-policy':
            if type(data.get('enabled')) is not bool or type(data.get('paused')) is not bool:raise ValueError('Explicit enabled/paused flags required')
            if data.get('confirmation')!='DISCORD_DELIVERY':raise ValueError('Explicit delivery confirmation required')
            db.execute('UPDATE azella_discord_delivery_policy SET enabled=%s,paused=%s',(data['enabled'],data['paused']))
        elif op=='role':
            from .policies import scope
            if data.get('platform') not in ('telegram','discord') or data.get('role') not in ('user','moderator','guild_admin') or type(data.get('enabled')) is not bool:raise ValueError('Invalid scoped role')
            external_id(data.get('user_id'));selected='*' if data.get('scope')=='*' else scope(data['platform'],data.get('scope'))
            db.execute('INSERT INTO azella_core_members(platform,user_id,scope,role,enabled,expires_at) VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(platform,user_id,scope) DO UPDATE SET role=excluded.role,enabled=excluded.enabled,expires_at=excluded.expires_at',(data['platform'],data['user_id'],selected,data['role'],data['enabled'],data.get('expires_at')))
        elif op=='capability':
            if data.get('platform') not in ('telegram','discord') or data.get('capability') not in ('library_write','shared_library','ai_dm') or type(data.get('enabled')) is not bool:raise ValueError('Invalid explicit capability')
            external_id(data.get('user_id'))
            if data['capability']=='library_write' and data['enabled']:
                from azella.studio.accounts import allows
                actors=repo.query('SELECT * FROM studio_users WHERE id=%s AND enabled',(data.get('studio_user_id'),))
                if not actors or not allows(actors[0],'library'):raise ValueError('Enabled editorial Studio actor required')
            db.execute('INSERT INTO azella_core_capabilities(platform,user_id,capability,studio_user_id,enabled) VALUES(%s,%s,%s,%s,%s) ON CONFLICT(platform,user_id,capability) DO UPDATE SET studio_user_id=excluded.studio_user_id,enabled=excluded.enabled',(data['platform'],data['user_id'],data['capability'],data.get('studio_user_id'),data['enabled']))
        elif op=='ai-budget':
            from .policies import scope
            if data.get('platform') not in ('telegram','discord') or type(data.get('enabled')) is not bool:raise ValueError('Invalid AI budget')
            selected='*' if data.get('scope')=='*' else scope(data['platform'],data.get('scope'))
            db.execute('INSERT INTO azella_ai_budgets(platform,scope,enabled,daily_requests,daily_tokens,expires_at) VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(platform,scope) DO UPDATE SET enabled=excluded.enabled,daily_requests=excluded.daily_requests,daily_tokens=excluded.daily_tokens,expires_at=excluded.expires_at',(data['platform'],selected,data['enabled'],data['daily_requests'],data['daily_tokens'],data.get('expires_at')))
        elif op=='ai-policy':
            if type(data.get('enabled')) is not bool:raise ValueError('Explicit enabled flag required')
            db.execute('UPDATE azella_ai_policy SET enabled=%s,daily_requests=%s,daily_tokens=%s',(data['enabled'],data['daily_requests'],data['daily_tokens']))
            if 'model' in data:
                import re
                if not isinstance(data['model'],str) or data['model'] and not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}',data['model']):raise ValueError('Invalid Gemini model identifier')
                db.execute('UPDATE azella_ai_policy SET model=%s',(data['model'],))
            current=db.execute('SELECT * FROM azella_ai_policy').fetchone()
            fields=('rpm','tpm','concurrency','input_price','output_price','daily_cost','default_requests','provider_rpd')
            values=[data.get(k,current[k]) for k in fields]
            if any(type(v) is not int or v<0 for v in values):raise ValueError('Nonnegative integer provider budgets required')
            db.execute(sql.SQL('UPDATE azella_ai_policy SET {}').format(sql.SQL(',').join(sql.SQL('{}=%s').format(sql.Identifier(k)) for k in fields)),values)
        elif op=='ai-grant':
            if data.get('platform') not in ('telegram','discord') or type(data.get('enabled')) is not bool:raise ValueError('Invalid AI grant')
            external_id(data.get('user_id'));scope=data.get('scope','dm')
            from .policies import scope as checked_scope
            scope=checked_scope(data['platform'],scope)
            db.execute('INSERT INTO azella_ai_grants(platform,user_id,scope,enabled,daily_requests,daily_tokens,expires_at) VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(platform,user_id,scope) DO UPDATE SET enabled=excluded.enabled,daily_requests=excluded.daily_requests,daily_tokens=excluded.daily_tokens,expires_at=excluded.expires_at',(data['platform'],data['user_id'],scope,data['enabled'],data.get('daily_requests',db.execute('SELECT default_requests FROM azella_ai_policy').fetchone()['default_requests']),data.get('daily_tokens',12000),data.get('expires_at')))
            if data.get('apply_linked') is True:
                if scope!='dm':raise ValueError('Linked assignment is DM-only; group/guild grants remain independent')
                column='telegram_id' if data['platform']=='telegram' else 'discord_id'
                linked=db.execute(sql.SQL('SELECT telegram_id,discord_id FROM azella_account_links WHERE {}=%s').format(sql.Identifier(column)),(data['user_id'],)).fetchone()
                if not linked:raise ValueError('Verified account link required')
                other='discord' if data['platform']=='telegram' else 'telegram';other_user=linked['discord_id'] if other=='discord' else linked['telegram_id']
                db.execute("INSERT INTO azella_ai_grants(platform,user_id,scope,enabled,daily_requests,daily_tokens,expires_at) VALUES(%s,%s,'dm',%s,%s,%s,%s) ON CONFLICT(platform,user_id,scope) DO UPDATE SET enabled=excluded.enabled,daily_requests=excluded.daily_requests,daily_tokens=excluded.daily_tokens,expires_at=excluded.expires_at",(other,other_user,data['enabled'],data.get('daily_requests',3),data.get('daily_tokens',12000),data.get('expires_at')))
                if other=='discord':db.execute("INSERT INTO azella_core_capabilities(platform,user_id,capability,enabled) VALUES('discord',%s,'ai_dm',%s) ON CONFLICT(platform,user_id,capability) DO UPDATE SET enabled=excluded.enabled",(other_user,data['enabled']))
            if data['platform']=='discord' and scope=='dm':
                db.execute("INSERT INTO azella_core_capabilities(platform,user_id,capability,enabled) VALUES('discord',%s,'ai_dm',%s) ON CONFLICT(platform,user_id,capability) DO UPDATE SET enabled=excluded.enabled",(data['user_id'],data['enabled']))
        else:raise ValueError('Invalid operation')
        repo.audit(db,user['id'],'core.'+op,{k:v for k,v in data.items() if k in ('guild_id','state','platform','scope','enabled','daily_requests')})
    return {'ok':True}

def install(app,repo,response):
    async def manage(request):
        try:
            value=await asyncio.to_thread(overview,repo,request['user']) if request.method=='GET' else await asyncio.to_thread(configure,repo,request['user'],await request.json())
            return response(value)
        except PermissionError:raise web.HTTPForbidden() from None
    async def link_account(request):
        from .service import link_complete,unlink
        from .auth import Principal
        user=request['user'];telegram=user.get('telegram_id')
        if not telegram:raise web.HTTPForbidden(reason='Verified Telegram account required')
        data=await request.json();data['user_id']=str(telegram)
        try:
            from . import identity
            if data.get('operation')=='status':
                return response({'links':await asyncio.to_thread(repo.query,'SELECT share_personal,share_favorites,share_preferences FROM azella_account_links WHERE telegram_id=%s',(str(telegram),))})
            if data.get('operation')=='consent':fn=identity.consent
            elif data.get('operation')=='export':fn=identity.export
            elif data.get('operation')=='delete':fn=identity.erase
            else:fn=unlink if data.get('unlink') is True else link_complete
            return response(await asyncio.to_thread(fn,repo,Principal('studio','telegram',frozenset()),data))
        except PermissionError:raise web.HTTPForbidden() from None
    async def preview_image(request):
        from .service import media
        try:
            await asyncio.to_thread(owner,repo,request['user'])
            body,mime=await asyncio.to_thread(media,repo,int(request.query['id']))
            return web.Response(body=body,content_type=mime,headers={'Cache-Control':'private, no-store'})
        except PermissionError:raise web.HTTPForbidden() from None
    app.router.add_get('/api/operations/platform-preview/image',preview_image)
    app.router.add_post('/api/account/discord-link',link_account)
    app.router.add_get('/api/operations/platforms',manage)
    app.router.add_post('/api/operations/platforms',manage)


def administrative_state(repo):
    from pathlib import Path
    from .policies import engine
    from azella import modules
    billing={'plans':[],'subscriptions':[]}
    if Path(modules.database()).is_file():
        e=engine();view=e.overview();billing={'plans':view['plans'],'subscriptions':[s for s in view['subscriptions'] if s['kind'] in ('discord_user','discord_guild')]}
    return dict(ai_budgets=repo.query('SELECT * FROM azella_ai_budgets ORDER BY platform,scope'),members=repo.query('SELECT * FROM azella_core_members ORDER BY platform,user_id LIMIT 200'),capabilities=repo.query('SELECT * FROM azella_core_capabilities ORDER BY platform,user_id LIMIT 200'),billing=billing,provider=repo.query('SELECT * FROM azella_ai_provider_state')[0])
