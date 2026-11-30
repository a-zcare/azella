"""Core policies. All identifiers originate from an authenticated platform adapter.

No username matching, external URL fetching, copied catalog, or implicit grants.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import uuid

VISIBLE="trashed_at IS NULL AND NOT archived AND lifecycle IN ('approved','published')"
PUBLIC_FIELDS={'author','authors','year','genre','genres','country','city','address','ingredients','steps','instructions','preparation','servings','duration','cooking_time','equipment','original_title','isbn','director','seasons','episodes'}

def external_id(value):
    if not isinstance(value,str) or not re.fullmatch(r'[1-9][0-9]{0,19}',value):raise ValueError('Invalid platform identity')
    return value

def guild_access(repo,guild,*,library=False):
    rows=repo.query('SELECT * FROM azella_guilds WHERE id=%s',(external_id(guild),))
    if not rows or rows[0]['state']!='approved' or library and not rows[0]['library_enabled']:
        raise PermissionError('Guild approval and explicit library access required')
    return rows[0]

def scope_access(repo,principal,data,command=None,library=False):
    external_id(data.get('user_id'))
    # Personal/DM catalog access has no implicit entitlement.
    if principal.platform!='discord':raise PermissionError('Discord scope required')
    from . import policies
    from azella import modules
    if library and not modules.enabled('library',modules.database()):raise PermissionError('Library module disabled')
    if not data.get('guild_id'):
        policies.role(repo,principal,data)
        policies.capability(repo,principal,data['user_id'],'shared_library')
        policies.subscription(repo,principal,data,command or 'search')
        return {'commands':['search','random','library'],'ai_library_tools':False}
    g=guild_access(repo,data['guild_id'],library=library)
    policies.role(repo,principal,data,g)
    policies.subscription(repo,principal,data,command or 'search',required=g.get('subscription_required',False))
    if command and command not in g['commands']:raise PermissionError('Command disabled')
    return g

def discover(repo,data):
    guild=external_id(data.get('guild_id'));name=data.get('name','')
    if not isinstance(name,str) or len(name)>100:raise ValueError('Guild name up to 100 characters')
    with repo.connection() as db:
        # Rejoins must not override suspension, rejection or owner choices.
        db.execute('SELECT pg_advisory_xact_lock(1891700028)')
        exists=db.execute('SELECT 1 FROM azella_guilds WHERE id=%s',(guild,)).fetchone()
        if not exists and db.execute("SELECT count(*) AS n FROM azella_guilds WHERE state='pending'").fetchone()['n']>=1000:raise BlockingIOError('Guild discovery admission queue full')
        row=db.execute('INSERT INTO azella_guilds(id,name) VALUES(%s,%s) ON CONFLICT(id) DO UPDATE SET name=excluded.name RETURNING id,state',(guild,name)).fetchone()
    return row

def record(repo,ident):
    row=repo.item(int(ident),reviewed_only=True)
    if not row:raise LookupError('Record unavailable')
    tags=repo.query('SELECT t.name FROM studio_tags t JOIN studio_item_tags it ON it.tag_id=t.id WHERE it.item_id=%s ORDER BY t.name',(row['id'],))
    media=repo.query("SELECT m.id,m.attribution,m.license FROM studio_item_media im JOIN studio_media m ON m.id=im.media_id WHERE im.item_id=%s AND m.mime IN ('image/jpeg','image/png','image/webp') ORDER BY (m.id=%s) DESC,m.id LIMIT 1",(row['id'],row.get('primary_media_id')))
    from azella.studio.domain import TYPES
    allowed=PUBLIC_FIELDS|set(TYPES.get(row['kind'],[]))-{'photos'}
    result=dict(id=row['id'],stable_id=str(uuid.uuid5(uuid.NAMESPACE_URL,'azella:global:'+str(row['id']))),revision=row['revision'],category=row['kind'],title=row['title'],description=row['description'],metadata={k:v for k,v in row['attributes'].items() if k in allowed},tags=[r['name'] for r in tags],has_image=bool(media))
    if media:
        for key in ('attribution','license'):
            if media[0][key]:result['metadata']['image_'+key]=media[0][key]
    return result

def library(repo,data,mode='search'):
    limit=data.get('limit',10);offset=data.get('offset',0)
    if type(limit) is not int or not 1<=limit<=25 or type(offset) is not int or not 0<=offset<=1000:raise ValueError('Invalid page')
    query=data.get('query','');kind=data.get('category','');tag=data.get('tag','')
    if any(not isinstance(v,str) or len(v)>200 for v in (query,kind,tag)):raise ValueError('Invalid filter')
    if mode=='record':return record(repo,data['id'])
    rows=repo.items(query=query,kind=kind,tags=[tag] if tag else [],limit=1 if mode=='random' else limit,offset=offset,random=mode=='random',reviewed_only=True)
    # Existing Repository.items returns an item list, not a copied library.
    return {'records':[record(repo,row['id']) for row in rows]}

def media(repo,ident):
    record(repo,ident) # current lifecycle check precedes every media response
    rows=repo.query("SELECT m.* FROM studio_item_media im JOIN studio_media m ON m.id=im.media_id JOIN studio_items i ON i.id=im.item_id WHERE i.id=%s AND m.mime IN ('image/jpeg','image/png','image/webp') ORDER BY (m.id=i.primary_media_id) DESC,m.id LIMIT 1",(int(ident),))
    if not rows:raise LookupError('Image unavailable')
    value=rows[0];digest=value['digest']
    if not re.fullmatch('[a-f0-9]{64}',digest):raise LookupError('Image unavailable')
    root=Path(os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'));path=root/digest
    if any(parent.is_symlink() for parent in path.parents) or path.is_symlink() or not path.is_file() or path.stat().st_size>10*1024*1024:raise LookupError('Image unavailable')
    content=path.read_bytes()
    if hashlib.sha256(content).hexdigest()!=digest:raise LookupError('Image integrity failure')
    return content,value['mime']

def link_start(repo,p,data):
    user=external_id(data.get('user_id'));token=secrets.token_urlsafe(32)
    with repo.connection() as db:
        db.execute('DELETE FROM azella_link_challenges WHERE expires_at<now() OR (platform=%s AND user_id=%s)',(p.platform,user))
        db.execute('INSERT INTO azella_link_challenges(digest,platform,user_id) VALUES(%s,%s,%s)',(hashlib.sha256(token.encode()).hexdigest(),p.platform,user))
    return {'code':token,'expires_in':300,'instruction':'Confirm in a private interaction with your other platform account'}

def link_complete(repo,p,data):
    user=external_id(data.get('user_id'));code=data.get('code','')
    if not isinstance(code,str) or len(code)>100:raise ValueError('Invalid link code')
    with repo.connection() as db:
        row=db.execute('DELETE FROM azella_link_challenges WHERE digest=%s AND platform<>%s AND expires_at>now() RETURNING *',(hashlib.sha256(code.encode()).hexdigest(),p.platform)).fetchone()
        if not row:raise PermissionError('Link unavailable')
        ids={p.platform:user,row['platform']:row['user_id']}
        db.execute('INSERT INTO azella_account_links(telegram_id,discord_id) VALUES(%s,%s)',(ids['telegram'],ids['discord']))
        repo.audit(db,None,'core.identity_linked',{'platform':p.platform})
    return {'linked':True,'permissions_shared':False}

def unlink(repo,p,data):
    user=external_id(data.get('user_id'))
    field={'telegram':'telegram_id','discord':'discord_id'}[p.platform]
    with repo.connection() as db:
        db.execute("DELETE FROM azella_account_links WHERE (%s='telegram' AND telegram_id=%s) OR (%s='discord' AND discord_id=%s)",(p.platform,user,p.platform,user))
        repo.audit(db,None,'core.identity_unlinked',{'platform':p.platform})
    return {'linked':False}

def publication_record(repo,ident):
    """Platform-independent approval/image portion of the current publication contract."""
    from azella.catalog_publishing import check_primary_file
    item=repo.item(int(ident),reviewed_only=True)
    if not item or item['review_revision']!=item['revision']:raise ValueError('Current revision requires approval')
    images=repo.query('SELECT m.* FROM studio_media m JOIN studio_item_media im ON im.media_id=m.id WHERE im.item_id=%s AND m.id=%s',(item['id'],item.get('primary_media_id')))
    if not images:raise ValueError('Select an attached managed primary image')
    check_primary_file(images[0])
    result=record(repo,ident);result['image_digest']=images[0]['digest']
    return result


def write_record(repo,p,data):
    from .policies import capability
    from azella.studio.accounts import allows
    user=external_id(data.get('user_id'));grant=capability(repo,p,user,'library_write')
    actors=repo.query('SELECT * FROM studio_users WHERE id=%s AND enabled',(grant['studio_user_id'],))
    if not actors or not allows(actors[0],'library'):raise PermissionError('Current editorial capability required')
    from azella import modules
    from azella.studio.library_transfers import resolve_library
    resolve_library(modules.database(),actors[0],{'kind':'global'},write=True)
    item=data.get('item')
    if not isinstance(item,dict) or set(item)-{'kind','title','description','attributes','tags','sources','duplicate_decision','duplicate_reason'}:raise ValueError('Invalid editorial item')
    if data.get('id'):
        repo.update(int(data['id']),item,int(data['revision']),actors[0]['id'])
        return {'id':int(data['id']),'revision':repo.item(int(data['id']))['revision'],'state':'draft'}
    return repo.create_reviewed(item,actors[0]['id'])


def linked_user(repo,p,data,flag):
    if p.platform!='discord' or data.get('guild_id'):raise PermissionError('Linked private data is DM-only')
    user=external_id(data.get('user_id'))
    if flag not in ('share_personal','share_favorites','share_preferences'):raise ValueError('Invalid consent')
    rows=repo.query("SELECT telegram_id FROM azella_account_links WHERE discord_id=%s AND CASE %s WHEN 'share_personal' THEN share_personal WHEN 'share_favorites' THEN share_favorites WHEN 'share_preferences' THEN share_preferences ELSE false END",(user,flag))
    if not rows:raise PermissionError('Verified link and explicit sharing consent required')
    # A link supplies identity only; existing Telegram library policy still runs.
    return {'id':None,'role':'viewer','telegram_id':int(rows[0]['telegram_id']),'capabilities':{},'group_scopes':[]}


def private_library(repo,p,data,mode='search'):
    from azella import modules
    from azella.studio.library_transfers import resolve_library,read_source,source_images
    from azella.personal_libraries import PersonalLibrary
    from .policies import subscription,role
    role(repo,p,data);subscription(repo,p,data,'search')
    user=linked_user(repo,p,data,'share_personal');root=modules.database()
    selected=resolve_library(root,user,{'kind':'personal'})
    if mode=='image':
        row=read_source(repo,root,selected,int(data['id']))
        images=source_images(root,selected,dict(row,media=row['media'][:1]))
        if not images:raise LookupError('Image unavailable')
        return images[0]['content'],'image/webp'
    if mode=='record':rows=[read_source(repo,root,selected,int(data['id']))]
    else:
        limit=data.get('limit',10);query=data.get('query','')
        if type(limit) is not int or not 1<=limit<=25 or not isinstance(query,str) or len(query)>200:raise ValueError('Invalid private search')
        library=PersonalLibrary(root,user['telegram_id'])
        if not library.path.is_file():return {'records':[]}
        found=library.list(query=query,category=data.get('category',''),limit=limit)
        rows=[read_source(repo,root,selected,r['id']) for r in found['rows']]
    result=[]
    for r in rows:
        value=r['payload'];result.append(dict(id=r['id'],stable_id=str(uuid.uuid5(uuid.NAMESPACE_URL,'azella:personal:'+str(user['telegram_id'])+':'+str(r['id']))),revision=r['revision'],category=r['category'],title=value['title'],description=value.get('description',''),metadata={k:v for k,v in value.items() if k in PUBLIC_FIELDS},tags=value.get('tags',[]),has_image=bool(r['media']),scope='personal'))
    return result[0] if mode=='record' else {'records':result}


def favorites(repo,p,data):
    from azella import modules
    from azella.studio import library2
    user=linked_user(repo,p,data,'share_favorites')
    # Favorite metadata belongs to the existing Telegram record-personal store.
    # Shared-library access must independently be explicitly granted to this DM.
    from .policies import capability
    from .policies import role,subscription
    role(repo,p,data);subscription(repo,p,data,'search')
    capability(repo,p,data['user_id'],'shared_library')
    ident=int(data.get('id',0));changes=data.get('personal')
    if changes is not None and (not isinstance(changes,dict) or set(changes)-{'revision','status','rating','progress','tags','viewed'}):raise ValueError('Only approved favorite/progress fields may be shared')
    # Existing Telegram favorites remain the authority; explicit set semantics
    # avoid toggling twice after a transport retry. No new content copies.
    from azella_core.catalog_storage import reading,transaction
    from azella.studio.library_transfers import resolve_library
    resolve_library(modules.database(),user,{'kind':'global'})
    record(repo,ident)
    with reading(modules.database()) as db:
        legacy=db.execute("SELECT id FROM items WHERE json_extract(payload,'$._studio_id')=? LIMIT 1",(ident,)).fetchone()
        favorite=bool(legacy and db.execute('SELECT 1 FROM favorites WHERE user_id=? AND item_id=?',(user['telegram_id'],legacy['id'])).fetchone())
    if 'favorite' in data:
        if type(data['favorite']) is not bool:raise ValueError('Explicit favorite state required')
        if not legacy:raise ValueError('Wait for the existing catalog synchronization before sharing this favorite')
        with transaction(modules.database()) as db:
            if data['favorite']:db.execute('INSERT INTO favorites(user_id,item_id) VALUES(?,?) ON CONFLICT DO NOTHING',(user['telegram_id'],legacy['id']))
            else:db.execute('DELETE FROM favorites WHERE user_id=? AND item_id=?',(user['telegram_id'],legacy['id']))
        return {'favorite':data['favorite']}
    if changes is None:
        result=library2.personal(repo,modules.database(),user,{'kind':'global'},ident)
        result['document']={k:v for k,v in result['document'].items() if k in ('status','rating','progress','tags')}
        return dict(result,favorite=favorite)
    # The existing audit needs a verified Studio actor for writes.
    accounts=repo.query('SELECT id FROM studio_users WHERE telegram_id=%s AND enabled',(user['telegram_id'],))
    if not accounts:raise PermissionError('Verified Studio account required')
    user['id']=accounts[0]['id']
    return library2.personal(repo,modules.database(),user,{'kind':'global'},ident,changes)


def preferences(repo,p,data):
    from azella import modules
    from azella.companion_storage import CompanionStore
    user=linked_user(repo,p,data,'share_preferences')
    value=CompanionStore(modules.database()).preferences(user['telegram_id'],user['telegram_id'])
    return {k:value[k] for k in ('sarcasm','flirt','language','ai_language')}
