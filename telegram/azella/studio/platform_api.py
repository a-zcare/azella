"""Owner administration of private access; CSRF handled by server middleware."""
import asyncio
from aiohttp import web
from azella.platform_access import AccessEngine, enabled
from azella import modules
from azella.studio.auth import verify


def install(app,repo,response):
    def engine():return AccessEngine(modules.database())
    def owner(request):
        current=request['user'];target=engine().owner_id
        if current['role']!='admin' or not target or current.get('telegram_id')!=target:raise web.HTTPForbidden(reason='Свяжи учётную запись владельца Telegram через локальную процедуру восстановления')
        return target
    async def me(request):
        ident=request['user'].get('telegram_id')
        if not ident:return response(dict(linked=False,private_mode=enabled()))
        current=engine()
        await asyncio.to_thread(current.initialize)
        result=await asyncio.to_thread(current.authorize,int(ident),'read')
        return response(dict(linked=True,private_mode=enabled(),allowed=result.allowed,reason=result.reason,role=result.role,subscriptions=await asyncio.to_thread(current.subscriptions,'user',int(ident)),usage=await asyncio.to_thread(current.usage,int(ident)),resources=await asyncio.to_thread(current.resource_usage,int(ident))))
    async def overview(request):
        owner(request);current=engine();await asyncio.to_thread(current.initialize)
        return response(dict(await asyncio.to_thread(current.overview),private_mode=enabled(),modules=list(modules.MODULES)))
    async def usage(request):
        owner(request);current=engine();await asyncio.to_thread(current.initialize)
        kind=request.query.get('kind','user')
        try:subject=int(request.query.get('subject','0'))
        except ValueError:raise web.HTTPBadRequest(reason='Числовой Telegram ID обязателен')
        current._identity(kind,subject)
        return response(dict(kind=kind,subject=subject,
            resources=await asyncio.to_thread(current.resource_usage,subject if kind=='user' else 0,group_id=subject if kind=='group' else None),
            messages=await asyncio.to_thread(current.usage,subject) if kind=='user' else None))
    async def mutate(request):
        actor=owner(request);current=engine();await asyncio.to_thread(current.initialize)
        # Reauthentication applies to ALL critical mutations, not only passwords.
        from azella import payments
        data=await request.json()
        if not await asyncio.to_thread(payments.reserve_reauthentication,current.path,actor):
            raise web.HTTPTooManyRequests(reason='Подожди 15 минут перед повторной проверкой пароля')
        user=await asyncio.to_thread(repo.user,request['user']['username'])
        valid=bool(user and user.get('role')=='admin' and user.get('telegram_id')==actor and user.get('id')==request['user']['id'])
        valid=valid and await asyncio.to_thread(verify,data.pop('reauth',''),user['password'])
        if valid:
            latest=await asyncio.to_thread(repo.user,request['user']['username'])
            valid=bool(latest and latest.get('role')=='admin' and latest.get('telegram_id')==actor and latest.get('id')==request['user']['id'] and latest.get('password')==user['password'])
        await asyncio.to_thread(payments.finish_reauthentication,current.path,actor,valid)
        if not valid:raise web.HTTPForbidden(reason='Подтверди текущий пароль Studio')
        operation=data.pop('operation',None)
        actions={
            'flag':lambda:current.feature_flag(actor,data['scope'],data.get('subject'),data['module'],data.get('value')),
            'allow':lambda:current.allow(actor,data['kind'],data['subject'],role=data.get('role','User'),allow_until=data.get('allow_until'),require_members=data.get('require_members',True)),
            'identity':lambda:current.change_identity(actor,data['kind'],data['subject'],data['action'],data.get('until')),
            'grant':lambda:current.grant(actor,data['kind'],data['subject'],plan_id=data.get('plan_id'),amount=data.get('amount',30),unit=data.get('unit','days'),renew_free=data.get('renew_free',False)),
            'subscription':lambda:current.subscription_action(actor,data['id'],data['action'],amount=data.get('amount'),unit=data.get('unit','days')),
            'archive_plan':lambda:current.archive_plan(actor,data['id'],data.get('archived',True)),
            'plan':lambda:current.create_plan(actor,data['name'],data['terms']),
            'request':lambda:current.decide(actor,data['id'],data['approve'],plan_id=data.get('plan_id'),amount=data.get('amount',30),unit=data.get('unit','days')),
            'passwords':lambda:current.passwords(actor,data.get('user_password'),data.get('emergency_password')),
            'setting':lambda:current.configure(actor,data['key'],data['value']),
            'permissions':lambda:current.role_permissions(actor,data['role'],data['commands']),
            'recovery_codes':lambda:current.recovery_codes(actor),
        }
        if operation not in actions:raise ValueError('Неизвестная операция')
        try:result=await asyncio.to_thread(actions[operation])
        except PermissionError:raise web.HTTPForbidden()
        return response(dict(ok=True,result=result))
    app.router.add_get('/api/platform/me',me)
    app.router.add_get('/api/platform/access',overview)
    app.router.add_get('/api/platform/usage',usage)
    app.router.add_post('/api/platform/access',mutate)
