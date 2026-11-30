"""Atomic resource admission. Unknown outcomes keep conservative reservations.

Only identifiers and counts are stored: never uploads, prompts or credentials.
"""
import json
import time
from datetime import datetime, timezone
from azella_core.catalog_storage import transaction, reading

METRICS = ('imports', 'media', 'storage_bytes')
SUPPORTED = {'messages_daily','messages_monthly','ai_daily','ai_monthly','tokens_daily','tokens_monthly',
             'imports_daily','imports_monthly','media_daily','media_monthly','storage_bytes'}
SAFETY = {'imports_daily':10000,'imports_monthly':100000,'media_daily':10000,'media_monthly':100000,
          'storage_bytes':1024**3,'messages_daily':10000,'messages_monthly':100000,
          'ai_daily':1000,'ai_monthly':10000,'tokens_daily':10000000,'tokens_monthly':100000000}
DDL = '''
CREATE TABLE IF NOT EXISTS platform_resource_events(event_key TEXT PRIMARY KEY,user_id INTEGER NOT NULL,group_id INTEGER,action TEXT NOT NULL,module TEXT NOT NULL,object_key TEXT,request TEXT NOT NULL,created REAL NOT NULL,state TEXT NOT NULL CHECK(state IN ('reserved','committed','released')));
CREATE INDEX IF NOT EXISTS platform_resource_actor ON platform_resource_events(user_id,created);
CREATE TABLE IF NOT EXISTS platform_resource_usage(event_key TEXT NOT NULL,kind TEXT NOT NULL,subject INTEGER NOT NULL,subscription_id INTEGER NOT NULL,imports INTEGER NOT NULL,media INTEGER NOT NULL,storage_bytes INTEGER NOT NULL,created REAL NOT NULL,PRIMARY KEY(event_key,kind,subject));
CREATE INDEX IF NOT EXISTS platform_resource_subject ON platform_resource_usage(kind,subject,created);
CREATE INDEX IF NOT EXISTS platform_resource_subscription ON platform_resource_usage(subscription_id,created);
CREATE TABLE IF NOT EXISTS platform_storage_objects(object_key TEXT NOT NULL,kind TEXT NOT NULL,subject INTEGER NOT NULL,user_id INTEGER NOT NULL,bytes INTEGER NOT NULL,event_key TEXT NOT NULL,PRIMARY KEY(object_key,kind,subject,user_id));
CREATE TABLE IF NOT EXISTS platform_quota_alerts(id INTEGER PRIMARY KEY,kind TEXT NOT NULL,subject INTEGER NOT NULL,subscription_id INTEGER NOT NULL,metric TEXT NOT NULL,period TEXT NOT NULL,threshold INTEGER NOT NULL,used INTEGER NOT NULL,cap INTEGER NOT NULL,created REAL NOT NULL,claimed REAL,UNIQUE(kind,subject,subscription_id,metric,period,threshold));
CREATE TABLE IF NOT EXISTS platform_group_counts(group_id INTEGER PRIMARY KEY,members INTEGER NOT NULL,observed REAL NOT NULL);
CREATE TABLE IF NOT EXISTS platform_group_count_attempts(group_id INTEGER PRIMARY KEY,attempted REAL NOT NULL);
'''


def periods(now):
    date=datetime.fromtimestamp(now,timezone.utc)
    return {'daily':date.replace(hour=0,minute=0,second=0,microsecond=0).timestamp(),
            'monthly':date.replace(day=1,hour=0,minute=0,second=0,microsecond=0).timestamp()}


def contexts(db,user_id,group_id,now):
    subjects=[('user',user_id)]
    if group_id is not None:
        group=db.execute("SELECT require_members FROM platform_identities WHERE kind='group' AND subject=?",(group_id,)).fetchone()
        subjects=[('group',group_id)]+([('user',user_id)] if group and group['require_members'] else [])
    output=[]
    for kind,subject in subjects:
        sub=db.execute('SELECT * FROM platform_subscriptions WHERE kind=? AND subject=? AND starts<=? AND (expires IS NULL OR expires>?) AND suspended=0 AND revoked=0 ORDER BY created DESC,id DESC LIMIT 1',(kind,subject,now,now)).fetchone()
        if not sub:continue  # authorize() already denies missing contexts.
        terms=json.loads(sub['terms'])
        output.append((kind,subject,sub['id'],terms.get('quotas',{})))
        if kind=='group' and terms.get('member_quotas'):
            output.append(('member',subject,sub['id'],terms['member_quotas']))
    return output


def alert(db,kind,subject,subscription_id,metric,start,used,cap,now,*,member_user=None):
    # A cap of zero rejects admission; no percentage division is meaningful.
    if not cap:return
    configured=db.execute("SELECT value FROM platform_settings WHERE key='quota_warning_thresholds'").fetchone()
    try:
        thresholds=json.loads(configured['value']) if configured else [50,80,100]
        if not isinstance(thresholds,list) or any(type(v) is not int or not 1<=v<=100 for v in thresholds):raise ValueError()
    except (ValueError,TypeError):thresholds=[50,80,100]
    for threshold in sorted(set(thresholds)|{100}):
        if used*100>=cap*threshold:
            period=str(int(start))+(':'+str(member_user) if kind=='member' else '')
            db.execute('INSERT OR IGNORE INTO platform_quota_alerts(kind,subject,subscription_id,metric,period,threshold,used,cap,created) VALUES(?,?,?,?,?,?,?,?,?)',
                       (kind,subject,subscription_id,metric,period,threshold,used,cap,now))


def reserve(engine,user_id,action,event_key,*,group_id=None,imports=0,media=0,storage_bytes=0,object_key=None,module=None):
    from azella.platform_access import Decision
    engine._identity('user',user_id)
    if group_id is not None:engine._identity('group',group_id)
    if not isinstance(event_key,str) or not 1<=len(event_key)<=250:raise ValueError('Invalid event key')
    if not isinstance(action,str) or not 1<=len(action)<=80:raise ValueError('Invalid action')
    if module is not None and (not isinstance(module,str) or len(module)>80):raise ValueError('Invalid module')
    if any(type(v) is not int or not 0<=v<=10**12 for v in (imports,media,storage_bytes)):raise ValueError('Invalid resource amount')
    if object_key is not None and (not isinstance(object_key,str) or not 1<=len(object_key)<=250):raise ValueError('Invalid object key')
    if storage_bytes and object_key is None:raise ValueError('Storage reservation requires stable object key')
    now=time.time();starts=periods(now)
    request=json.dumps([imports,media,storage_bytes,module],separators=(',',':'))
    with transaction(engine.path) as db:
        for setting in ('emergency_stop','maintenance'):
            mode=db.execute('SELECT value FROM platform_settings WHERE key=?',(setting,)).fetchone()
            if mode and json.loads(mode['value']):return Decision(False,setting)
        decision=engine.authorize(user_id,action,group_id=group_id,module_override=module)
        if not decision.allowed:return decision
        old=db.execute('SELECT * FROM platform_resource_events WHERE event_key=?',(event_key,)).fetchone()
        if old:
            if (old['user_id'],old['group_id'],old['action'],old['object_key'],old['request'])!=(user_id,group_id,action,object_key,request):return Decision(False,'idempotency_conflict',decision.role)
            return Decision(old['state']!='released','replayed' if old['state']=='committed' else 'reserved' if old['state']=='reserved' else 'released',decision.role,decision.subscription_id)
        rows=[];alerts=[]
        # Owner remains administratively recoverable, but physical caps remain at storage layer.
        for kind,subject,sid,limits in ([('user',user_id,0,{})] if user_id==engine.owner_id else contexts(db,user_id,group_id,now)):
            storage=storage_bytes
            if object_key:
                existing=db.execute('SELECT bytes FROM platform_storage_objects WHERE object_key=? AND kind=? AND subject=? AND user_id=?',(object_key,kind,subject,user_id if kind=='member' else 0)).fetchone()
                if existing:
                    if existing['bytes']!=storage_bytes:return Decision(False,'object_conflict',decision.role)
                    storage=0
            extra=' AND e.user_id=?' if kind=='member' else ''
            args=(kind,subject)+((user_id,) if kind=='member' else ())
            for metric,increment in (('imports',imports),('media',media),('storage_bytes',storage)):
                if not increment:continue
                for period,start in ([('active',0)] if metric=='storage_bytes' else starts.items()):
                    key=metric if period=='active' else metric+'_'+period
                    agreed=limits.get(key)
                    cap=min(agreed,SAFETY[key]) if agreed is not None else SAFETY[key]
                    used=db.execute(f'SELECT COALESCE(sum(u.{metric}),0) FROM platform_resource_usage u JOIN platform_resource_events e ON e.event_key=u.event_key WHERE u.kind=? AND u.subject=?{extra} AND u.created>=? AND e.state!=\'released\'',args+(start,)).fetchone()[0]
                    if used+increment>cap:return Decision(False,'quota_'+key,decision.role,sid)
                    alerts.append((kind,subject,sid,key,start,used+increment,cap))
            rows.append((event_key,kind,subject,sid,imports,media,storage,now))
        db.execute('INSERT INTO platform_resource_events VALUES(?,?,?,?,?,?,?,?,?)',(event_key,user_id,group_id,action,module or action,object_key,request,now,'reserved'))
        db.executemany('INSERT INTO platform_resource_usage VALUES(?,?,?,?,?,?,?,?)',rows)
        for args in alerts:alert(db,*args,now,member_user=user_id)
    return decision


def finish(engine,event_key,*,success,imports=None,media=None):
    if type(success) is not bool:raise ValueError('Boolean required')
    with transaction(engine.path) as db:
        row=db.execute('SELECT * FROM platform_resource_events WHERE event_key=?',(event_key,)).fetchone()
        if not row:raise ValueError('Unknown reservation')
        if row['state']!='reserved':return row['state']
        for metric,actual in (('imports',imports),('media',media)):
            if actual is not None:
                if not success or type(actual) is not int or actual<0:raise ValueError('Invalid final usage')
                reserved=db.execute(f'SELECT max({metric}) FROM platform_resource_usage WHERE event_key=?',(event_key,)).fetchone()[0]
                if reserved is not None and actual>reserved:raise ValueError('Final usage exceeds reservation')
                db.execute(f'UPDATE platform_resource_usage SET {metric}=? WHERE event_key=?',(actual,event_key))
        if success and row['object_key']:
            for used in db.execute('SELECT * FROM platform_resource_usage WHERE event_key=? AND storage_bytes>0',(event_key,)).fetchall():
                member=row['user_id'] if used['kind']=='member' else 0
                result=db.execute('INSERT OR IGNORE INTO platform_storage_objects VALUES(?,?,?,?,?,?)',(row['object_key'],used['kind'],used['subject'],member,used['storage_bytes'],event_key))
                if not result.rowcount:
                    db.execute('UPDATE platform_resource_usage SET storage_bytes=0 WHERE event_key=? AND kind=? AND subject=?',(event_key,used['kind'],used['subject']))
        state='committed' if success else 'released'
        db.execute('UPDATE platform_resource_events SET state=? WHERE event_key=?',(state,event_key))
        return state


def release_storage(engine,object_key):
    if not isinstance(object_key,str) or not object_key:raise ValueError('Invalid object key')
    with transaction(engine.path) as db:
        rows=db.execute('SELECT * FROM platform_storage_objects WHERE object_key=?',(object_key,)).fetchall()
        for row in rows:
            db.execute('UPDATE platform_resource_usage SET storage_bytes=max(0,storage_bytes-?) WHERE event_key=? AND kind=? AND subject=?',(row['bytes'],row['event_key'],row['kind'],row['subject']))
        db.execute('UPDATE platform_resource_usage SET storage_bytes=0 WHERE event_key IN (SELECT event_key FROM platform_resource_events WHERE object_key=?)',(object_key,))
        db.execute('DELETE FROM platform_storage_objects WHERE object_key=?',(object_key,))
        return len(rows)


def usage(engine,user_id,*,group_id=None):
    now=time.time();starts=periods(now)
    column='e.user_id' if group_id is None else 'e.group_id'
    subject=user_id if group_id is None else group_id
    with reading(engine.path) as db:
        result={}
        for period,start in starts.items():
            row=db.execute(f'SELECT COALESCE(sum(u.imports),0) imports,COALESCE(sum(u.media),0) media FROM platform_resource_usage u JOIN platform_resource_events e ON e.event_key=u.event_key WHERE {column}=? AND u.kind=? AND e.state!=\'released\' AND u.created>=?',(subject,'user' if group_id is None else 'group',start)).fetchone()
            result[period]=dict(row)
        result['storage_bytes']=db.execute(f'SELECT COALESCE(sum(u.storage_bytes),0) FROM platform_resource_usage u JOIN platform_resource_events e ON e.event_key=u.event_key WHERE {column}=? AND u.kind=? AND e.state!=\'released\'',(subject,'user' if group_id is None else 'group')).fetchone()[0]
        return result


def erase_identity(path,user_id):
    """After personal DB removal, unlink resource identity without losing group totals.

    Retained global files still consume global/shared capacity. Per-user personal
    storage is released only once the authoritative private database is absent.
    This is safe to retry after a crash between file removal and this transaction.
    """
    import secrets
    from azella.personal_libraries import database
    if type(user_id) is not int or user_id<=0:raise ValueError('Invalid identity')
    if database(path,user_id).exists():return {'retained':'personal library still exists'}
    with transaction(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='platform_resource_events'").fetchone():return {'anonymized':0}
        events=db.execute('SELECT event_key,object_key FROM platform_resource_events WHERE user_id=?',(user_id,)).fetchall()
        for event in events:
            old=event['event_key'];new='erased:'+secrets.token_hex(24)
            personal=bool(event['object_key'] and event['object_key'].startswith('personal:'+str(user_id)+':'))
            if personal:
                db.execute('UPDATE platform_resource_usage SET storage_bytes=0 WHERE event_key=?',(old,))
                db.execute('DELETE FROM platform_storage_objects WHERE object_key=?',(event['object_key'],))
            db.execute('UPDATE platform_resource_usage SET event_key=?,subject=CASE WHEN kind=\'user\' THEN 0 ELSE subject END WHERE event_key=?',(new,old))
            db.execute('UPDATE platform_storage_objects SET event_key=? WHERE event_key=?',(new,old))
            db.execute('UPDATE platform_resource_events SET event_key=?,user_id=0,object_key=CASE WHEN ? THEN NULL ELSE object_key END WHERE event_key=?',(new,int(personal),old))
        db.execute("DELETE FROM platform_storage_objects WHERE kind='member' AND user_id=?",(user_id,))
        # Event keys are unique, so per-user rows can be safely deidentified.
        db.execute("DELETE FROM platform_storage_objects WHERE kind='user' AND subject=?",(user_id,))
        db.execute("UPDATE platform_quota_alerts SET subject=0 WHERE kind='user' AND subject=?",(user_id,))
        db.execute("DELETE FROM platform_quota_alerts WHERE kind='member' AND period LIKE ?",('%:'+str(user_id),))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='platform_usage'").fetchone():
            for used in db.execute('SELECT event_key FROM platform_usage WHERE user_id=?',(user_id,)).fetchall():
                db.execute('UPDATE platform_usage SET user_id=0,event_key=? WHERE event_key=?',('erased:'+secrets.token_hex(24),used['event_key']))
        return {'anonymized':len(events)}


def reconcile_storage(engine,user_id,objects,*,group_id=None):
    import hashlib
    engine._identity('user',user_id)
    if group_id is not None:engine._identity('group',group_id)
    if not isinstance(objects,list) or len(objects)>100000:raise ValueError('Invalid storage inventory')
    for key,size in objects:
        if not isinstance(key,str) or not 1<=len(key)<=250 or type(size) is not int or not 0<=size<=10**12:raise ValueError('Invalid storage object')
    now=time.time();added=0
    with transaction(engine.path) as db:
        allocations=[('user',user_id,0,{})] if user_id==engine.owner_id else contexts(db,user_id,group_id,now)
        for key,size in objects:
            event='storage-baseline:'+hashlib.sha256((str(user_id)+':'+str(group_id)+':'+key).encode()).hexdigest()
            for kind,subject,sid,_ in allocations:
                member=user_id if kind=='member' else 0
                if db.execute('SELECT 1 FROM platform_storage_objects WHERE object_key=? AND kind=? AND subject=? AND user_id=?',(key,kind,subject,member)).fetchone():continue
                # A persisted reservation already covers an asset whose receipt
                # was lost. Turn its first allocation into the actual reference.
                prior=db.execute("SELECT u.event_key,u.storage_bytes FROM platform_resource_usage u JOIN platform_resource_events e ON e.event_key=u.event_key WHERE e.object_key=? AND u.kind=? AND u.subject=? AND e.user_id=? AND e.state!='released' AND u.storage_bytes>0 LIMIT 1",(key,kind,subject,user_id)).fetchone()
                charged=prior['event_key'] if prior else event
                if not prior:
                    db.execute('INSERT OR IGNORE INTO platform_resource_events VALUES(?,?,?,?,?,?,?,?,?)',(event,user_id,group_id,'search','library',key,json.dumps([0,0,size,'library']),now,'committed'))
                    db.execute('INSERT OR IGNORE INTO platform_resource_usage VALUES(?,?,?,?,?,?,?,?)',(event,kind,subject,sid,0,0,size,now))
                db.execute('INSERT INTO platform_storage_objects VALUES(?,?,?,?,?,?)',(key,kind,subject,member,size,charged))
                added+=1
    return added
