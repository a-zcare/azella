"""New delivery evidence only; receipt and snapshot commit or roll back together."""
import json
from datetime import datetime,timezone


def record(db,job,entry,*,outcome='confirmed',actor=None):
    plan=job.get('plan') or {}
    if plan.get('contract')!='single_photo_v1' or 'caption_revision' not in plan:return False
    caption=plan['caption']
    if entry.get('body')!=caption['caption'] or entry.get('kind')!='photo':raise ValueError('Snapshot does not match delivery')
    db.execute('''INSERT INTO studio_catalog_versions(item_id,job_id,source_revision,caption_revision,
        caption,hashtags,entities,image,destination,topic_id,message_id,actor_id,outcome,fingerprint,attempt_ms)
        VALUES(%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(job_id,fingerprint,caption_revision) DO NOTHING''',
        (job['item_id'],job['id'],job['revision'],plan['caption_revision'],caption['caption'],
         json.dumps(caption['hashtags']),json.dumps(caption['entities']),json.dumps(plan['media']),
         job['destination'],plan['topic_id'],entry['message_id'],actor if actor is not None else job['actor_id'],outcome,entry['digest'],max(0,int((datetime.now(timezone.utc)-job['claimed_at']).total_seconds()*1000)) if job.get('claimed_at') and outcome=='confirmed' else None))
    return True


def page(repo,item_id=0,before=0):
    item_id=int(item_id);before=int(before)
    if not 0<=item_id<2**63 or not 0<=before<2**63:raise ValueError('Invalid history cursor')
    clauses=[];params=[]
    if item_id:clauses.append('item_id=%s');params.append(item_id)
    if before:clauses.append('id<%s');params.append(before)
    rows=repo.query('SELECT * FROM studio_catalog_versions'+(' WHERE '+' AND '.join(clauses) if clauses else '')+' ORDER BY id DESC LIMIT 51',params)
    return dict(rows=rows[:50],next_before=rows[49]['id'] if len(rows)>50 else None,
        historical_backfill=False,current_record=repo.item(item_id) if item_id else None)
