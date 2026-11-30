"""Existing durable lookup queue with opt-in, guarded fill-only metadata policies."""
import asyncio
import json
import logging
from datetime import datetime,timezone

from azella.studio.accounts import allows
from azella.studio.content_tools import changes, fill_missing, snapshot


def claim(repo):
    with repo.connection() as db:
        row=db.execute("""SELECT j.* FROM studio_enrichment_jobs j WHERE
            NOT paused AND ((status='queued' AND next_at<=now()) OR (status='processing' AND updated_at<now()-interval '10 minutes') OR (source IS NOT NULL AND status='proposed' AND plan_token IS NOT NULL AND auto_apply AND updated_at<now()-interval '10 minutes'))
            ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1""").fetchone()
        if not row:return None
        if row.get('source'):
            from azella.studio.scoped_enrichment import claim as scoped_claim
            return scoped_claim(repo,db,row)
        user=db.execute('SELECT * FROM studio_users WHERE id=%s AND enabled FOR SHARE',(row['user_id'],)).fetchone()
        if not user or not allows(user,'library'):
            db.execute("UPDATE studio_enrichment_jobs SET status='dismissed',note='Права на обработку отозваны',updated_at=now() WHERE id=%s",(row['id'],));return None
        if row['attempts']>=3:
            db.execute("UPDATE studio_enrichment_jobs SET status='error',note='Попытки исчерпаны',updated_at=now() WHERE id=%s",(row['id'],));return None
        item=snapshot(db,row['item_id'])
        if item['revision']!=row['revision']:
            db.execute("UPDATE studio_enrichment_jobs SET status='stale',note='Карточка изменена после постановки в очередь',updated_at=now() WHERE id=%s",(row['id'],));return None
        db.execute("UPDATE studio_enrichment_jobs SET status='processing',attempts=attempts+1,generation=generation+1,updated_at=now() WHERE id=%s",(row['id'],))
        return dict(row,item=item,generation=row['generation']+1)


def finish(repo,job,result):
    if job.get('source'):
        from azella.studio.scoped_enrichment import finish as scoped_finish
        return scoped_finish(repo,job,result)
    from azella.studio.operations import user_work_allowed
    if not user_work_allowed(repo,job['user_id'],'enrichment'):return
    with repo.connection() as db:
        current=db.execute('SELECT * FROM studio_enrichment_jobs WHERE id=%s FOR UPDATE',(job['id'],)).fetchone()
        if current['status']!='processing' or current['generation']!=job['generation']:return
        if current['paused']:
            db.execute("UPDATE studio_enrichment_jobs SET status='queued',updated_at=now() WHERE id=%s",(job['id'],));return
        user=db.execute('SELECT * FROM studio_users WHERE id=%s AND enabled FOR SHARE',(current['user_id'],)).fetchone()
        if not user or not allows(user,'library'):
            db.execute("UPDATE studio_enrichment_jobs SET status='dismissed',updated_at=now() WHERE id=%s",(job['id'],));return
        item=snapshot(db,current['item_id'],lock=True)
        if item['revision']!=current['revision']:
            db.execute("UPDATE studio_enrichment_jobs SET status='stale',updated_at=now() WHERE id=%s",(job['id'],));return
        proposal=result['candidate']
        if current.get('provider')=='auto':
            from azella.studio.metadata_proposals import factual
            proposal=factual(proposal)
        candidate=fill_missing(item,proposal)
        diff=changes(item,candidate)
        status='proposed' if diff or result.get('images') else 'empty'
        policy=db.execute('SELECT * FROM studio_automation_policies WHERE kind=%s FOR SHARE',(item['kind'],)).fetchone() if current['policy_revision'] else None
        auto=bool(current['purpose']=='metadata' and diff and current['auto_apply'] and result.get('confident') is True and result.get('confidence',0)>=.95 and policy and policy['enabled'] and policy['auto_apply'] and policy['revision']==current['policy_revision'])
        provider=db.execute('SELECT enabled,terms_acknowledged FROM studio_metadata_providers WHERE name=%s FOR SHARE',(result.get('provider_id'),)).fetchone()
        auto=bool(auto and provider and provider['enabled'] and provider['terms_acknowledged'] and result.get('provider_id') in policy['providers'])
        if auto:
            from azella.studio.quality import inspect_item
            auto=not any(i['severity']=='error' for i in inspect_item(candidate))
        if auto:
            from azella.studio.content_tools import write_snapshot
            candidate['editorial_state']='draft'
            write_snapshot(repo,db,item,candidate,current['user_id'],exact_state=True)
            status='applied'
            repo.audit(db,current['user_id'],'metadata.auto_filled',{'item_id':item['id'],'job_id':job['id'],'confidence':result['confidence']})
        db.execute('UPDATE studio_enrichment_jobs SET confidence=%s,images=%s::jsonb WHERE id=%s',(result.get('confidence'),json.dumps(result.get('images',[])[:5]),job['id']))
        note=str(result.get('note',''))[:500]
        if result.get('suggestions'):note+=' · Есть неоднозначные или конфликтующие сведения; они не включены в дополнение.'
        db.execute('UPDATE studio_enrichment_jobs SET status=%s,candidate=%s::jsonb,changes=%s::jsonb,note=%s,updated_at=now() WHERE id=%s',
                   (status,json.dumps(candidate,default=str),json.dumps(diff,default=str),note,job['id']))


def failed(repo,job):
    with repo.connection() as db:
        db.execute("""UPDATE studio_enrichment_jobs SET status=CASE WHEN attempts>=3 THEN 'error' ELSE 'queued' END,
            note='Источник недоступен или ответ не прошёл проверку. До трёх попыток.',
            next_at=now()+interval '5 minutes',updated_at=now() WHERE id=%s AND generation=%s AND status='processing'""",(job['id'],job['generation']))


async def process_one(repo):
    from azella.studio.operations import work_paused,user_work_allowed
    if await asyncio.to_thread(work_paused):return False
    from azella.studio.ai import enrichment
    job=await asyncio.to_thread(claim,repo)
    if not job:return False
    if not job.get('source') and not await asyncio.to_thread(user_work_allowed,repo,job['user_id'],'enrichment'):
        with repo.connection() as db:db.execute("UPDATE studio_enrichment_jobs SET status='queued',attempts=GREATEST(0,attempts-1),next_at=now()+interval '1 minute',updated_at=now() WHERE id=%s AND generation=%s AND status='processing'",(job['id'],job['generation']))
        return False
    try:
        if job.get('source'):
            from azella.studio import scoped_enrichment
            if job.get('plan_token'):
                users=await asyncio.to_thread(repo.query,'SELECT * FROM studio_users WHERE id=%s AND enabled',(job['user_id'],))
                await asyncio.to_thread(scoped_enrichment.apply,repo,__import__('azella.modules',fromlist=['database']).database(),users[0],job['id'],automatic=job['auto_apply'])
                return True
            result=await asyncio.wait_for(scoped_enrichment.discover(repo,job),timeout=60)
        elif job.get('provider')=='auto':
            from azella.studio.platform_automation import discover
            result=await asyncio.wait_for(discover(repo,job['item'],manual=job['policy_revision'] is None),timeout=60)
        else:
            from azella.studio.platform_automation import require_legacy_provider
            await asyncio.to_thread(require_legacy_provider,repo,job['item'])
            result=await asyncio.wait_for(enrichment(job['item']),timeout=60)
        await asyncio.to_thread(finish,repo,job,result)
    except asyncio.CancelledError:raise
    except Exception as exc:
        logging.getLogger('studio').warning('enrichment_job_failed %s',type(exc).__name__)
        await asyncio.to_thread(failed,repo,job)
    return True


async def worker(repo):
    while True:
        try:
            from azella.modules import enabled
            active=await asyncio.to_thread(enabled,'enrichment')
            if active:
                from azella.studio.platform_automation import schedule
                await asyncio.to_thread(schedule,repo)
                from azella.studio.scoped_enrichment import schedule as scoped_schedule,cleanup as scoped_cleanup
                await asyncio.to_thread(scoped_cleanup,repo)
                await asyncio.to_thread(scoped_schedule,repo)
            processed=await process_one(repo) if active else False
            from azella.studio.operations import heartbeat
            await asyncio.to_thread(heartbeat,repo,'enrichment')
        except asyncio.CancelledError:raise
        except Exception as exc:
            logging.getLogger('studio').error('enrichment_worker_failed %s',type(exc).__name__)
            processed=False
        await asyncio.sleep(2 if processed else 10)
