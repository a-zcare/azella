"""Opt-in, encrypted, bounded context; clearing fences in-flight responses."""
import json
import os
import re
from .service import external_id
from .policies import scope


def key(p,d):
    channel=str(d.get('channel_id') or 'dm')
    if channel!='dm' and not re.fullmatch(r'[1-9][0-9]{0,19}',channel):raise ValueError('Invalid conversation channel')
    return p.platform,external_id(d.get('user_id')),scope(p.platform,d.get('guild_id')),channel

def cipher():
    from cryptography.fernet import Fernet
    value=os.getenv('AZELLA_CONVERSATION_KEY','')
    if not value:raise PermissionError('Encrypted memory is not configured')
    return Fernet(value.encode())

def configure(repo,p,data):
    args=key(p,data);enabled=data.get('enabled',False);turns=data.get('max_turns',4);days=data.get('retention_days',1)
    if type(enabled) is not bool or type(turns) is not int or not 1<=turns<=10 or type(days) is not int or not 1<=days<=30:raise ValueError('Invalid memory policy')
    if enabled:cipher()
    with repo.connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,28))',(p.platform+':'+args[1],))
        existing=db.execute('SELECT 1 FROM azella_conversations WHERE platform=%s AND user_id=%s AND scope=%s AND channel_id=%s',args).fetchone()
        if not existing and db.execute('SELECT count(*) AS n FROM azella_conversations WHERE platform=%s AND user_id=%s',args[:2]).fetchone()['n']>=30:raise ValueError('At most 30 conversation contexts per account')
        db.execute('INSERT INTO azella_conversations(platform,user_id,scope,channel_id,enabled,max_turns,retention_days) VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(platform,user_id,scope,channel_id) DO UPDATE SET enabled=excluded.enabled,max_turns=excluded.max_turns,retention_days=excluded.retention_days,epoch=azella_conversations.epoch+1',(*args,enabled,turns,days))
        if not enabled:db.execute('DELETE FROM azella_conversation_turns WHERE platform=%s AND user_id=%s AND scope=%s AND channel_id=%s',args)
    return {'enabled':enabled,'max_turns':turns,'retention_days':days}

def clear(repo,p,data):
    args=key(p,data)
    if data.get('all_contexts') is True:
        with repo.connection() as db:
            db.execute('UPDATE azella_conversations SET epoch=epoch+1 WHERE platform=%s AND user_id=%s',args[:2])
            db.execute('DELETE FROM azella_conversation_turns WHERE platform=%s AND user_id=%s',args[:2])
        return {'cleared':True,'all_contexts':True}
    with repo.connection() as db:
        db.execute('UPDATE azella_conversations SET epoch=epoch+1 WHERE platform=%s AND user_id=%s AND scope=%s AND channel_id=%s',args)
        db.execute('DELETE FROM azella_conversation_turns WHERE platform=%s AND user_id=%s AND scope=%s AND channel_id=%s',args)
    return {'cleared':True}

def load(repo,p,data):
    args=key(p,data)
    with repo.connection() as db:
        db.execute("DELETE FROM azella_conversation_turns WHERE id IN(SELECT t.id FROM azella_conversation_turns t WHERE NOT EXISTS(SELECT 1 FROM azella_conversations c WHERE (c.platform,c.user_id,c.scope,c.channel_id)=(t.platform,t.user_id,t.scope,t.channel_id) AND c.enabled AND t.created_at>now()-c.retention_days*interval '1 day') ORDER BY t.id LIMIT 1000)")
        row=db.execute('SELECT * FROM azella_conversations WHERE platform=%s AND user_id=%s AND scope=%s AND channel_id=%s',args).fetchone()
        if not row or not row['enabled']:return None,[]
        rows=db.execute('SELECT encrypted_text FROM azella_conversation_turns WHERE platform=%s AND user_id=%s AND scope=%s AND channel_id=%s ORDER BY id DESC LIMIT %s',(*args,row['max_turns'])).fetchall()
    crypt=cipher();turns=[];size=0
    for r in rows:
        value=json.loads(crypt.decrypt(r['encrypted_text'].encode()))
        n=len(json.dumps(value,ensure_ascii=False).encode())
        if size+n>2400:break
        turns.insert(0,value);size+=n
    return row['epoch'],turns

def save(repo,p,data,epoch,question,answer):
    if epoch is None:return
    args=key(p,data);value=json.dumps({'user':question,'assistant':answer},ensure_ascii=False).encode()
    if len(value)>4000:return
    token=cipher().encrypt(value).decode()
    with repo.connection() as db:
        row=db.execute('SELECT * FROM azella_conversations WHERE platform=%s AND user_id=%s AND scope=%s AND channel_id=%s FOR UPDATE',args).fetchone()
        if not row or not row['enabled'] or row['epoch']!=epoch:return
        db.execute('INSERT INTO azella_conversation_turns(platform,user_id,scope,channel_id,encrypted_text) VALUES(%s,%s,%s,%s,%s)',(*args,token))
        db.execute('DELETE FROM azella_conversation_turns WHERE platform=%s AND user_id=%s AND scope=%s AND channel_id=%s AND id NOT IN(SELECT id FROM azella_conversation_turns WHERE platform=%s AND user_id=%s AND scope=%s AND channel_id=%s ORDER BY id DESC LIMIT %s)',(*args,*args,row['max_turns']))


def retention(repo):
    """Existing Studio maintenance runs this even when both bots are offline."""
    with repo.connection() as db:
        db.execute("DELETE FROM azella_conversation_turns WHERE id IN(SELECT t.id FROM azella_conversation_turns t WHERE NOT EXISTS(SELECT 1 FROM azella_conversations c WHERE (c.platform,c.user_id,c.scope,c.channel_id)=(t.platform,t.user_id,t.scope,t.channel_id) AND c.enabled AND t.created_at>now()-c.retention_days*interval '1 day') ORDER BY t.id LIMIT 1000)")
        db.execute('DELETE FROM azella_link_challenges WHERE expires_at<now()')
        db.execute("DELETE FROM azella_core_nonces WHERE created_at<now()-interval '3 minutes'")
        db.execute("DELETE FROM azella_core_user_rates WHERE window_start<now()-interval '3 minutes'")
