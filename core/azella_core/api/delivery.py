"""Authoritative delivery extension using shared approval/idempotency contracts."""
import json
import secrets
from .service import guild_access,external_id,publication_record
from azella.publishing_contract import idempotency,safe_retry


def presentation(record):
    try:from azella_discord.presentation import build
    except ImportError:raise ValueError('Install the versioned Discord presentation wheel in the Core environment') from None
    return build(record,image=record['has_image'])


def preview(repo,user,data):
    from .studio import owner
    owner(repo,user);g=guild_access(repo,data.get('guild_id'),library=True);r=publication_record(repo,data['item_id'])
    channel=g['channels'].get(r['category'])
    return {'record':r,'embed':presentation(r),'guild_id':g['id'],'guild_revision':g['revision'],'channel_id':channel,'idempotency_key':idempotency('discord',r['id'],r['revision'],channel)}


def enqueue(repo,user,data):
    from .studio import owner
    owner(repo,user)
    if data.get('confirmation')!='QUEUE_DISCORD':raise ValueError('Explicit queue confirmation required')
    with repo.connection() as db:
        db.execute('SELECT * FROM azella_discord_delivery_policy WHERE singleton FOR UPDATE')
        g=db.execute('SELECT * FROM azella_guilds WHERE id=%s FOR SHARE',(external_id(data.get('guild_id')),)).fetchone()
        if not g or g['state']!='approved' or not g['library_enabled']:raise PermissionError('Approved guild required')
        item=db.execute('SELECT * FROM studio_items WHERE id=%s FOR SHARE',(data.get('item_id'),)).fetchone()
        r=publication_record(repo,data['item_id']);embed=presentation(r);channel=g['channels'].get(r['category'])
        if not channel or channel!=data.get('channel_id') or r['revision']!=data.get('revision') or data.get('guild_revision',g['revision'])!=g['revision']:raise ValueError('Preview revision or explicit channel changed')
        row=db.execute("INSERT INTO azella_platform_deliveries(item_id,revision,platform,guild_id,channel_id,actor_id,presentation,guild_revision,image_digest) VALUES(%s,%s,'discord',%s,%s,%s,%s::jsonb,%s,%s) ON CONFLICT(item_id,revision,platform,guild_id,channel_id) DO NOTHING RETURNING id,state",(r['id'],r['revision'],g['id'],channel,user['id'],json.dumps(embed),g['revision'],r['image_digest'])).fetchone()
        if not row:row=db.execute('SELECT id,state FROM azella_platform_deliveries WHERE item_id=%s AND revision=%s AND guild_id=%s AND channel_id=%s',(r['id'],r['revision'],g['id'],channel)).fetchone()
        repo.audit(db,user['id'],'core.delivery_queued',{'id':row['id'],'platform':'discord'})
        return row


def eligible(repo,db,job):
    from .studio import owner
    g=db.execute('SELECT * FROM azella_guilds WHERE id=%s FOR SHARE',(job['guild_id'],)).fetchone()
    if not g or g['state']!='approved' or not g['library_enabled']:raise PermissionError('Guild unavailable')
    actors=repo.query('SELECT * FROM studio_users WHERE id=%s AND enabled',(job['actor_id'],))
    if not actors:raise PermissionError('Actor unavailable')
    owner(repo,actors[0]);item=publication_record(repo,job['item_id'])
    if item['revision']!=job['revision'] or g['channels'].get(item['category'])!=job['channel_id']:raise ValueError('Content or route changed')
    from .policies import subscription
    from .auth import Principal
    subscription(repo,Principal('delivery','discord',frozenset()),{'user_id':'1','guild_id':g['id']},'search',required=g.get('subscription_required',False))
    if job.get('image_digest') and job['image_digest']!=item['image_digest']:raise ValueError('Primary image changed; review again')
    native=presentation(item)
    if job['presentation'] is not None and job['presentation']!=native:raise ValueError('Presentation changed; review a new preview')
    return item,native


def claim(repo):
    with repo.connection() as db:
        policy=db.execute('SELECT *,next_at>now() AS wait FROM azella_discord_delivery_policy WHERE singleton FOR UPDATE').fetchone()
        db.execute("UPDATE azella_platform_deliveries SET state='uncertain',error='worker_lost' WHERE state='sending' AND updated_at<now()-interval '2 minutes'")
        if not policy['enabled'] or policy['paused'] or policy['wait']:return None
        job=db.execute("SELECT * FROM azella_platform_deliveries WHERE state='queued' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1").fetchone()
        if not job:return None
        try:item,native=eligible(repo,db,job)
        except (PermissionError,LookupError,ValueError):
            db.execute("UPDATE azella_platform_deliveries SET state='stale',error='authorization_content_or_route_changed',updated_at=now() WHERE id=%s",(job['id'],));return None
        token=secrets.token_urlsafe(32)
        db.execute("UPDATE azella_platform_deliveries SET state='sending',claim_token=%s,presentation=%s::jsonb,attempts=attempts+1,updated_at=now() WHERE id=%s",(token,json.dumps(native),job['id']))
        db.execute("INSERT INTO azella_delivery_attempts(delivery_id,outcome) VALUES(%s,'claimed')",(job['id'],))
        db.execute("UPDATE azella_discord_delivery_policy SET next_at=now()+interval '3 seconds'")
        return dict(id=job['id'],claim_token=token,guild_id=job['guild_id'],channel_id=job['channel_id'],record=item,embed=native)


def authorize(repo,data):
    with repo.connection() as db:
        policy=db.execute('SELECT * FROM azella_discord_delivery_policy WHERE singleton FOR SHARE').fetchone()
        job=db.execute("SELECT * FROM azella_platform_deliveries WHERE id=%s AND state='sending' AND updated_at>now()-interval '90 seconds' FOR UPDATE",(data.get('id'),)).fetchone()
        if not policy['enabled'] or policy['paused'] or not job or not secrets.compare_digest(job['claim_token'] or '',str(data.get('claim_token',''))):raise PermissionError('Delivery lease unavailable')
        item,native=eligible(repo,db,job)
        db.execute('UPDATE azella_platform_deliveries SET preflight_at=now() WHERE id=%s',(job['id'],))
        return {'authorized':True,'revision':item['revision']}


def receipt(repo,data):
    status=data.get('state');message=data.get('message_id')
    if status not in ('sent','failed','uncertain'):raise ValueError('Invalid receipt')
    if status=='sent':external_id(message)
    with repo.connection() as db:
        job=db.execute('SELECT * FROM azella_platform_deliveries WHERE id=%s FOR UPDATE',(data.get('id'),)).fetchone()
        if not job or not secrets.compare_digest(job['claim_token'] or '',str(data.get('claim_token',''))):raise PermissionError('Claim unavailable')
        if job['state']==status and job['receipt']==message:return {'ok':True}
        if job['state'] not in ('sending','uncertain'):raise ValueError('Delivery already resolved')
        if status=='sent':
            db.execute("INSERT INTO azella_delivery_receipts(delivery_id,guild_id,channel_id,message_id,revision,presentation,outcome) VALUES(%s,%s,%s,%s,%s,%s::jsonb,'confirmed')",(job['id'],job['guild_id'],job['channel_id'],message,job['revision'],json.dumps(job['presentation'] or {})))
        db.execute('UPDATE azella_platform_deliveries SET state=%s,receipt=%s,updated_at=now() WHERE id=%s',(status,message,job['id']))
        db.execute('INSERT INTO azella_delivery_attempts(delivery_id,outcome) VALUES(%s,%s)',(job['id'],status))
        repo.audit(db,None,'core.delivery_receipt',{'id':job['id'],'state':status})
    return {'ok':True}


def control(repo,user,data):
    from .studio import owner
    owner(repo,user);op=data.get('operation')
    if op=='retry':
        with repo.connection() as db:
            db.execute('SELECT * FROM azella_discord_delivery_policy WHERE singleton FOR UPDATE')
            row=db.execute('SELECT * FROM azella_platform_deliveries WHERE id=%s FOR UPDATE',(data['id'],)).fetchone()
            if not row:raise LookupError('Delivery unavailable')
            safe_retry(row['state']);eligible(repo,db,row)
            if row['attempts']>=5:raise ValueError('Attempt limit reached; review evidence')
            db.execute("UPDATE azella_platform_deliveries SET state='queued',claim_token=NULL,error=NULL,updated_at=now() WHERE id=%s",(row['id'],))
            repo.audit(db,user['id'],'core.delivery_retry',{'id':row['id']})
        return {'queued':True}
    if op=='reconcile':
        if data.get('confirmation')!='RECONCILE_DISCORD' or not isinstance(data.get('evidence'),str) or not 8<=len(data['evidence'])<=500:raise ValueError('Verified remote evidence required')
        message=external_id(data.get('message_id'))
        with repo.connection() as db:
            row=db.execute('SELECT * FROM azella_platform_deliveries WHERE id=%s FOR UPDATE',(data['id'],)).fetchone()
            if not row or row['state']!='uncertain':raise ValueError('Only uncertain deliveries may be reconciled')
            db.execute("INSERT INTO azella_delivery_receipts(delivery_id,guild_id,channel_id,message_id,revision,presentation,outcome) VALUES(%s,%s,%s,%s,%s,%s::jsonb,'reconciled')",(row['id'],row['guild_id'],row['channel_id'],message,row['revision'],json.dumps(row['presentation'] or {})))
            db.execute("UPDATE azella_platform_deliveries SET state='sent',receipt=%s,updated_at=now() WHERE id=%s",(message,row['id']))
            db.execute("INSERT INTO azella_delivery_attempts(delivery_id,outcome) VALUES(%s,'reconciled')",(row['id'],))
            repo.audit(db,user['id'],'core.delivery_reconciled',{'id':row['id'],'evidence':data['evidence']})
        return {'reconciled':True}
    raise ValueError('Unsupported delivery control')
