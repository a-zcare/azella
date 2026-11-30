"""Library metadata, authorized smart collections and private user progress.

The existing selectors remain the authority. Collection membership/discovery
never grants access to a source library, and canonical records are never copied.
"""
import json
import uuid
from datetime import datetime,timezone
from azella import modules
from azella.studio.accounts import allows
from azella.studio.domain import text,strings
from azella.studio.library_transfers import resolve_library,public_selector,accessible_libraries,read_source
from azella.studio.smart_filters import validate


def key(library):
    return 'personal:'+str(library['owner']) if library['kind']=='personal' else 'group:'+str(library['group_id']) if library['kind']=='group' else 'global'


def identity(library):return str(uuid.uuid5(uuid.NAMESPACE_URL,'azella-library:'+key(library)))


def resolve(root,user,selector,write=False):
    return resolve_library(root,user,selector,write=write)


def statistics(repo,root,user,library):
    """Counts and managed image bytes within this already authorized source only."""
    from azella.studio.library_transfers import sqlite_library
    from azella_core.catalog_storage import reading
    if library['kind']=='global':
        visible="i.trashed_at IS NULL AND NOT i.archived"
        if library.get('reviewed_only'):visible+=" AND i.lifecycle IN ('approved','published')"
        count=repo.query('SELECT count(*) AS n FROM studio_items i WHERE '+visible)[0]['n']
        size=repo.query("SELECT coalesce(sum(size),0) AS n FROM studio_media m WHERE m.mime IN ('image/jpeg','image/png','image/webp') AND EXISTS(SELECT 1 FROM studio_item_media im JOIN studio_items i ON i.id=im.item_id WHERE im.media_id=m.id AND "+visible+")")[0]['n']
    else:
        path=sqlite_library(root,library)
        if not path.is_file():return {'records':0,'managed_image_bytes':0}
        with reading(path) as db:
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            where="deleted_at IS NULL AND state<>'archived'" if library['kind']=='personal' else "json_extract(payload,'$._studio_group_trashed_at') IS NULL AND coalesce(json_extract(payload,'$._studio_archived'),0)!=1"
            count=db.execute('SELECT count(*) FROM items WHERE '+where).fetchone()[0]
            if library['kind']=='personal':size=db.execute('SELECT coalesce(sum(bytes),0) FROM private_media').fetchone()[0] if 'private_media' in tables else 0
            else:size=db.execute('SELECT coalesce(sum(length(content)),0) FROM library_transfer_images').fetchone()[0] if 'library_transfer_images' in tables else 0
    return {'records':count,'managed_image_bytes':int(size)}


def profiles(repo,root,user):
    result=[]
    for selector in accessible_libraries(root,user):
        library=resolve(root,user,selector);k=key(library)
        rows=repo.query('SELECT * FROM studio_library_profiles WHERE library_key=%s',(k,))
        profile=rows[0] if rows else dict(id=identity(library),name={'personal':'Личная библиотека','group':'Библиотека группы','global':'Общая библиотека'}[library['kind']],description='',visibility='private' if library['kind']=='personal' else 'shared',categories=[],revision=0,owner_id=user['id'] if library['kind']=='personal' else None)
        profile['library']=public_selector(library)
        profile['statistics']=statistics(repo,root,user,library)
        profile['can_edit']=library['kind']=='personal' or library['kind']=='group' or allows(user,'library')
        result.append(profile)
    return result


def profile_save(repo,root,user,data):
    library=resolve(root,user,data.get('library'),write=True);k=key(library)
    allowed={'library','revision','name','description','visibility','categories','cover_media_id'}
    if set(data)-allowed:raise ValueError('Unsupported profile field')
    visibility=data.get('visibility','private')
    if visibility not in ('private','shared','discoverable'):raise ValueError('Invalid visibility')
    if library['kind']=='personal' and visibility!='private':raise ValueError('Personal libraries stay private; copy selected records to an authorized shared library')
    types=data.get('categories',[])
    if not isinstance(types,list) or len(types)>100 or any(not isinstance(v,str) for v in types):raise ValueError('Invalid categories')
    known={r['name'] for r in repo.query('SELECT name FROM studio_types')}
    if set(types)-known:raise ValueError('Unknown category')
    description=data.get('description','')
    if not isinstance(description,str) or len(description)>2000 or '\x00' in description:raise ValueError('Description up to 2000 characters')
    cover=data.get('cover_media_id')
    if cover is not None:
        if library['kind']!='global' or type(cover) is not int:raise ValueError('Profile covers must belong to the shared managed image library')
        from azella.studio.visibility import MEDIA_VISIBLE
        if not repo.query('SELECT 1 FROM studio_media m WHERE m.id=%s AND '+MEDIA_VISIBLE,(cover,)):raise ValueError('Cover unavailable')
    with repo.connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(%s)',(int(uuid.UUID(identity(library)).hex[:15],16),))
        old=db.execute('SELECT * FROM studio_library_profiles WHERE library_key=%s FOR UPDATE',(k,)).fetchone()
        if data.get('revision')!=(old['revision'] if old else 0):raise ValueError('Library profile changed')
        db.execute('''INSERT INTO studio_library_profiles(id,library_key,selector,owner_id,name,description,visibility,categories,cover_media_id)
          VALUES(%s,%s,%s::jsonb,%s,%s,%s,%s,%s::jsonb,%s)
          ON CONFLICT(library_key) DO UPDATE SET name=excluded.name,description=excluded.description,visibility=excluded.visibility,
          categories=excluded.categories,cover_media_id=excluded.cover_media_id,revision=studio_library_profiles.revision+1,updated_at=now()''',
          (identity(library),k,json.dumps(public_selector(library)),user['id'],text(data.get('name'),100),description,visibility,json.dumps(types),cover))
        repo.audit(db,user['id'],'library.profile_saved',{'library':identity(library),'before':{k:old[k] for k in ('name','description','visibility','categories','revision')} if old else None,'revision':(old['revision'] if old else 0)+1})
    return {'id':identity(library)}


def collection_access(repo,root,user,ident,write=False,owner=False):
    if not modules.enabled('collections',root):raise PermissionError('Collections disabled')
    rows=repo.query('SELECT c.*,m.role AS member_role FROM studio_collections c LEFT JOIN studio_collection_members m ON m.collection_id=c.id AND m.user_id=%s WHERE c.id=%s',(user['id'],int(ident)))
    if not rows:raise PermissionError('Collection unavailable')
    row=rows[0];mine=row['user_id']==user['id']
    if owner and not mine or write and not (mine or row['member_role']=='editor') or not write and not (mine or row['member_role'] or row['visibility']=='discoverable'):
        raise PermissionError('Collection unavailable')
    library=resolve(root,user,row['library'])
    if key(library)!=row['library_key']:raise PermissionError('Collection source library unavailable')
    return row,library


def collections(repo,root,user):
    if not modules.enabled('collections',root):raise PermissionError('Collections disabled')
    candidates=repo.query("SELECT DISTINCT c.id FROM studio_collections c LEFT JOIN studio_collection_members m ON m.collection_id=c.id WHERE c.user_id=%s OR m.user_id=%s OR c.visibility='discoverable' ORDER BY c.id DESC LIMIT 300",(user['id'],user['id']))
    visible=[]
    for entry in candidates:
        try:row,library=collection_access(repo,root,user,entry['id'])
        except (PermissionError,ValueError):continue
        row.pop('library_key',None);row['editable']=row['user_id']==user['id'] or row['member_role']=='editor';visible.append(row)
    ids={r['id'] for r in visible}
    for row in visible:
        if row['parent_id'] not in ids:row['parent_id']=None
    return visible


def configure_collection(repo,root,user,data):
    if not modules.enabled('collections',root):raise PermissionError('Collections disabled')
    ident=data.get('id');old=None
    if ident:old,library=collection_access(repo,root,user,ident,owner=True)
    else:library=resolve(root,user,data.get('library'))
    mode=data.get('mode','manual');visibility=data.get('visibility','private')
    if mode not in ('manual','smart') or visibility not in ('private','shared','discoverable'):raise ValueError('Invalid collection mode or visibility')
    filters=validate(data.get('filters',{}));sort=data.get('sort','title')
    if sort not in ('title','newest'):raise ValueError('Invalid sort')
    description=data.get('description','')
    if not isinstance(description,str) or len(description)>2000 or '\x00' in description:raise ValueError('Description up to 2000 characters')
    parent=data.get('parent_id')
    with repo.connection() as db:
        # Serialize hierarchy changes to prevent concurrent cycle creation.
        db.execute('SELECT pg_advisory_xact_lock(1891700222)')
        if parent is not None:
            visited={int(ident)} if ident else set();cursor=parent
            for _ in range(9):
                if cursor in visited:raise ValueError('Collection cycle')
                visited.add(cursor);p,pl=collection_access(repo,root,user,cursor,owner=True)
                if key(pl)!=key(library):raise ValueError('Parent must use the same library')
                cursor=p['parent_id']
                if cursor is None:break
            else:raise ValueError('Collection nesting: at most eight levels')
        if old:
            current=db.execute('SELECT revision FROM studio_collections WHERE id=%s FOR UPDATE',(ident,)).fetchone()
            if current['revision']!=data.get('revision'):raise ValueError('Collection changed')
            db.execute('UPDATE studio_collections SET name=%s,description=%s,mode=%s,filters=%s::jsonb,sort=%s,visibility=%s,parent_id=%s,revision=revision+1,updated_at=now() WHERE id=%s',(text(data.get('name'),100),description,mode,json.dumps(filters),sort,visibility,parent,ident))
        else:
            ident=db.execute('INSERT INTO studio_collections(user_id,name,description,library,library_key,mode,filters,sort,visibility,parent_id) VALUES(%s,%s,%s,%s::jsonb,%s,%s,%s::jsonb,%s,%s,%s) RETURNING id',(user['id'],text(data.get('name'),100),description,json.dumps(public_selector(library)),key(library),mode,json.dumps(filters),sort,visibility,parent)).fetchone()['id']
        repo.audit(db,user['id'],'collection.configured',{'id':ident,'mode':mode,'visibility':visibility})
    return {'id':ident}


def membership(repo,root,user,ident,data):
    row,library=collection_access(repo,root,user,ident,owner=True)
    member=data.get('user_id');role=data.get('role')
    if type(member) is not int or member==user['id'] or role not in ('viewer','editor',None):raise ValueError('Invalid member or role')
    with repo.connection() as db:
        if not db.execute('SELECT 1 FROM studio_users WHERE id=%s AND enabled',(member,)).fetchone():raise ValueError('Member unavailable')
        db.execute('DELETE FROM studio_collection_members WHERE collection_id=%s AND user_id=%s',(row['id'],member))
        if role:db.execute('INSERT INTO studio_collection_members VALUES(%s,%s,%s)',(row['id'],member,role))
        db.execute('UPDATE studio_collections SET revision=revision+1,updated_at=now() WHERE id=%s',(row['id'],))
        repo.audit(db,user['id'],'collection.membership',{'id':row['id'],'user_id':member,'role':role})
    return {'ok':True}


def add_records(repo,root,user,ident,data):
    row,library=collection_access(repo,root,user,ident,write=True)
    if row['mode']!='manual':raise ValueError('Smart collection membership is derived from its query')
    ids=data.get('ids')
    if not isinstance(ids,list) or not 1<=len(ids)<=100 or any(type(i) is not int or i<=0 for i in ids):raise ValueError('Select 1..100 records')
    operation=data.get('operation')
    if operation not in ('add','remove','order'):raise ValueError('Invalid collection operation')
    for ident in ids:read_source(repo,root,library,ident)
    with repo.connection() as db:
        current=db.execute('SELECT revision FROM studio_collections WHERE id=%s FOR UPDATE',(row['id'],)).fetchone()
        if current['revision']!=data.get('revision'):raise ValueError('Collection changed')
        table='studio_collection_items' if library['kind']=='global' else 'studio_collection_refs'
        if operation=='add' and db.execute('SELECT count(*) AS n FROM '+table+' WHERE collection_id=%s',(row['id'],)).fetchone()['n']+len(set(ids))>1000:raise ValueError('Collection: at most 1000 references')
        col='item_id' if library['kind']=='global' else 'record_id'
        for position,ident in enumerate(dict.fromkeys(ids)):
            if operation=='remove':db.execute('DELETE FROM '+table+' WHERE collection_id=%s AND '+col+'=%s',(row['id'],ident))
            elif operation=='order':
                if 'pinned' in data:db.execute('UPDATE '+table+' SET position=%s,pinned=%s WHERE collection_id=%s AND '+col+'=%s',(position,data.get('pinned') is True,row['id'],ident))
                else:db.execute('UPDATE '+table+' SET position=%s WHERE collection_id=%s AND '+col+'=%s',(position,row['id'],ident))
            elif library['kind']=='global':db.execute('INSERT INTO studio_collection_items(collection_id,item_id) VALUES(%s,%s) ON CONFLICT DO NOTHING',(row['id'],ident))
            else:db.execute('INSERT INTO studio_collection_refs(collection_id,library_key,record_id) VALUES(%s,%s,%s) ON CONFLICT DO NOTHING',(row['id'],key(library),ident))
        db.execute('UPDATE studio_collections SET revision=revision+1,updated_at=now() WHERE id=%s',(row['id'],))
        repo.audit(db,user['id'],'collection.records_'+operation,{'collection':row['id'],'count':len(ids)})
    return {'ok':True}


def collection_records(repo,root,user,ident,offset=0,limit=60):
    from azella.studio.unified_search import search
    row,library=collection_access(repo,root,user,ident)
    offset=int(offset);limit=int(limit)
    if not 0<=offset<=1000 or not 1<=limit<=100:raise ValueError('Invalid page')
    if row['mode']=='smart':return search(repo,root,user,libraries=[public_selector(library)],filters=row['filters'],sort=row['sort'],offset=offset,limit=limit)
    table='studio_collection_items' if library['kind']=='global' else 'studio_collection_refs'
    col='item_id' if library['kind']=='global' else 'record_id'
    ids=repo.query('SELECT '+col+' AS id,position,pinned FROM '+table+' WHERE collection_id=%s ORDER BY pinned DESC,position,'+col+' LIMIT 1001',(row['id'],))
    if len(ids)>1000:raise ValueError('Collection exceeds the bounded 1000-reference limit')
    if not ids:return {'rows':[],'total':0,'offset':offset,'limit':limit,'has_more':False}
    result=search(repo,root,user,libraries=[public_selector(library)],record_ids=[r['id'] for r in ids],offset=offset,limit=limit)
    pins={r['id']:r['pinned'] for r in ids}
    for entry in result['rows']:entry['pinned']=pins.get(entry['id'],False)
    return result


def personal(repo,root,user,selector,ident,data=None):
    library=resolve(root,user,selector);read_source(repo,root,library,int(ident))
    telegram=user.get('telegram_id')
    if type(telegram) is not int or telegram<=0:raise PermissionError('Link Telegram before saving private progress')
    if not modules.enabled('personal',root,library.get('group_id',0)):raise PermissionError('Personal module disabled')
    k=key(library)
    if data is None:
        rows=repo.query('SELECT document,revision,viewed_at,updated_at FROM studio_record_personal WHERE telegram_id=%s AND library_key=%s AND record_id=%s',(telegram,k,int(ident)))
        return rows[0] if rows else {'document':{},'revision':0}
    if set(data)-{'revision','status','rating','progress','notes','tags','viewed'}:raise ValueError('Invalid personal field')
    document={k:v for k,v in data.items() if k not in ('revision','viewed')}
    if 'status' in document and document['status'] not in ('planned','in_progress','completed','skipped','want_to_visit','visited','watchlist','reading_list','cooking_plan'):raise ValueError('Invalid progress status')
    for field,maximum in (('rating',10),('progress',100)):
        value=document.get(field)
        if value is not None and (type(value) not in (int,float) or not 0<=value<=maximum):raise ValueError('Invalid '+field)
    if 'notes' in document and (not isinstance(document['notes'],str) or len(document['notes'])>10000 or '\x00' in document['notes']):raise ValueError('Notes up to 10000 characters')
    if 'tags' in document:document['tags']=strings(document['tags'])
    with repo.connection() as db:
        # Per-owner key serializes first insert and optimistic updates without cross-user locks.
        db.execute('SELECT pg_advisory_xact_lock(%s)',(telegram,))
        old=db.execute('SELECT * FROM studio_record_personal WHERE telegram_id=%s AND library_key=%s AND record_id=%s FOR UPDATE',(telegram,k,int(ident))).fetchone()
        if not old and db.execute('SELECT count(*) AS n FROM studio_record_personal WHERE telegram_id=%s',(telegram,)).fetchone()['n']>=5000:raise ValueError('Personal metadata safety limit: 5000 records')
        if data.get('revision')!=(old['revision'] if old else 0):raise ValueError('Personal progress changed')
        merged=dict(old['document'] if old else {},**document)
        db.execute('''INSERT INTO studio_record_personal(telegram_id,library_key,record_id,document,viewed_at)
          VALUES(%s,%s,%s,%s::jsonb,CASE WHEN %s THEN now() ELSE NULL END)
          ON CONFLICT(telegram_id,library_key,record_id) DO UPDATE SET document=excluded.document,revision=studio_record_personal.revision+1,
          viewed_at=CASE WHEN %s THEN now() ELSE studio_record_personal.viewed_at END,updated_at=now()''',(telegram,k,int(ident),json.dumps(merged),data.get('viewed') is True,data.get('viewed') is True))
        # Audit only event/identity, never note text or ratings.
        repo.audit(db,user['id'],'personal.progress_saved',{'library':identity(library),'record_id':int(ident)})
    return {'ok':True}
