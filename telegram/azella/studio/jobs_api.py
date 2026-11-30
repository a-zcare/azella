"""Owner-only queue visibility and cooperative cancellation; no payload disclosure."""
import asyncio
from pathlib import Path
import os

from aiohttp import web
from azella import modules
from azella.jobs import JobQueue,queue_path,inspect_queue
from azella.studio.auth import verify

PUBLIC_FIELDS=('id','kind','status','attempts','max_attempts','available','created','updated','cancel_requested','error')


def install(app,repo,response):
    def owner(request):
        user=request['user'];ident=os.getenv('OWNER_ID','')
        if not ident.isdigit() or int(ident)<=0 or user.get('role')!='admin' or user.get('telegram_id')!=int(ident):
            raise web.HTTPForbidden(text='Только связанная учётная запись владельца')
        return int(ident)
    async def list_jobs(request):
        owner(request)
        path=queue_path(modules.database())
        if not path.is_file():return response({'rows':[],'counts':{},'connected':False})
        queue=await asyncio.to_thread(JobQueue,path)
        rows=await asyncio.to_thread(queue.list,limit=min(200,max(1,int(request.query.get('limit','50')))),status=request.query.get('status') or None)
        return response({'rows':[{key:r[key] for key in PUBLIC_FIELDS} for r in rows],
                         'counts':await asyncio.to_thread(inspect_queue,path),'connected':True})
    async def cancel(request):
        actor=owner(request);data=await request.json()
        if type(data.get('id'))is not int or data['id']<=0:raise ValueError('Invalid job ID')
        from azella import payments
        database=modules.database()
        if not await asyncio.to_thread(payments.reserve_reauthentication,database,actor):
            raise web.HTTPTooManyRequests(reason='Подожди 15 минут перед повторной проверкой пароля')
        current=await asyncio.to_thread(repo.user,request['user']['username'])
        valid=bool(current and current.get('role')=='admin' and current.get('telegram_id')==actor and current.get('id')==request['user']['id'])
        valid=valid and await asyncio.to_thread(verify,data.get('password',''),current['password'])
        if valid:
            latest=await asyncio.to_thread(repo.user,request['user']['username'])
            valid=bool(latest and latest.get('role')=='admin' and latest.get('telegram_id')==actor and latest.get('password')==current['password'])
        await asyncio.to_thread(payments.finish_reauthentication,database,actor,valid)
        if not valid:raise web.HTTPForbidden(reason='Подтверди текущий пароль Studio')
        path=queue_path(modules.database())
        if not path.is_file():raise ValueError('Очередь ещё не создана')
        queue=await asyncio.to_thread(JobQueue,path)
        before=await asyncio.to_thread(queue.get,data['id'])
        if not before:raise web.HTTPNotFound()
        changed=await asyncio.to_thread(queue.cancel,data['id'])
        with repo.connection() as db:
            repo.audit(db,request['user']['id'],'background_job_cancel_requested',{'id':data['id'],'kind':before['kind'],'actor_telegram_id':actor,'changed':changed})
        return response({'changed':changed,'running':before['status']=='running'})
    app.router.add_get('/api/operations/jobs',list_jobs)
    app.router.add_post('/api/operations/jobs/cancel',cancel)
