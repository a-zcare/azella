"""Owner-only local management views; no production probes or side effects."""
import asyncio
import time
from aiohttp import web
from azella.studio import release_center


def install(app,repo,response):
    summaries={}
    summary_lock=asyncio.Lock()
    async def endpoint(request):
        try:await asyncio.to_thread(release_center.require_owner,request['user'])
        except PermissionError:raise web.HTTPForbidden(reason='Linked owner account required') from None
        # Authorization precedes the per-app, 3-entry, 30-second aggregate cache.
        if request.match_info.get('view','alerts')=='alerts':
            from azella.studio import owner_alerts
            data=await asyncio.to_thread(owner_alerts.read,repo) if request.method=='GET' else await asyncio.to_thread(owner_alerts.update,repo,request['user']['id'],await request.json())
        elif request.match_info.get('view','alerts')=='readiness':
            data=await asyncio.to_thread(release_center.readiness,repo)
        elif request.match_info.get('view','alerts')=='analytics':
            days=request.query.get('days','30')
            if days not in ('7','30','90'):raise ValueError('Range must be 7, 30 or 90 days')
            async with summary_lock:
                entry=summaries.get(days)
                if not entry or time.monotonic()-entry[0]>=30:
                    entry=(time.monotonic(),await asyncio.to_thread(release_center.analytics,repo,days))
                    summaries[days]=entry
                data=entry[1]
        elif request.match_info.get('view','alerts')=='quality':
            data=await asyncio.to_thread(release_center.quality_page,repo,request['user']['id'],after=request.query.get('after','0'),category=request.query.get('category',''))
        elif request.match_info.get('view','alerts')=='versions':
            from azella.studio.publication_versions import page
            data=await asyncio.to_thread(page,repo,request.query.get('item_id','0'),request.query.get('before','0'))
        elif request.match_info.get('view','alerts')=='history':
            data=await asyncio.to_thread(release_center.publication_history,repo,before=request.query.get('before','0'),status=request.query.get('status',''),category=request.query.get('category',''))
        else:raise web.HTTPNotFound()
        result=response(data);result.headers['Cache-Control']='no-store';return result
    app.router.add_get('/api/operations/release/{view}',endpoint)
    app.router.add_post('/api/operations/release/alerts',endpoint, name='release-alert-actions')
