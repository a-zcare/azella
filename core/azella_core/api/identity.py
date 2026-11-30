"""Explicit cross-account consent and own-platform privacy controls."""
import hashlib
import hmac
import os
from psycopg import sql
from .service import external_id


def quota_subjects(platform,user):
    """Erasure cannot reset allowance if an owner grants access again."""
    secret=os.getenv('AZELLA_PRIVACY_KEY','')
    if not secret:return [user]
    if len(secret)<32:raise PermissionError('Privacy pseudonym key must be configured')
    return [user,'deleted:'+hmac.new(secret.encode(),(platform+':'+user).encode(),hashlib.sha256).hexdigest()]


def export(repo,p,data):
    user=external_id(data.get('user_id'))
    offset=data.get('offset',0)
    if type(offset) is not int or not 0<=offset<=1000000 or offset%1000:raise ValueError('Usage export offset must be a multiple of 1000')
    field={'telegram':'telegram_id','discord':'discord_id'}[p.platform]
    memory=[]
    rows=repo.query('SELECT encrypted_text FROM azella_conversation_turns WHERE platform=%s AND user_id=%s ORDER BY id DESC LIMIT 300',(p.platform,user))
    if rows:
        from .conversations import cipher
        import json
        crypt=cipher();memory=[json.loads(crypt.decrypt(r['encrypted_text'].encode())) for r in rows]
    total=repo.query('SELECT count(*) AS n FROM azella_ai_requests WHERE platform=%s AND user_id=%s',(p.platform,user))[0]['n']
    return {'conversation_turns':memory,'usage_total':total,'usage_limit':1000,'usage_offset':offset,'usage_next_offset':offset+1000 if total>offset+1000 else None,'usage_truncated':total>offset+1000,'platform':p.platform,'user_id':user,'links':repo.query("SELECT telegram_id,discord_id,share_personal,share_favorites,share_preferences FROM azella_account_links WHERE (%s='telegram' AND telegram_id=%s) OR (%s='discord' AND discord_id=%s)",(p.platform,user,p.platform,user)),'grants':repo.query('SELECT platform,scope,enabled,daily_requests,daily_tokens,expires_at FROM azella_ai_grants WHERE platform=%s AND user_id=%s',(p.platform,user)),'usage':repo.query('SELECT day,scope,status,actual_tokens,input_tokens,output_tokens,estimated_cost FROM azella_ai_requests WHERE platform=%s AND user_id=%s ORDER BY created_at DESC,request_id DESC LIMIT 1000 OFFSET %s',(p.platform,user,offset)),'memory':repo.query('SELECT scope,channel_id,enabled,max_turns,retention_days FROM azella_conversations WHERE platform=%s AND user_id=%s',(p.platform,user)),'retention':'Public content, immutable delivery evidence and pseudonymous abuse/budget totals are retained separately.'}


def erase(repo,p,data):
    user=external_id(data.get('user_id'))
    if data.get('confirmation')!='DELETE MY PLATFORM DATA':raise ValueError('Exact deletion confirmation required')
    # Preserve current-day quota identity via a nonreversible keyed pseudonym.
    secret=os.getenv('AZELLA_PRIVACY_KEY','')
    if secret and len(secret)<32:raise PermissionError('Privacy pseudonym key must be configured')
    pseudonym='deleted:'+hmac.new(secret.encode(),(p.platform+':'+user).encode(),hashlib.sha256).hexdigest()
    field={'telegram':'telegram_id','discord':'discord_id'}[p.platform]
    with repo.connection() as db:
        db.execute('SELECT * FROM azella_ai_policy WHERE singleton FOR UPDATE')
        if not secret and db.execute('SELECT 1 FROM azella_ai_requests WHERE platform=%s AND user_id=%s LIMIT 1',(p.platform,user)).fetchone():raise PermissionError('Privacy pseudonym key must be configured')
        db.execute("DELETE FROM azella_account_links WHERE (%s='telegram' AND telegram_id=%s) OR (%s='discord' AND discord_id=%s)",(p.platform,user,p.platform,user))
        db.execute('DELETE FROM azella_link_challenges WHERE platform=%s AND user_id=%s',(p.platform,user))
        # Lock context rows before removal, fencing saves racing with deletion.
        db.execute('SELECT 1 FROM azella_conversations WHERE platform=%s AND user_id=%s FOR UPDATE',(p.platform,user))
        for table in ('azella_ai_grants','azella_core_members','azella_core_capabilities','azella_conversations','azella_conversation_turns'):
            db.execute(sql.SQL('DELETE FROM {} WHERE platform=%s AND user_id=%s').format(sql.Identifier(table)),(p.platform,user))
        db.execute('UPDATE azella_ai_requests SET user_id=%s WHERE platform=%s AND user_id=%s',(pseudonym,p.platform,user))
        repo.audit(db,None,'core.platform_data_erased',{'platform':p.platform,'retained':'pseudonymous budget totals and publication evidence'})
    return {'deleted':True,'retained':'Pseudonymous quota totals and public publication evidence. Access must be granted again by the owner.'}


def consent(repo,p,data):
    if p.platform!='telegram':raise PermissionError('Consent must be given by the verified Telegram account')
    user=external_id(data.get('user_id'));flags=[data.get(k,False) for k in ('share_personal','share_favorites','share_preferences')]
    if any(type(x) is not bool for x in flags):raise ValueError('Explicit boolean consent required')
    with repo.connection() as db:
        row=db.execute('UPDATE azella_account_links SET share_personal=%s,share_favorites=%s,share_preferences=%s WHERE telegram_id=%s RETURNING discord_id',(*flags,user)).fetchone()
        if not row:raise PermissionError('Verified link required')
    return {'saved':True,'sharing':dict(zip(('personal','favorites','preferences'),flags))}
