"""Reviewed provider images through existing managed storage and source grants."""
import hashlib
import io
import json
import os
import time
from PIL import Image
from azella import modules
from azella_core.catalog import encoded
from azella_core.catalog_storage import transaction
from azella.personal_libraries import PersonalLibrary
from azella.studio.library_transfers import resolve_library,read_source,sqlite_library,source_images,digest
from azella.studio.media import optimize_image,storage_lock


def properties(content):
    with Image.open(io.BytesIO(content)) as image:w,h=image.size
    return dict(width=w,height=h,bytes=len(content),quality='small' if min(w,h)<300 else 'standard',quality_basis='dimensions only')


def attach(repo,root,user,data,name,content):
    library=resolve_library(root,user,data.get('library'),write=True)
    if not modules.enabled('media',root,library.get('group_id',0)):raise PermissionError('Media disabled')
    row=read_source(repo,root,library,int(data['id']))
    if row['revision']!=data.get('revision'):raise ValueError('Record changed')
    info={k:data[k] for k in ('source_url','license','attribution','provider')}
    if library['kind']=='personal':
        from azella.private_media import upload
        result=upload(PersonalLibrary(root,library['owner']),row['id'],row['revision'],name,content,metadata=info)
        return dict(id=row['id'],revision=result['revision'],properties=properties(optimize_image(name,content)[1]))
    if library['kind']!='group':raise ValueError('Use shared managed media service')
    _,raw,mime=optimize_image(name,content);asset=hashlib.sha256(raw).hexdigest();path=sqlite_library(root,library)
    from azella.quota_context import reserve
    old=source_images(root,library,row) if any(m.get('origin')=='group-local' for m in row['media']) else []
    reservation=reserve(root,user['telegram_id'],'studio_add',f'group-image:{library["group_id"]}:{row["id"]}:{row["revision"]}:{asset}',group_id=library['group_id'],media=1,storage_bytes=len(raw),object_key=f'group:{library["group_id"]}:{asset}',module='media')
    committed=False
    try:
        with storage_lock(path.parent),transaction(path) as db:
            current=db.execute('SELECT * FROM items WHERE id=?',(row['id'],)).fetchone()
            if not current or hashlib.sha256(current['payload'].encode()).hexdigest()!=row['revision']:raise ValueError('Record changed')
            db.execute('CREATE TABLE IF NOT EXISTS library_transfer_images(item_id INTEGER NOT NULL,digest TEXT NOT NULL,position INTEGER NOT NULL,content BLOB NOT NULL,PRIMARY KEY(item_id,digest))')
            db.execute('CREATE TABLE IF NOT EXISTS library_image_properties(item_id INTEGER NOT NULL,digest TEXT NOT NULL,document TEXT NOT NULL,PRIMARY KEY(item_id,digest))')
            existing=[r[0] for r in db.execute('SELECT digest FROM library_transfer_images WHERE item_id=? ORDER BY position',(row['id'],))]
            if asset in existing:reservation.complete(success=False);return dict(id=row['id'],revision=row['revision'],duplicate=True,properties=properties(raw))
            if len(existing)+len(old)>=5:raise ValueError('At most five images')
            import shutil
            if shutil.disk_usage(path.parent).free-len(raw)-sum(i['bytes'] for i in old)<int(os.getenv('STUDIO_MEDIA_MIN_FREE_BYTES',str(50*1024**2))):raise ValueError('Insufficient safe disk space')
            used=db.execute('SELECT coalesce(sum(length(content)),0) FROM library_transfer_images').fetchone()[0]
            if used+len(raw)+sum(i['bytes'] for i in old)>int(os.getenv('STUDIO_MEDIA_QUOTA_BYTES',str(1024**3))):raise ValueError('Group media quota exceeded')
            payload=dict(row['payload']);primary=payload.get('_studio_primary_digest') or (existing[0] if existing else old[0]['digest'] if old else asset)
            db.execute('INSERT INTO catalog_versions(item_id,category,title,payload,reason,actor_id) VALUES(?,?,?,?,?,?)',(row['id'],row['category'],payload['title'],encoded(payload),'image_attach',user['telegram_id']))
            for image in old:
                db.execute('INSERT OR IGNORE INTO library_transfer_images VALUES(?,?,?,?)',(row['id'],image['digest'],len(existing),image['content']));existing.append(image['digest'])
            db.execute('INSERT INTO library_transfer_images VALUES(?,?,?,?)',(row['id'],asset,len(existing),raw))
            db.execute('INSERT INTO library_image_properties VALUES(?,?,?)',(row['id'],asset,encoded(dict(info,**properties(raw)))))
            payload['_studio_primary_digest']=primary
            db.execute('UPDATE items SET payload=? WHERE id=?',(encoded(payload),row['id']))
            db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)',('image_attach',user['telegram_id'],encoded({'id':row['id']})))
        committed=True;reservation.complete(success=True)
    except BaseException:
        if not committed:reservation.complete(success=False)
        raise
    return dict(id=row['id'],revision=digest(payload),properties=properties(raw))


def primary(repo,root,user,data):
    library=resolve_library(root,user,data.get('library'),write=True)
    if not modules.enabled('media',root,library.get('group_id',0)):raise PermissionError('Media disabled')
    row=read_source(repo,root,library,int(data['id']));asset=data.get('digest')
    if row['revision']!=data.get('revision') or asset not in [m['digest'] for m in row['media']]:raise ValueError('Record or image changed')
    if library['kind']=='personal':
        from azella.private_media import primary
        return primary(PersonalLibrary(root,library['owner']),row['id'],row['revision'],asset)
    if library['kind']=='global':
        from azella.studio.item_media import change
        found=repo.query('SELECT id FROM studio_media WHERE digest=%s',(asset,))
        return change(repo,user['id'],row['id'],dict(operation='primary',confirm=True,revision=row['revision'],media_id=found[0]['id']))
    if library['kind']!='group':raise ValueError('Unsupported source')
    with transaction(sqlite_library(root,library)) as db:
        found=db.execute('SELECT payload FROM items WHERE id=?',(row['id'],)).fetchone()
        if not found or hashlib.sha256(found[0].encode()).hexdigest()!=row['revision']:raise ValueError('Record changed')
        p=dict(row['payload']);db.execute('INSERT INTO catalog_versions(item_id,category,title,payload,reason,actor_id) VALUES(?,?,?,?,?,?)',(row['id'],row['category'],p['title'],encoded(p),'image_primary',user['telegram_id']))
        p['_studio_primary_digest']=asset;db.execute('UPDATE items SET payload=? WHERE id=?',(encoded(p),row['id']))
    return dict(id=row['id'],revision=digest(p))


def info(repo,root,user,selector,ident):
    library=resolve_library(root,user,selector)
    if not modules.enabled('media',root,library.get('group_id',0)):raise PermissionError('Media disabled')
    row=read_source(repo,root,library,ident);images=source_images(root,library,row);result=[]
    for index,image in enumerate(images):
        original=row['media'][index]['digest'];meta={}
        if library['kind']=='global':
            rows=repo.query('SELECT source_url,license,attribution FROM studio_media WHERE digest=%s',(original,));meta=rows[0] if rows else {}
        else:
            from azella_core.catalog_storage import reading
            with reading(sqlite_library(root,library)) as db:
                table='private_media_properties' if library['kind']=='personal' else 'library_image_properties'
                if db.execute('SELECT 1 FROM sqlite_master WHERE name=?',(table,)).fetchone():
                    sql='SELECT metadata FROM private_media_properties WHERE digest=?' if library['kind']=='personal' else 'SELECT document FROM library_image_properties WHERE item_id=? AND digest=?'
                    found=db.execute(sql,(original,) if library['kind']=='personal' else (ident,original)).fetchone()
                    if found:meta=json.loads(found[0])
        result.append(dict(digest=original,index=index,primary=index==0,properties=properties(image['content']),metadata=meta))
    return dict(id=ident,library=selector,revision=row['revision'],images=result)
