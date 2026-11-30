"""Owner-only ledger API. No checkout or public payment webhook is enabled."""
import asyncio
import os
from pathlib import Path

from aiohttp import web
from azella import modules, payments
from azella.studio.auth import verify


def install(app, repo, response):
    async def call(fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    def owner(request):
        user = request['user']
        owner_id = os.getenv('OWNER_ID', '')
        linked = user.get('telegram_id')
        if not owner_id.isdigit() or not int(owner_id) or not linked or int(linked) != int(owner_id) or user.get('role') != 'admin':
            raise web.HTTPForbidden(reason='Только владелец со связанным Telegram может просматривать финансы')
        return int(owner_id)

    def database():
        path = modules.database()
        if not Path(path).is_file():
            raise ValueError('Подключи существующую базу Telegram через DATABASE_PATH')
        return path

    async def reauthenticate(request, data):
        ident = owner(request)
        path = database()
        if not await call(payments.reserve_reauthentication, path, ident):
            raise web.HTTPTooManyRequests(reason='Подожди 15 минут перед повторной проверкой пароля')
        current = await call(repo.user, request['user']['username'])
        valid = bool(current and current.get('role') == 'admin' and current.get('telegram_id') == ident and current.get('id') == request['user']['id'])
        valid = valid and await call(verify, data.get('password', ''), current['password'])
        if valid:
            # Roles/linkage can be revoked while Argon2 runs; check them again.
            latest = await call(repo.user, request['user']['username'])
            valid = bool(latest and latest.get('role') == 'admin' and latest.get('telegram_id') == ident and latest.get('password') == current['password'])
        await call(payments.finish_reauthentication, path, ident, valid)
        if not valid:
            raise web.HTTPForbidden(reason='Подтверди действие действующим паролем Studio')
        return ident

    def filters(request):
        return dict(start=request.query.get('start'), end=request.query.get('end'))

    async def ledger(request):
        owner(request)
        return response(await call(payments.report, database(), **filters(request), offset=int(request.query.get('offset', '0'))))

    async def export(request):
        owner(request)
        body = await call(payments.export_csv, database(), **filters(request))
        return web.Response(text=body, content_type='text/csv', charset='utf-8', headers={'Content-Disposition': 'attachment; filename="azella-finance.csv"'})

    async def change(request):
        data = await request.json()
        actor = await reauthenticate(request, data)
        path = database()
        operation = data.get('operation')
        if operation == 'subscription_intent':
            result = await call(payments.subscription_intent, path, key=data.get('key'), subject_type=data.get('subject_type'),
                                subject_id=data.get('subject_id'), plan_id=data.get('plan_id'), actor=actor)
        elif operation == 'donation_intent':
            result = await call(payments.create_intent, path, key=data.get('key'), purpose='donation',
                                subject_type=data.get('subject_type'), subject_id=data.get('subject_id'), amount=data.get('amount'), currency=data.get('currency'), actor=actor)
        elif operation == 'confirm':
            if data.get('confirmation') != 'CONFIRM':
                raise ValueError('Для записи полученной оплаты введи CONFIRM')
            # Owner confirms a real independently verified receipt. This is an
            # accounting entry, not a simulated provider response or actual charge.
            result = await call(payments.confirm, path, data.get('id'), actor=actor, provider='manual', reference=data.get('reference'),
                                apply_subscription=payments.apply_paid_subscription)
        elif operation == 'cancel':
            result = dict(cancelled=await call(payments.cancel, path, data.get('id'), actor))
        elif operation == 'estimate':
            result = dict(id=await call(payments.record_estimate, path, category=data.get('category'), amount=data.get('amount'), currency=data.get('currency'),
                                       period_start=data.get('period_start'), period_end=data.get('period_end'), note=data.get('note'), actor=actor))
        else:
            raise ValueError('Неверное действие')
        return response(result)

    app.router.add_get('/api/finance', ledger)
    app.router.add_post('/api/finance', change)
    app.router.add_get('/api/finance/export', export)
