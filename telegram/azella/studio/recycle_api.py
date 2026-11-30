"""Recycle actions use current server-side library grants and the shared CSRF gate."""
import asyncio
from aiohttp import web
from azella.studio.accounts import allows
from azella.studio import recycle


def install(app, repo, response):
    def check(request):
        if not allows(request['user'], 'library'):
            raise web.HTTPForbidden()

    async def state(request):
        check(request)
        return response(await asyncio.to_thread(recycle.listing, repo, offset=request.query.get('offset', 0)))

    async def action(request):
        check(request)
        data = await request.json()
        return response(await asyncio.to_thread(recycle.change, repo, request['user']['id'],
            data.get('kind'), data.get('id'), data.get('operation'),
            revision=data.get('revision'), confirmed=data.get('confirm')))

    async def history(request):
        check(request)
        return response(await asyncio.to_thread(recycle.versions, repo, int(request.match_info['id'])))

    async def compare(request):
        check(request)
        return response(await asyncio.to_thread(recycle.compare, repo, int(request.match_info['id']), request.query['version']))

    app.router.add_get('/api/recycle', state)
    app.router.add_post('/api/recycle', action)
    app.router.add_get(r'/api/recycle/history/{id:\d+}', history)
    app.router.add_get(r'/api/recycle/compare/{id:\d+}', compare)
