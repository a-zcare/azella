"""Raw-request HMAC with durable replay rejection and worker-safe throttling."""
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
import re
import time

@dataclass(frozen=True)
class Principal:
    key_id: str
    platform: str
    scopes: frozenset

def signature(secret,method,target,timestamp,nonce,body):
    message='\n'.join((method.upper(),target,timestamp,nonce,hashlib.sha256(body).hexdigest()))
    return hmac.new(secret.encode(),message.encode(),hashlib.sha256).hexdigest()

def credentials():
    values=json.loads(os.getenv('AZELLA_CORE_CREDENTIALS','{}'))
    if not isinstance(values,dict):raise ValueError('Invalid Core credentials')
    for key,c in values.items():
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',key) or c.get('platform') not in ('telegram','discord') or len(c.get('secret',''))<32:
            raise ValueError('Invalid Core credential configuration')
        if set(c.get('scopes',[]))-{'library:read','library:write','guild:register','runtime:write','ai:ask','identity:link','delivery:work'}:
            raise ValueError('Unsupported Core scope')
        if c['platform']=='telegram' and 'delivery:work' in c.get('scopes',[]):raise ValueError('Delivery scope is Discord-only')
    return values

def verify(repo,headers,method,target,body,now=None):
    now=time.time() if now is None else now
    key=headers.get('X-Azella-Key','');c=credentials().get(key)
    ts=headers.get('X-Azella-Time','');nonce=headers.get('X-Azella-Nonce','');supplied=headers.get('X-Azella-Signature','')
    if not c or not re.fullmatch(r'[0-9]{10}',ts) or abs(now-int(ts))>60 or not re.fullmatch(r'[A-Za-z0-9_-]{22,80}',nonce):
        raise PermissionError('Invalid service authentication')
    if not hmac.compare_digest(supplied,signature(c['secret'],method,target,ts,nonce,body)):
        raise PermissionError('Invalid service authentication')
    with repo.connection() as db:
        # Serialize both nonce insertion and fixed-window rate check across workers.
        db.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,27))',(key,))
        db.execute("DELETE FROM azella_core_nonces WHERE created_at<now()-interval '3 minutes'")
        if db.execute("SELECT count(*) AS n FROM azella_core_nonces WHERE key_id=%s AND created_at>now()-interval '1 minute'",(key,)).fetchone()['n']>=120:
            raise BlockingIOError('Service rate limit')
        if not db.execute('INSERT INTO azella_core_nonces(key_id,nonce) VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING nonce',(key,nonce)).fetchone():
            raise PermissionError('Request replay rejected')
    return Principal(key,c['platform'],frozenset(c.get('scopes',[])))


def user_rate(repo,p,user):
    from .service import external_id
    external_id(user)
    with repo.connection() as db:
        db.execute("DELETE FROM azella_core_user_rates WHERE window_start<now()-interval '3 minutes'")
        row=db.execute("INSERT INTO azella_core_user_rates(platform,user_id,window_start,hits) VALUES(%s,%s,date_trunc('minute',now()),1) ON CONFLICT(platform,user_id,window_start) DO UPDATE SET hits=azella_core_user_rates.hits+1 WHERE azella_core_user_rates.hits<30 RETURNING hits",(p.platform,user)).fetchone()
        if not row:raise BlockingIOError('User transport rate limit')
