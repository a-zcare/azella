"""Short-lived, one-shot signed private callbacks; current grants remain authority."""
import hashlib
import hmac
import json
import os
import secrets
from azella import modules
from azella.studio.library_transfers import resolve_library,read_source


def signature(nonce,telegram):
    secret=os.getenv('STUDIO_CALLBACK_SECRET') or os.getenv('BOT_TOKEN','')
    if len(secret)<16:raise ValueError('Bot callback signing key unavailable')
    return hmac.new(secret.encode(),f'{nonce}:{telegram}'.encode(),hashlib.sha256).hexdigest()[:20]


def issue(repo,root,user,document):
    if not isinstance(document,dict) or document.get('action') not in ('saved','recommendations','jobs','review','progress','duplicates'):raise ValueError('Unsupported callback action')
    if not user.get('telegram_id'):raise PermissionError('Linked private identity required')
    if document['action'] in ('progress','duplicates'):
        source=resolve_library(root,user,document.get('library'));read_source(repo,root,source,int(document['id']))
        if document['action']=='progress':
            from azella.studio.library2 import personal
            current=personal(repo,root,user,document['library'],int(document['id']))
            document=dict(action='progress',library=document['library'],id=document['id'],revision=current['revision'])
    nonce=secrets.token_urlsafe(12);token='azs:'+nonce+':'+signature(nonce,user['telegram_id'])
    with repo.connection() as db:
        db.execute('DELETE FROM studio_action_tokens WHERE token_hash IN(SELECT token_hash FROM studio_action_tokens WHERE expires_at<now() LIMIT 1000)')
        if db.execute('SELECT count(*) AS n FROM studio_action_tokens WHERE user_id=%s AND expires_at>now()',(user['id'],)).fetchone()['n']>=100:raise ValueError('Too many active buttons; wait five minutes')
        db.execute("INSERT INTO studio_action_tokens(token_hash,user_id,telegram_id,document,expires_at) VALUES(%s,%s,%s,%s::jsonb,now()+interval '5 minutes')",(hashlib.sha256(token.encode()).hexdigest(),user['id'],user['telegram_id'],json.dumps(document)))
    return token


def invoke(repo,root,telegram,chat,token):
    if type(telegram) is not int or telegram<=0 or chat!=telegram:raise PermissionError('Private session required')
    if not isinstance(token,str) or len(token)>64:raise ValueError('Invalid callback')
    parts=token.split(':')
    if len(parts)!=3 or parts[0]!='azs' or not hmac.compare_digest(parts[2],signature(parts[1],telegram)):raise PermissionError('Invalid callback signature')
    if not modules.enabled('collections',root):raise PermissionError('Collections disabled')
    from azella.platform_access import enabled,AccessEngine
    if enabled():
        engine=AccessEngine(root);engine.initialize()
        if not engine.authorize(telegram,'studio_collections',module_override='collections').allowed:raise PermissionError('Command permission revoked')
    with repo.connection() as db:
        token_row=db.execute('SELECT * FROM studio_action_tokens WHERE token_hash=%s AND telegram_id=%s AND expires_at>now() AND NOT used FOR UPDATE',(hashlib.sha256(token.encode()).hexdigest(),telegram)).fetchone()
        if not token_row:raise ValueError('Button expired or already used')
        user=db.execute('SELECT * FROM studio_users WHERE id=%s AND telegram_id=%s AND enabled FOR SHARE',(token_row['user_id'],telegram)).fetchone()
        if not user:raise PermissionError('Linked identity changed')
        db.execute('UPDATE studio_action_tokens SET used=true WHERE token_hash=%s',(token_row['token_hash'],))
        repo.audit(db,user['id'],'bot.signed_action',{'action':token_row['document']['action']})
    data=token_row['document'];action=data['action']
    if action=='saved':
        from azella.studio.unified_search import search
        result=[]
        for saved in repo.query('SELECT name,query FROM studio_saved_searches WHERE user_id=%s ORDER BY name LIMIT 10',(user['id'],)):
            query=dict(saved['query']);query.pop('remember',None);query.update(limit=3,offset=0)
            try:rows=search(repo,root,user,**query)
            except (PermissionError,ValueError):continue
            result.append(dict(name=saved['name'],count=rows['total'],titles=[r['title'][:100] for r in rows['rows']]))
        return result
    if action=='recommendations':
        from azella.studio.platform_completion import recommendations
        return recommendations(repo,root,user,limit=10)
    if action in ('jobs','review'):
        from azella.studio.scoped_enrichment import listing
        jobs=listing(repo,root,user)['jobs']
        return [{k:j[k] for k in ('id','title','status','changes')} for j in jobs[:10]]
    if action=='duplicates':
        from azella.studio.platform_completion import proposals
        source=resolve_library(root,user,data['library']);row=read_source(repo,root,source,int(data['id']))
        return proposals(repo,root,user,dict(tool='duplicates',library=data['library'],id=row['id'],revision=row['revision']))
    if action=='progress':
        from azella.studio.library2 import personal
        return personal(repo,root,user,data['library'],int(data['id']),dict(revision=data['revision'],status='completed',viewed=True))
    raise ValueError('Unsupported action')


async def callback(app,query):
    import asyncio
    from azella.studio.repository import Repository
    from azella.extension_ui import reply
    if not query.message or query.message.chat.type!='private':return await query.answer('Только личный чат',show_alert=True)
    if not os.getenv('STUDIO_DATABASE_URL'):return await query.answer('Studio недоступна',show_alert=True)
    try:
        result=await asyncio.to_thread(invoke,Repository(os.environ['STUDIO_DATABASE_URL']),modules.database(),query.from_user.id,query.message.chat.id,query.data)
        await query.answer('Готово')
        return await reply(query.message,result)
    except (ValueError,PermissionError):return await query.answer('Кнопка устарела или доступ изменён. Открой меню заново.',show_alert=True)
    except Exception:return await query.answer('Не удалось выполнить действие. Попробуй позже.',show_alert=True)
