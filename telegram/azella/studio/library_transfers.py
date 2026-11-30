"""Reviewed cross-catalog transfers with immutable snapshots and destination receipts.

Each endpoint resolves both selectors again. A group entitlement never authorizes
access to the global or another user's personal catalog. No remote media fetches.
"""
import hashlib
import json
import secrets
import time
import os
from contextlib import ExitStack
from pathlib import Path
from azella_core.catalog import encoded
from azella_core.catalog_storage import reading, transaction
from azella.personal_libraries import PersonalLibrary
from azella.studio.accounts import allows, manages_group, can_view_unreviewed


def resolve_library(root, user, selector, *, write=False):
    if not isinstance(selector, dict) or set(selector)-{'kind','group_id'}:
        raise ValueError('Invalid library selector')
    kind=selector.get('kind');group=selector.get('group_id')
    telegram=user.get('telegram_id')
    if kind not in ('personal','group','global') or (kind!='group' and group is not None):
        raise ValueError('Invalid library selector')
    if kind=='personal':
        if type(telegram) is not int or telegram<=0:raise PermissionError('Link Telegram first')
        result={'kind':kind,'owner':telegram}
    elif kind=='global':
        if user['role']=='group_admin' or (write and not allows(user,'library')):raise PermissionError('Global library permission required')
        result={'kind':kind,'reviewed_only':not can_view_unreviewed(user)}
    else:
        if type(group) is not int or group>=0 or not manages_group(user,group):raise PermissionError('Group library permission required')
        from azella.group_workspaces import groups
        from azella.studio.universal_api import primary
        row=next((r for r in groups(root,primary()) if r['scope']==group and r['document'].get('active')),None)
        if row is None:raise PermissionError('Group library unavailable')
        result={'kind':kind,'group_id':group}
    from azella import modules
    if not modules.enabled('library',root,group if kind=='group' else 0):raise PermissionError('Library module disabled')
    from azella.platform_access import enabled, AccessEngine
    if enabled():
        engine=AccessEngine(root);engine.initialize()
        decision=engine.authorize(int(telegram or 0),'studio_add' if write else 'search',group_id=group if kind=='group' else None,module_override='library')
        if not decision.allowed:raise PermissionError('Library access denied: '+decision.reason)
    return result


def public_selector(library):
    return {k:v for k,v in library.items() if k in ('kind','group_id')}


def accessible_libraries(root,user):
    from azella.group_workspaces import groups
    from azella.studio.universal_api import primary
    candidates=[{'kind':'personal'},{'kind':'global'}]+[{'kind':'group','group_id':r['scope']} for r in groups(root,primary())]
    result=[]
    for selector in candidates:
        try:result.append(public_selector(resolve_library(root,user,selector)))
        except (PermissionError,ValueError):pass
    return result


def sqlite_library(root,library):
    if library['kind']=='personal':return PersonalLibrary(root,library['owner']).path
    from azella.group_workspaces import database
    from azella.studio.universal_api import primary
    path=Path(database(root,library['group_id'],primary()))
    if path.is_symlink() or path.parent.is_symlink():raise ValueError('Unsafe group database')
    return path


def digest(value):return hashlib.sha256(encoded(value).encode()).hexdigest()


def read_source(repo,root,library,ident):
    if type(ident) is not int or ident<=0:raise ValueError('Invalid record ID')
    if library['kind']=='global':
        from azella.studio.content_tools import snapshot
        with repo.connection() as db:
            row=snapshot(db,ident)
        if row.get('trashed_at') or row.get('archived') or library.get('reviewed_only') and row.get('lifecycle') not in ('approved','published'):raise ValueError('Record unavailable')
        payload=dict(row.get('attributes') or {},title=row['title'],description=row.get('description',''),tags=row.get('tags',[]),sources=row.get('sources',[]))
        media=repo.query('SELECT m.id,m.digest,m.license,m.attribution,m.source_url FROM studio_media m JOIN studio_item_media im ON im.media_id=m.id WHERE im.item_id=%s ORDER BY (m.id=%s) DESC NULLS LAST,m.id',(ident,row.get('primary_media_id')))
        return {'id':ident,'category':row['kind'],'payload':payload,'revision':row['revision'],'media':media}
    path=sqlite_library(root,library)
    if not path.is_file():raise ValueError('Record not found')
    if library['kind']=='personal':
        row=PersonalLibrary(root,library['owner']).get(ident)
        if not row or row['deleted_at'] is not None:raise ValueError('Record not found')
        with reading(path) as db:
            media=[{'digest':r[0]} for r in db.execute('SELECT digest FROM private_media_refs WHERE item_id=? ORDER BY position',(ident,))] if db.execute("SELECT 1 FROM sqlite_master WHERE name='private_media_refs'").fetchone() else []
        with reading(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='private_media_properties'").fetchone():
                for m in media:
                    properties=db.execute('SELECT metadata FROM private_media_properties WHERE digest=?',(m['digest'],)).fetchone()
                    if properties:
                        details=json.loads(properties[0]);m.update({k:details.get(k,'') for k in ('license','attribution','source_url')})
        return {'id':ident,'category':row['category'],'payload':row['payload'],'revision':row['revision'],'media':media}
    with reading(path) as db:
        row=db.execute('SELECT * FROM items WHERE id=?',(ident,)).fetchone()
    if not row:raise ValueError('Record not found')
    payload=json.loads(row['payload'])
    with reading(path) as db:
        media=[{'digest':r[0],'origin':'group-blob'} for r in db.execute('SELECT digest FROM library_transfer_images WHERE item_id=? ORDER BY (digest=?) DESC,position',(ident,payload.get('_studio_primary_digest','')))] if db.execute("SELECT 1 FROM sqlite_master WHERE name='library_transfer_images'").fetchone() else []
    if not media and payload.get('local_image'):
        from azella.media import local_photo
        photo=local_photo(payload['local_image'])
        content=Path(photo.path).read_bytes()
        media=[{'digest':hashlib.sha256(content).hexdigest(),'origin':'group-local'}]
    with reading(path) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='library_transfer_image_properties'").fetchone():
            for m in media:
                properties=db.execute('SELECT metadata FROM library_transfer_image_properties WHERE digest=?',(m['digest'],)).fetchone()
                if properties:
                    details=json.loads(properties[0]);m.update({k:details.get(k,'') for k in ('license','attribution','source_url')})
    if payload.get('_studio_archived') or payload.get('_studio_group_trashed_at'):raise ValueError('Record unavailable')
    return {'id':ident,'category':row['category'],'payload':payload,'revision':hashlib.sha256(row['payload'].encode()).hexdigest(),'media':media}


def clean_payload(source):
    # Internal sync IDs and local paths must never migrate across boundaries.
    media_keys=('file_id','file_unique_id','local_image','image_path','image_ids','images')
    if any(source['payload'].get(k) for k in media_keys if k!='local_image') or (source['payload'].get('local_image') and not source.get('media')):
        raise ValueError('Linked images need the image transfer adapter; no content was copied')
    return PersonalLibrary.validate(source['category'],{k:v for k,v in source['payload'].items() if not k.startswith('_') and k not in media_keys})


def preview(repo,root,user,data):
    if not isinstance(data,dict) or data.get('operation') not in ('copy','move'):raise ValueError('Choose copy or move')
    source=resolve_library(root,user,data.get('source'),write=data['operation']=='move')
    target=resolve_library(root,user,data.get('target'),write=True)
    if source==target:raise ValueError('Choose different libraries')
    ids=data.get('ids')
    if not isinstance(ids,list) or not 1<=len(ids)<=100 or any(type(i) is not int or i<=0 for i in ids) or len(set(ids))!=len(ids):raise ValueError('Select 1..100 unique records')
    snapshots=[]
    for ident in ids:
        row=read_source(repo,root,source,ident);row['clean']=clean_payload(row);row['fingerprint']=digest({k:v for k,v in row.items() if k!='clean'});snapshots.append(row)
    token=secrets.token_urlsafe(24)
    status='pending_review' if target['kind']=='global' and source['kind']!='global' else 'preview'
    with repo.connection() as db:
        db.execute('INSERT INTO studio_transfers(token,user_id,source,target,operation,snapshots,status) VALUES(%s,%s,%s::jsonb,%s::jsonb,%s,%s::jsonb,%s)',(token,user['id'],json.dumps(public_selector(source)),json.dumps(public_selector(target)),data['operation'],json.dumps(snapshots),status))
        db.execute('UPDATE studio_transfers SET source_owner=%s,target_owner=%s WHERE token=%s',(source.get('owner'),target.get('owner'),token))
        repo.audit(db,user['id'],'transfer_preview',{'token':token,'operation':data['operation'],'count':len(ids),'status':status})
    return {'token':token,'status':status,'rows':[{'id':r['id'],'title':r['payload']['title'],'category':r['category']} for r in snapshots]}


def import_access(root,user,target):
    from azella import modules
    if not modules.enabled('imports',root,target.get('group_id',0)):raise PermissionError('Imports disabled')
    from azella.platform_access import enabled,AccessEngine
    if enabled():
        engine=AccessEngine(root);engine.initialize()
        decision=engine.authorize(int(user.get('telegram_id') or 0),'studio_add',group_id=target.get('group_id'),module_override='imports')
        if not decision.allowed:raise PermissionError('Import access denied: '+decision.reason)


def prepare_import(repo,root,user,target,rawrows,*,duplicate_policy='skip',moderation=True):
    """Server-only adapter for authorized source previews. It never fetches URLs."""
    target=resolve_library(root,user,target,write=True);import_access(root,user,target)
    if not isinstance(rawrows,list) or not 1<=len(rawrows)<=100:raise ValueError('Import preview: 1..100 rows')
    if duplicate_policy not in ('skip','review'):raise ValueError('Invalid duplicate policy')
    from azella.studio.domain import normalized
    snapshots=[];skipped=[]
    def identity(category,payload):return category,normalized(payload.get('title','')),str(payload.get('year','')),normalized(payload.get('author',''))
    known=set()
    if target['kind']=='global':
        existing=repo.query("SELECT kind AS category,title,attributes->>'year' AS year,attributes->>'author' AS author FROM studio_items WHERE trashed_at IS NULL")
        known={identity(r['category'],dict(title=r['title'],year=r['year'] or '',author=r['author'] or '')) for r in existing}
    elif sqlite_library(root,target).is_file():
        with reading(sqlite_library(root,target)) as db:
            existing=db.execute("SELECT category,title,json_extract(payload,'$.year') AS year,json_extract(payload,'$.author') AS author FROM items WHERE json_valid(payload)")
            known={identity(r['category'],dict(title=r['title'],year=r['year'] or '',author=r['author'] or '')) for r in existing}
    for index,raw in enumerate(rawrows,1):
        category=raw.get('category',raw.get('kind'));payload=raw.get('payload')
        if payload is None:payload=dict(raw.get('attributes',{}),**{k:raw[k] for k in ('title','description','tags','sources') if k in raw})
        row={'id':index,'category':category,'payload':payload,'revision':1,'media':[]}
        row['clean']=clean_payload(row);key=identity(category,row['clean'])
        if key in known and duplicate_policy=='skip':skipped.append(index);continue
        row['probable_duplicate']=key in known;known.add(key)
        row['fingerprint']=digest({k:v for k,v in row.items() if k not in ('clean','probable_duplicate')});snapshots.append(row)
    if not snapshots:return {'token':None,'status':'empty','rows':[],'skipped':skipped}
    token=secrets.token_urlsafe(24)
    status='pending_review' if target['kind']=='global' and moderation else 'preview'
    # Disabling moderation still requires the existing publication capability.
    if target['kind']=='global' and not moderation and not allows(user,'publish'):status='pending_review'
    with repo.connection() as db:
        db.execute('INSERT INTO studio_transfers(token,user_id,source,target,operation,snapshots,status) VALUES(%s,%s,%s::jsonb,%s::jsonb,%s,%s::jsonb,%s)',(token,user['id'],json.dumps({'kind':'import'}),json.dumps(public_selector(target)),'copy',json.dumps(snapshots),status))
        db.execute('UPDATE studio_transfers SET target_owner=%s WHERE token=%s',(target.get('owner'),token))
        repo.audit(db,user['id'],'source_target_preview',{'token':token,'count':len(snapshots),'status':status})
    return {'token':token,'status':status,'rows':[{'id':r['id'],'category':r['category'],'title':r['clean']['title'],'probable_duplicate':r['probable_duplicate']} for r in snapshots],'skipped':skipped}


def plans(repo,root,user):
    rows=repo.query("SELECT token,user_id,source,target,operation,status,results,snapshots,created_at,source_owner,target_owner FROM studio_transfers WHERE user_id=%s OR status='pending_review' ORDER BY created_at DESC LIMIT 100",(user['id'],))
    visible=[]
    for row in rows:
        try:
            if row['user_id']==user['id']:
                import_access(root,user,resolve_library(root,user,row['target'],write=True)) if row['source']['kind']=='import' else resolve_library(root,user,row['source'],write=row['operation']=='move')
                bound_owners(row,row['source'] if row['source']['kind']=='import' else resolve_library(root,user,row['source']),resolve_library(root,user,row['target'],write=True))
            elif row['target'].get('kind')=='global' and allows(user,'publish'):
                resolve_library(root,user,{'kind':'global'},write=True)
            else:continue
        except (ValueError,PermissionError):continue
        # Requesting publication explicitly shares this immutable reviewed subset.
        # Never return client-independent paths, Telegram IDs or sync metadata.
        row.pop('source_owner',None);row.pop('target_owner',None)
        row['preview']=[{'id':r['id'],'category':r['category'],'payload':r['clean']} for r in row.pop('snapshots')]
        visible.append(row)
    return visible


def review(repo,root,user,token,approved):
    if not allows(user,'publish') or type(approved) is not bool:raise PermissionError('Publishing permission required')
    resolve_library(root,user,{'kind':'global'},write=True)
    with repo.connection() as db:
        row=db.execute('SELECT * FROM studio_transfers WHERE token=%s FOR UPDATE',(token,)).fetchone()
        if not row or row['status']!='pending_review':raise ValueError('Review not available')
        # A different approver is mandatory: copying is never self-publishing.
        if row['user_id']==user['id']:raise ValueError('Another publisher must approve this transfer')
        db.execute('UPDATE studio_transfers SET status=%s,reviewed_by=%s WHERE token=%s',('approved' if approved else 'rejected',user['id'],token))
        repo.audit(db,user['id'],'transfer_review',{'token':token,'approved':approved})
    return {'status':'approved' if approved else 'rejected'}


def _copy_core(repo,root,target,row,token,actor,images):
    receipt=token+':'+str(row['id'])
    if target['kind']=='global':
        with repo.connection() as db:
            prior=db.execute('SELECT item_id FROM studio_transfer_receipts WHERE receipt=%s',(receipt,)).fetchone()
            if prior:return prior['item_id']
            payload=row['clean'];raw=dict(kind=row['category'],title=payload['title'],description=payload.get('description',''),tags=payload.get('tags',[]),sources=payload.get('sources',[]),attributes={k:v for k,v in payload.items() if k not in ('title','description','tags','sources')})
            ident=repo._put(db,raw,preserve_duplicates=True)
            for image in images:
                from azella.studio.media import store
                store(os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'),'transfer.webp',image['content'])
                media_id=db.execute("INSERT INTO studio_media(digest,filename,mime,size,license,attribution,source_url) VALUES(%s,'transfer.webp','image/webp',%s,%s,%s,%s) ON CONFLICT(digest) DO UPDATE SET digest=excluded.digest RETURNING id",(image['digest'],image['bytes'],image.get('license',''),image.get('attribution',''),image.get('source_url',''))).fetchone()['id']
                db.execute('INSERT INTO studio_item_media(item_id,media_id) VALUES(%s,%s) ON CONFLICT DO NOTHING',(ident,media_id))
            db.execute('INSERT INTO studio_transfer_receipts VALUES(%s,%s,%s::jsonb)',(receipt,ident,json.dumps({'source_id':row['id'],'revision':row['revision']})))
            repo.audit(db,actor,'transfer_copy',{'token':token,'id':ident})
            return ident
    path=sqlite_library(root,target)
    if target['kind']=='personal':PersonalLibrary(root,target['owner']).initialize()
    if not path.is_file():raise ValueError('Target library not initialized')
    with transaction(path) as db:
        db.execute('CREATE TABLE IF NOT EXISTS library_transfer_receipts(receipt TEXT PRIMARY KEY,item_id INTEGER NOT NULL,provenance TEXT NOT NULL)')
        prior=db.execute('SELECT item_id FROM library_transfer_receipts WHERE receipt=?',(receipt,)).fetchone()
        if prior:return prior['item_id']
        payload=row['clean'];now=time.time()
        if target['kind']=='personal':
            limit=max(1,min(100000,int(os.getenv('AZELLA_PERSONAL_RECORD_LIMIT','10000'))))
            if db.execute('SELECT count(*) FROM items').fetchone()[0]>=limit:raise ValueError('Personal library safety limit reached')
            ident=db.execute('INSERT INTO items(category,title,payload,created_at,updated_at) VALUES(?,?,?,?,?)',(row['category'],payload['title'],encoded(payload),now,now)).lastrowid
            db.execute('INSERT INTO actions(item_id,action,actor,created_at) VALUES(?,?,?,?)',(ident,'transfer_copy',target['owner'],now))
            from azella.private_media import import_images
            import_images(db,PersonalLibrary(root,target['owner']),ident,images)
        else:
            ident=db.execute('INSERT INTO items(category,title,payload) VALUES(?,?,?)',(row['category'],payload['title'],encoded(payload))).lastrowid
            db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)',('transfer_copy',actor,encoded({'id':ident,'token':token})))
            db.execute('CREATE TABLE IF NOT EXISTS library_transfer_images(item_id INTEGER NOT NULL,digest TEXT NOT NULL,position INTEGER NOT NULL,content BLOB NOT NULL,PRIMARY KEY(item_id,digest))')
            total=db.execute('SELECT COALESCE(sum(length(content)),0) FROM library_transfer_images').fetchone()[0]
            if total+sum(i['bytes'] for i in images)>int(os.getenv('STUDIO_MEDIA_QUOTA_BYTES',str(1024**3))):raise ValueError('Group media safety quota reached')
            for position,image in enumerate(images):db.execute('INSERT INTO library_transfer_images VALUES(?,?,?,?)',(ident,image['digest'],position,image['content']))
            db.execute('CREATE TABLE IF NOT EXISTS library_transfer_image_properties(digest TEXT PRIMARY KEY,metadata TEXT NOT NULL)')
            for image in images:db.execute('INSERT OR IGNORE INTO library_transfer_image_properties VALUES(?,?)',(image['digest'],encoded({k:image.get(k,'') for k in ('license','attribution','source_url')})))
            if images:
                import shutil,tempfile
                if not os.getenv('MEDIA_DIRECTORY'):raise ValueError('Configure MEDIA_DIRECTORY before transferring images to groups')
                folder=Path(os.environ['MEDIA_DIRECTORY']).resolve()
                folder.mkdir(parents=True,exist_ok=True)
                if folder.is_symlink() or shutil.disk_usage(folder).free-sum(i['bytes'] for i in images)<int(os.getenv('STUDIO_MEDIA_MIN_FREE_BYTES',str(50*1024**2))):raise ValueError('Insufficient safe image storage')
                filename=folder/(images[0]['digest']+'.webp')
                if filename.is_symlink():raise ValueError('Unsafe image path')
                if filename.exists():
                    if hashlib.sha256(filename.read_bytes()).hexdigest()!=images[0]['digest']:raise ValueError('Existing image changed')
                else:
                    with tempfile.NamedTemporaryFile(dir=folder,prefix='.transfer-',delete=False) as temporary:
                        temporary.write(images[0]['content']);temporary.flush();os.fsync(temporary.fileno());temporary_name=temporary.name
                    try:os.link(temporary_name,filename)
                    finally:Path(temporary_name).unlink(missing_ok=True)
                payload=dict(payload,local_image=str(filename),_studio_transfer_images=[i['digest'] for i in images])
                db.execute('UPDATE items SET payload=? WHERE id=?',(encoded(payload),ident))
        db.execute('INSERT INTO library_transfer_receipts VALUES(?,?,?)',(receipt,ident,encoded({'source_id':row['id'],'revision':row['revision']})))
        return ident


def source_images(root,source,row):
    """Reuse bounded validated image extraction for transfers and portable export."""
    from azella.private_media import prepare_images,image
    prepared=[];seen=set()
    for media in row.get('media',[]):
        if source is None:raise ValueError('Source image context required')
        if source['kind']=='personal':content=image(PersonalLibrary(root,source['owner']),media['digest'])
        elif source['kind']=='group':
            if media.get('origin')=='group-local':
                from azella.media import local_photo
                content=Path(local_photo(row['payload']['local_image']).path).read_bytes()
            else:
                with reading(sqlite_library(root,source)) as db:
                    found=db.execute('SELECT content FROM library_transfer_images WHERE item_id=? AND digest=?',(row['id'],media['digest'])).fetchone()
                    content=bytes(found['content']) if found else None
        else:
            path=Path(os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'))/media['digest']
            if path.is_symlink() or not path.is_file() or path.stat().st_size>10*1024**2:raise ValueError('Source image unavailable')
            content=path.read_bytes()
        if not content or hashlib.sha256(content).hexdigest()!=media['digest']:raise ValueError('Source image changed')
        for result in prepare_images([content]):
            if result['digest'] in seen:continue
            seen.add(result['digest'])
            result.update({k:media.get(k,'') for k in ('license','attribution','source_url')});prepared.append(result)
    return prepared


def _copy(repo,root,target,row,token,actor,source=None,user=None):
    from azella.private_media import prepare_images,image
    from azella.studio.media import storage_lock
    from azella.quota_context import reserve
    if row.get('media'):
        from azella import modules
        if not modules.enabled('media',root,target.get('group_id',0)):raise PermissionError('Media module disabled')
    images=source_images(root,source,row)
    reservations=[];outcome=None
    with ExitStack() as stack:
        if target['kind']=='group':
            folder=Path(root).resolve().parent
            stack.enter_context(storage_lock(folder))
        if target['kind']=='personal':
            lib=PersonalLibrary(root,target['owner']);lib.initialize()
            stack.enter_context(storage_lock(lib.path.parent))
        try:
            if user:
                group=target.get('group_id')
                reservations.append(reserve(root,int(user.get('telegram_id') or 0),'studio_add','transfer:'+token+':'+str(row['id']),group_id=group,imports=1,module='library'))
                for media in images:
                    object_key=('personal:'+str(target['owner']) if target['kind']=='personal' else 'group:'+str(target['group_id']) if target['kind']=='group' else 'global')+':'+media['digest']
                    reservations.append(reserve(root,int(user.get('telegram_id') or 0),'studio_add','transfer-image:'+token+':'+str(row['id'])+':'+media['digest'],group_id=group,media=1,storage_bytes=media['bytes'],object_key=object_key,module='media'))
            result=_copy_core(repo,root,target,row,token,actor,images)
            outcome=True
            return result
        except (ValueError,PermissionError):
            outcome=False
            raise
        finally:
            # A lost commit acknowledgement is uncertain; retain reservations
            # until the durable destination receipt settles a retry.
            if outcome is not None:
                for reservation in reservations:reservation.complete(success=outcome)


def _completed_move(repo,root,source,target,row,token):
    receipt=token+':'+str(row['id'])
    if target['kind']=='global':
        matches=repo.query('SELECT item_id FROM studio_transfer_receipts WHERE receipt=%s',(receipt,))
        destination=matches[0]['item_id'] if matches else None
    else:
        path=sqlite_library(root,target)
        if not path.is_file():return None
        with reading(path) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='library_transfer_receipts'").fetchone():return None
            match=db.execute('SELECT item_id FROM library_transfer_receipts WHERE receipt=?',(receipt,)).fetchone()
            destination=match['item_id'] if match else None
    if destination is None:return None
    if source['kind']=='personal':
        current=PersonalLibrary(root,source['owner']).get(row['id'])
        if current and current['deleted_at'] is not None and current['revision']==row['revision']+1 and current['payload']==row['payload']:return destination
    elif source['kind']=='group':
        with reading(sqlite_library(root,source)) as db:current=db.execute('SELECT payload FROM items WHERE id=?',(row['id'],)).fetchone()
        if current:
            payload=json.loads(current['payload'])
            if payload.get('_studio_group_trashed_at') is not None:
                payload.pop('_studio_group_trashed_at',None)
                archived=payload.pop('_studio_group_previous_archived',False)
                payload['_studio_archived']=archived
                original=dict(row['payload']);original.setdefault('_studio_archived',False)
                if payload==original:return destination
    else:
        matches=repo.query('SELECT * FROM studio_items WHERE id=%s',(row['id'],))
        if matches:
            current=matches[0]
            payload=dict(current['attributes'],title=current['title'],description=current['description'],tags=[r['name'] for r in repo.query('SELECT t.name FROM studio_tags t JOIN studio_item_tags it ON it.tag_id=t.id WHERE it.item_id=%s ORDER BY t.name',(row['id'],))],sources=current['sources'])
            if current['trashed_at'] is not None and current['revision']==row['revision']+1 and payload==row['payload']:return destination
    return None


def apply(repo,root,user,token,*,confirmed=False):
    if confirmed is not True:raise ValueError('Confirm reviewed changes first')
    # A coordinator row lock serializes retries; each destination receipt commits
    # with its item, closing the cross-database crash/retry duplication window.
    with repo.connection() as db:
        plan=db.execute('SELECT * FROM studio_transfers WHERE token=%s AND user_id=%s FOR UPDATE',(token,user['id'])).fetchone()
        if not plan:raise ValueError('Preview not found')
        source=plan['source'] if plan['source']['kind']=='import' else resolve_library(root,user,plan['source'],write=plan['operation']=='move')
        target=resolve_library(root,user,plan['target'],write=True)
        bound_owners(plan,source,target)
        if source['kind']=='import':import_access(root,user,target)
        if plan['status'] not in ('preview','approved','partial','completed'):raise ValueError('Transfer needs approval or was rejected')
        if plan['status']=='completed':return {'status':'completed','rows':plan['results']}
        if plan['created_at'].timestamp()<time.time()-86400:raise ValueError('Preview expired')
        approver=None
        if target['kind']=='global' and plan['reviewed_by']:
            approver=db.execute('SELECT * FROM studio_users WHERE id=%s AND enabled FOR SHARE',(plan['reviewed_by'],)).fetchone()
            if not approver or not allows(approver,'publish'):raise PermissionError('Publication reviewer no longer authorized')
            resolve_library(root,approver,{'kind':'global'},write=True)
            from azella.platform_access import enabled as private_enabled,AccessEngine
            if private_enabled():
                engine=AccessEngine(root);engine.initialize()
                decision=engine.authorize(int(approver.get('telegram_id') or 0),'search',minimum='Moderator',module_override='library')
                if not decision.allowed:raise PermissionError('Publication reviewer no longer authorized')
        def approve_copy(ident):
            if approver:
                row=db.execute('SELECT revision,lifecycle FROM studio_items WHERE id=%s FOR UPDATE',(ident,)).fetchone()
                if not row or row['revision']!=1:raise ValueError('Copied content changed; review the new revision before publication')
                if row['lifecycle']=='draft':
                    db.execute("UPDATE studio_items SET lifecycle='approved',review_revision=revision,reviewed_by=%s WHERE id=%s",(approver['id'],ident))
                    repo.audit(db,approver['id'],'transfer_library_approved',{'token':token,'item_id':ident})
        results=[]
        prior={r['id']:r for r in plan['results']}
        # Fail before moving anything when a reviewed batch is already stale.
        # Crash recovery still uses durable per-record receipts across PG/SQLite.
        if plan['operation']=='move':
            for row in plan['snapshots']:
                if prior.get(row['id'],{}).get('status')=='completed' or _completed_move(repo,root,source,target,row,token) is not None:continue
                if digest(read_source(repo,root,source,row['id']))!=row['fingerprint']:raise ValueError('Source changed; create a new preview')
        for row in plan['snapshots']:
            if prior.get(row['id'],{}).get('status')=='completed':results.append(prior[row['id']]);continue
            ident=None
            try:
                recovered=_completed_move(repo,root,source,target,row,token) if plan['operation']=='move' else None
                if recovered is not None:
                    approve_copy(recovered)
                    results.append({'id':row['id'],'target_id':recovered,'status':'completed'})
                    continue
                current={k:v for k,v in row.items() if k not in ('clean','fingerprint','probable_duplicate')} if source['kind']=='import' else read_source(repo,root,source,row['id'])
                if digest(current)!=row['fingerprint']:raise ValueError('Source changed; create a new preview')
                ident=_copy(repo,root,target,row,token,user['id'],source,user)
                approve_copy(ident)
                if plan['operation']=='move':
                    destination=read_source(repo,root,target,ident)
                    meaningful=lambda p:{k:v for k,v in p.items() if v not in (None,'',[],{})}
                    if meaningful(clean_payload(destination))!=meaningful(row['clean']):raise ValueError('Destination changed; source retained for reconciliation')
                    if row.get('media'):
                        expected={i['digest'] for i in source_images(root,source,row)}
                        if not expected.issubset({m['digest'] for m in destination['media']}):raise ValueError('Destination images changed; source retained for reconciliation')
                    if source['kind']=='personal':PersonalLibrary(root,source['owner']).change({'operation':'trash','id':row['id'],'revision':row['revision']})
                    elif source['kind']=='group':
                        from azella.group_recycle import managed_change
                        managed_change(root,sqlite_library(root,source),user['id'],source['group_id'],row['id'],'trash',current['revision'],confirmed=True)
                    else:
                        from azella.studio.recycle import change
                        change(repo,user['id'],'item',row['id'],'trash',revision=row['revision'],confirmed=True)
                results.append({'id':row['id'],'target_id':ident,'status':'completed'})
            except (ValueError,PermissionError) as exc:
                result={'id':row['id'],'status':'error','error':str(exc)[:200]}
                if ident is not None:result['target_id']=ident
                results.append(result)
        status='completed' if all(r['status']=='completed' for r in results) else 'partial'
        db.execute('UPDATE studio_transfers SET status=%s,results=%s::jsonb WHERE token=%s',(status,json.dumps(results),token))
        repo.audit(db,user['id'],'transfer_apply',{'token':token,'status':status})
    return {'status':status,'rows':results}


def bound_owners(plan,source,target):
    for name,library in (('source',source),('target',target)):
        if library['kind']=='personal' and plan.get(name+'_owner')!=library.get('owner'):raise PermissionError('Linked source identity changed; create a new preview')


def reconcile(repo,root,user,token):
    """Read-only per-record receipt inspection; never retries or compensates writes."""
    rows=repo.query('SELECT * FROM studio_transfers WHERE token=%s AND user_id=%s',(token,user['id']))
    if not rows:raise PermissionError('Transfer unavailable')
    plan=rows[0];source=plan['source'] if plan['source']['kind']=='import' else resolve_library(root,user,plan['source'],write=plan['operation']=='move');target=resolve_library(root,user,plan['target'],write=True)
    bound_owners(plan,source,target);results=[]
    for snapshot in plan['snapshots']:
        receipt=token+':'+str(snapshot['id']);destination=None
        if target['kind']=='global':
            found=repo.query('SELECT item_id FROM studio_transfer_receipts WHERE receipt=%s',(receipt,));destination=found[0]['item_id'] if found else None
        elif sqlite_library(root,target).is_file():
            with reading(sqlite_library(root,target)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='library_transfer_receipts'").fetchone():
                    found=db.execute('SELECT item_id FROM library_transfer_receipts WHERE receipt=?',(receipt,)).fetchone();destination=found['item_id'] if found else None
        target_active=False
        if destination:
            try:read_source(repo,root,target,destination);target_active=True
            except ValueError:pass
        source_state='import_snapshot' if source['kind']=='import' else 'unavailable'
        if source['kind']!='import':
            try:source_state='unchanged' if digest(read_source(repo,root,source,snapshot['id']))==snapshot['fingerprint'] else 'changed'
            except ValueError:pass
        results.append(dict(id=snapshot['id'],receipt_present=destination is not None,target_id=destination,target_active=target_active,source_state=source_state,next='review_destination' if destination and not target_active else 'review_source' if source_state=='changed' else 'explicit_retry_or_review'))
    return dict(status=plan['status'],rows=results,mutated=False,atomic_batch=False)
