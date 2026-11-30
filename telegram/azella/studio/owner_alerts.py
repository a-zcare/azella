"""Bounded in-Studio owner alert history in existing operational state. No delivery."""
from datetime import datetime, timezone
import json
from azella.studio.operations import health_report

CODES={'low_disk','memory_pressure','publication_review','backup_unverified','worker_stale','bot_unavailable','provider_failures','security_events','backup_failed'}
KEY='owner_alert_inbox'


def read(repo):
    rows=repo.query('SELECT value FROM studio_operational_state WHERE key=%s',(KEY,))
    return rows[0]['value'] if rows else dict(revision=0,policies={},events=[])


def observe(repo, report=None):
    report=report if report is not None else health_report(repo)
    signals=[]
    if report['disk_free']<max(256*1024**2,report['disk_total']*.05):signals.append(('low_disk','critical'))
    # Use effective cgroup limits, not only host memory on a constrained VM.
    from azella.studio.preflight import memory_report
    mem=memory_report()
    if mem['available_mb'] is not None and mem['available_mb']<128:signals.append(('memory_pressure','warning'))
    queue=repo.query("SELECT count(*) AS count FROM studio_catalog_outbox WHERE status IN ('failed','uncertain')")
    if queue[0]['count']:signals.append(('publication_review','warning'))
    if any(w['stale'] for w in report['workers']):signals.append(('worker_stale','warning'))
    if report['bot_runtime']['status'] in ('stale','unavailable'):signals.append(('bot_unavailable','warning'))
    backup=next((r for r in report['state'] if r['key']=='backup'),None)
    now=datetime.now(timezone.utc)
    if not backup or backup['value'].get('status')!='ok' or not backup['value'].get('verified') or (now-backup['updated_at']).total_seconds()>90000:
        signals.append(('backup_unverified','warning'))
    if backup and backup['value'].get('status')=='error':signals.append(('backup_failed','critical'))
    if len(repo.query("SELECT 1 FROM studio_enrichment_jobs WHERE status='error' AND updated_at>now()-interval '15 minutes' LIMIT 3"))>=3:signals.append(('provider_failures','warning'))
    if repo.query("SELECT 1 FROM studio_audit WHERE action LIKE 'security.%%' AND details->>'outcome' IN ('denied','throttled') AND created_at>now()-interval '15 minutes' LIMIT 1"):
        signals.append(('security_events','critical'))
    return signals


def update(repo, actor, data, *, observations=None):
    if not isinstance(data,dict):raise ValueError('Alert object required')
    operation=data.get('operation')
    if operation not in ('recheck','policy','ack'):raise ValueError('Unknown alert operation')
    code=data.get('code')
    if operation!='recheck' and code not in CODES:raise ValueError('Unknown alert code')
    if type(data.get('revision')) is not int:raise ValueError('Alert revision required')
    if operation=='policy' and (type(data.get('enabled')) is not bool or type(data.get('cooldown')) is not int or not 300<=data['cooldown']<=86400):
        raise ValueError('Boolean enable flag and cooldown 300..86400 required')
    if operation=='policy' and (type(data.get('notify',False)) is not bool or data.get('severity','warning') not in ('warning','critical')):raise ValueError('Invalid notification policy')
    signals=(observe(repo) if observations is None else observations) if operation=='recheck' else []
    now=int(datetime.now(timezone.utc).timestamp())
    with repo.connection() as db:
        db.execute("INSERT INTO studio_operational_state(key,value) VALUES(%s,%s::jsonb) ON CONFLICT DO NOTHING",(KEY,json.dumps(dict(revision=0,policies={},events=[]))))
        state=db.execute('SELECT value FROM studio_operational_state WHERE key=%s FOR UPDATE',(KEY,)).fetchone()['value']
        if state['revision']!=data['revision']:raise ValueError('Alerts changed; refresh before editing')
        if operation=='policy':state['policies'][code]=dict(enabled=data['enabled'],cooldown=data['cooldown'],notify=data.get('notify',False),severity=data.get('severity','warning'))
        elif operation=='ack':
            for event in state['events']:
                if event['code']==code:event['acknowledged_at']=now
        else:
            active={code for code,_ in signals}
            for event in state['events']:
                if event['code'] not in active:event['resolved']=True
            for code,severity in signals:
                policy=state['policies'].get(code,dict(enabled=True,cooldown=3600))
                if not policy['enabled']:continue
                prior=next((e for e in reversed(state['events']) if e['code']==code),None)
                if prior and not prior.get('resolved') and now-prior['last_seen']<policy['cooldown']:
                    continue
                state['events'].append(dict(code=code,severity=policy.get('severity',severity),first_seen=now,last_seen=now,acknowledged_at=None,resolved=False))
            state['events']=state['events'][-100:]
        state['revision']+=1
        db.execute('UPDATE studio_operational_state SET value=%s::jsonb,updated_at=now() WHERE key=%s',(json.dumps(state),KEY))
        repo.audit(db,actor,'operations.alerts.'+operation,dict(code=code))
    return state


def collect(repo, report):
    """Opt-in maintenance hook reuses the already-collected health snapshot."""
    state=read(repo)
    try:return update(repo,None,dict(operation='recheck',revision=state['revision']),observations=observe(repo,report))
    except ValueError:return None  # A concurrent owner action wins; observe next tick.


async def deliver(repo):
    """Existing outbound sender only; opt-in per event and globally, no private text."""
    import asyncio,os
    if os.getenv('STUDIO_TYPED_ALERTS_ENABLED','false')!='true' or os.getenv('STUDIO_ALERTS_ENABLED','false')!='true':return False
    state=await asyncio.to_thread(read,repo)
    pending=next((e for e in state['events'] if not e.get('resolved') and not e.get('acknowledged_at') and not e.get('notified_at') and state['policies'].get(e['code'],{}).get('enabled',True) and state['policies'].get(e['code'],{}).get('notify',False)),None)
    if not pending:return False
    from azella.studio.operations import notify_owner
    text='Azella '+pending['code']+' · '+pending['severity']+' · UTC '+str(pending['first_seen'])
    if not await notify_owner(repo,[text],include_admins=True):return False
    def finish():
        with repo.connection() as db:
            row=db.execute('SELECT value FROM studio_operational_state WHERE key=%s FOR UPDATE',(KEY,)).fetchone()
            if not row:return
            current=row['value']
            for e in current['events']:
                if (e['code'],e['first_seen'])==(pending['code'],pending['first_seen']):e['notified_at']=int(datetime.now(timezone.utc).timestamp())
            current['revision']+=1
            db.execute('UPDATE studio_operational_state SET value=%s::jsonb,updated_at=now() WHERE key=%s',(json.dumps(current),KEY))
    await asyncio.to_thread(finish)
    return True
