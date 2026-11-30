"""One preview/apply boundary for existing Telegram and Discord delivery ledgers."""
from contextlib import contextmanager
import json
import secrets
from azella.studio.repository import Repository
from . import delivery

class TransactionRepository(Repository):
    def __init__(self,source,db):self.__dict__.update(source.__dict__);self._db=db
    @contextmanager
    def connection(self):yield self._db


def preview(repo,user,data):
    from .studio import owner
    from azella import catalog_publishing as telegram
    owner(repo,user);platforms=data.get('platforms',[])
    if not isinstance(platforms,list) or not platforms or set(platforms)-{'telegram','discord'}:raise ValueError('Select platforms explicitly')
    result={'platforms':platforms}
    if 'telegram' in platforms:
        plan=telegram.preview(repo,user['id'],'test',item_id=int(data['item_id']))
        result['telegram']={'token':plan['token'],'preview':telegram.item_preview(repo,user['id'],int(data['item_id']))}
    if 'discord' in platforms:
        plan=delivery.preview(repo,user,data);token=secrets.token_urlsafe(32)
        with repo.connection() as db:db.execute("INSERT INTO studio_catalog_publish_previews(token,actor_id,rows,mode) VALUES(%s,%s,%s::jsonb,'discord-v1')",(token,user['id'],json.dumps(plan)))
        result['discord']={**plan,'token':token}
    return result


def enqueue(repo,user,data):
    from .studio import owner
    from azella import catalog_publishing as telegram
    owner(repo,user)
    if data.get('confirmation')!='QUEUE_SELECTED_PLATFORMS':raise ValueError('Confirm the selected platforms')
    platforms=data.get('platforms',[])
    if not isinstance(platforms,list) or not platforms or set(platforms)-{'telegram','discord'}:raise ValueError('Select platforms explicitly')
    with repo.connection() as db:
        bound=TransactionRepository(repo,db);result={}
        if 'discord' in platforms:
            row=db.execute("SELECT * FROM studio_catalog_publish_previews WHERE token=%s AND actor_id=%s AND mode='discord-v1' AND expires_at>now() FOR UPDATE",(data.get('discord_token'),user['id'])).fetchone()
            if not row:raise ValueError('Discord preview expired')
            if row['used']:return {'already_applied':True}
            plan=row['rows'];r=plan['record']
            # Include the exact image and card reviewed in the preview.
            current=delivery.preview(bound,user,{'item_id':r['id'],'guild_id':plan['guild_id']})
            if current!=plan:raise ValueError('Discord preview changed; preview again')
            result['discord']=delivery.enqueue(bound,user,{'item_id':r['id'],'revision':r['revision'],'guild_id':plan['guild_id'],'guild_revision':plan['guild_revision'],'channel_id':plan['channel_id'],'confirmation':'QUEUE_DISCORD'})
            db.execute('UPDATE studio_catalog_publish_previews SET used=true WHERE token=%s',(row['token'],))
        if 'telegram' in platforms:result['telegram']=telegram.enqueue(bound,user['id'],data.get('telegram_token'),'PUBLISH')
        return result
