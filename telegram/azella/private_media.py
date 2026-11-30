"""Optimized private images live inside the owner's backed-up catalog only."""
from contextlib import contextmanager
import hashlib
import io
from PIL import Image
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time

from azella_core.catalog_storage import reading, transaction
from azella.studio.media import optimize_image, storage_lock

DDL = '''CREATE TABLE IF NOT EXISTS private_media(
 digest TEXT PRIMARY KEY,content BLOB NOT NULL,mime TEXT NOT NULL CHECK(mime='image/webp'),
 bytes INTEGER NOT NULL CHECK(bytes>0 AND bytes<=512000),created REAL NOT NULL);
 CREATE TABLE IF NOT EXISTS private_media_refs(item_id INTEGER NOT NULL,digest TEXT NOT NULL,
 position INTEGER NOT NULL,PRIMARY KEY(item_id,digest),UNIQUE(item_id,position),
 FOREIGN KEY(item_id) REFERENCES items(id) ON DELETE CASCADE,
 FOREIGN KEY(digest) REFERENCES private_media(digest));
 CREATE TABLE IF NOT EXISTS private_media_versions(version_id INTEGER NOT NULL,digest TEXT NOT NULL,
 position INTEGER NOT NULL,PRIMARY KEY(version_id,digest),
 FOREIGN KEY(version_id) REFERENCES versions(id) ON DELETE CASCADE,
 FOREIGN KEY(digest) REFERENCES private_media(digest));
 CREATE TABLE IF NOT EXISTS private_media_properties(digest TEXT PRIMARY KEY REFERENCES private_media(digest) ON DELETE CASCADE,width INTEGER NOT NULL,height INTEGER NOT NULL,metadata TEXT NOT NULL);
 CREATE TABLE IF NOT EXISTS private_media_uploads(event TEXT PRIMARY KEY,item_id INTEGER NOT NULL,digest TEXT NOT NULL);
 CREATE TRIGGER IF NOT EXISTS private_media_five BEFORE INSERT ON private_media_refs
 WHEN (SELECT count(*) FROM private_media_refs WHERE item_id=NEW.item_id)>=5
 BEGIN SELECT RAISE(ABORT,'Maximum five images per record'); END;
 CREATE TRIGGER IF NOT EXISTS private_media_snapshot AFTER INSERT ON versions
 BEGIN INSERT INTO private_media_versions(version_id,digest,position)
 SELECT NEW.id,digest,position FROM private_media_refs WHERE item_id=NEW.item_id; END;'''


def initialize(library):
    library.initialize()
    with sqlite3.connect(library.path) as db:
        db.executescript(DDL)


def references(db, ident):
    return [r[0] for r in db.execute('SELECT digest FROM private_media_refs WHERE item_id=? ORDER BY position',(ident,))]


def copy_references(db, source, destination):
    db.execute('INSERT INTO private_media_refs(item_id,digest,position) SELECT ?,digest,position FROM private_media_refs WHERE item_id=?',(destination,source))


def restore_references(db, version, ident):
    db.execute('DELETE FROM private_media_refs WHERE item_id=?',(ident,))
    db.execute('INSERT INTO private_media_refs(item_id,digest,position) SELECT ?,digest,position FROM private_media_versions WHERE version_id=? ORDER BY position',(ident,version))


def decorate_many(library, records):
    if not records:return records
    initialize(library)
    with reading(library.path) as db:
        result=[]
        for record in records:
            value=dict(record)
            value['images']=[dict(digest=r['digest'],bytes=r['bytes'],url='/api/personal-library/media/'+r['digest']) for r in db.execute('SELECT m.digest,m.bytes FROM private_media_refs r JOIN private_media m ON m.digest=r.digest WHERE r.item_id=? ORDER BY r.position',(record['id'],))]
            result.append(value)
        return result


def decorate(library, record):
    return decorate_many(library,[record])[0] if record else record


def _setting(name, default, *, minimum=0):
    try:value=int(os.getenv(name,str(default)))
    except ValueError:raise ValueError('Invalid private storage limit') from None
    if value<minimum:raise ValueError('Invalid private storage limit')
    return value


def _usage(path):
    with reading(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='private_media'").fetchone():return 0
        return db.execute('SELECT COALESCE(sum(bytes),0) FROM private_media').fetchone()[0]


def inventory(library):
    initialize(library)
    with reading(library.path) as db:
        rows=[dict(r) for r in db.execute('''SELECT digest,bytes,created FROM private_media m
        WHERE NOT EXISTS(SELECT 1 FROM private_media_refs r WHERE r.digest=m.digest)
        AND NOT EXISTS(SELECT 1 FROM private_media_versions v WHERE v.digest=m.digest) ORDER BY created LIMIT 500''')]
    return dict(bytes=_usage(library.path),quota_bytes=_setting('AZELLA_PERSONAL_MEDIA_BYTES',256*1024**2,minimum=1),orphaned=rows)


def image(library, digest):
    if not isinstance(digest,str) or not re.fullmatch('[a-f0-9]{64}',digest):raise ValueError('Invalid image identifier')
    # Reading an uninitialized identity must not create a catalog.
    if not library.path.is_file():return None
    initialize(library)
    with reading(library.path) as db:
        row=db.execute('SELECT content FROM private_media WHERE digest=?',(digest,)).fetchone()
        return bytes(row[0]) if row else None


def upload(library,ident,revision,name,source,metadata=None):
    if type(ident) is not int or type(revision) is not int:raise ValueError('Record identity and revision required')
    # Reuse the process-wide one-decoder bound and actual-content policy.
    _,content,mime=optimize_image(name,source)
    digest=hashlib.sha256(content).hexdigest()
    initialize(library)
    from azella.quota_context import reserve
    event=f'private-image:{library.user_id}:{ident}:{revision}:{digest}'
    object_key=f'personal:{library.user_id}:{digest}'
    # Lock serializes aggregate private quotas across processes as well as owners.
    with storage_lock(library.path.parent):
        from azella.quota_context import reconcile_storage
        with reading(library.path) as db:
            objects=[(f'personal:{library.user_id}:{r[0]}',r[1]) for r in db.execute('SELECT digest,bytes FROM private_media')]
        reconcile_storage(library.root,library.user_id,objects)
        reservation=reserve(library.root,library.user_id,'studio_add',event,media=1,storage_bytes=len(content),object_key=object_key,module='media')
        with reading(library.path) as db:
            receipt=db.execute('SELECT 1 FROM private_media_uploads WHERE event=?',(event,)).fetchone()
            linked=digest in references(db,ident)
        if reservation.replayed or receipt:
            reservation.complete(success=True)
            return decorate(library,library.get(ident))
        if linked:
            reservation.complete(success=False)
            return decorate(library,library.get(ident))
        committed=False
        try:
            with transaction(library.path) as db:
                row=db.execute('SELECT * FROM items WHERE id=?',(ident,)).fetchone()
                if not row or row['deleted_at'] is not None or row['revision']!=revision:raise ValueError('Record changed; reload it')
                refs=references(db,ident)
                if len(refs)>=5:raise ValueError('Maximum five images per record')
                exists=db.execute('SELECT 1 FROM private_media WHERE digest=?',(digest,)).fetchone()
                if not exists:
                    used=db.execute('SELECT COALESCE(sum(bytes),0) FROM private_media').fetchone()[0]
                    if used+len(content)>_setting('AZELLA_PERSONAL_MEDIA_BYTES',256*1024**2,minimum=1):raise ValueError('Personal media storage limit reached')
                    total=0
                    for path in library.path.parent.glob('*.sqlite3'):
                        if path.is_symlink():raise ValueError('Unsafe private library')
                        if path==library.path:total+=used
                        else:total+=_usage(path)
                    if total+len(content)>_setting('AZELLA_PRIVATE_MEDIA_BYTES',1024**3,minimum=1):raise ValueError('Platform private media storage limit reached')
                    if shutil.disk_usage(library.path.parent).free-len(content)<_setting('STUDIO_MEDIA_MIN_FREE_BYTES',50*1024**2):raise ValueError('Insufficient safe disk space')
                now=time.time()
                db.execute('INSERT INTO versions(item_id,revision,category,payload,state,actor,created_at) VALUES(?,?,?,?,?,?,?)',(ident,row['revision'],row['category'],row['payload'],row['state'],library.user_id,now))
                db.execute('INSERT OR IGNORE INTO private_media VALUES(?,?,?,?,?)',(digest,content,mime,len(content),now))
                import io
                from PIL import Image
                with Image.open(io.BytesIO(content)) as decoded:width,height=decoded.size
                db.execute('INSERT INTO private_media_properties VALUES(?,?,?,?) ON CONFLICT(digest) DO NOTHING',(digest,width,height,json.dumps(metadata or {})))
                db.execute('INSERT INTO private_media_refs VALUES(?,?,?)',(ident,digest,max((r[0] for r in db.execute('SELECT position FROM private_media_refs WHERE item_id=?',(ident,))),default=-1)+1))
                db.execute("UPDATE items SET revision=revision+1,state='draft',updated_at=? WHERE id=?",(now,ident))
                db.execute('INSERT INTO actions(item_id,action,actor,created_at) VALUES(?,?,?,?)',(ident,'image_upload',library.user_id,now))
                db.execute('INSERT INTO private_media_uploads VALUES(?,?,?)',(event,ident,digest))
            committed=True
            reservation.complete(success=True)
        except BaseException:
            if not committed:reservation.complete(success=False)
            raise
    return decorate(library,library.get(ident))


def detach(library,ident,revision,digest):
    initialize(library)
    with transaction(library.path) as db:
        row=db.execute('SELECT * FROM items WHERE id=?',(ident,)).fetchone()
        if not row or row['deleted_at'] is not None or row['revision']!=revision:raise ValueError('Record changed; reload it')
        if digest not in references(db,ident):raise ValueError('Image not linked to this record')
        now=time.time()
        db.execute('INSERT INTO versions(item_id,revision,category,payload,state,actor,created_at) VALUES(?,?,?,?,?,?,?)',(ident,row['revision'],row['category'],row['payload'],row['state'],library.user_id,now))
        db.execute('DELETE FROM private_media_refs WHERE item_id=? AND digest=?',(ident,digest))
        db.execute("UPDATE items SET revision=revision+1,state='draft',updated_at=? WHERE id=?",(now,ident))
        db.execute('INSERT INTO actions(item_id,action,actor,created_at) VALUES(?,?,?,?)',(ident,'image_detach',library.user_id,now))
    return decorate(library,library.get(ident))


def cleanup(library,digests,*,confirmed=False):
    if confirmed is not True or not isinstance(digests,list) or not 1<=len(digests)<=500 or any(not isinstance(x,str) or not re.fullmatch('[a-f0-9]{64}',x) for x in digests):raise ValueError('Review and confirm an orphan image selection')
    initialize(library)
    removed=[]
    with storage_lock(library.path.parent),transaction(library.path) as db:
        for digest in set(digests):
            count=db.execute('''DELETE FROM private_media WHERE digest=?
            AND NOT EXISTS(SELECT 1 FROM private_media_refs WHERE digest=?)
            AND NOT EXISTS(SELECT 1 FROM private_media_versions WHERE digest=?)''',(digest,digest,digest)).rowcount
            if count:removed.append(digest)
        db.execute('INSERT INTO actions(action,actor,created_at) VALUES(?,?,?)',('image_cleanup',library.user_id,time.time()))
    with reading(library.path) as db:
        absent=[digest for digest in set(digests) if not db.execute('SELECT 1 FROM private_media WHERE digest=?',(digest,)).fetchone()]
    from azella.quota_context import release_storage
    for digest in absent:release_storage(library.root,f'personal:{library.user_id}:{digest}')
    return dict(deleted=len(removed),protected=len(set(digests))-len(removed))


def prepare_images(images):
    """Prepare trusted transfer input before reserving bytes or opening a write."""
    if not isinstance(images,list) or len(images)>5:raise ValueError('Maximum five images per record')
    prepared=[];seen=set()
    for data in images:
        _,content,mime=optimize_image('image.webp',data)
        digest=hashlib.sha256(content).hexdigest()
        if digest not in seen:
            prepared.append(dict(digest=digest,content=content,mime=mime,bytes=len(content)))
            seen.add(digest)
    return prepared


def import_images(db,library,ident,images):
    """Attach prepared transfer images atomically; caller holds storage_lock and quotas.

    Use prepare_images first. Quota reservations and the destination receipt belong
    to the transfer coordinator; failed transactions leave no detached originals.
    """
    if len(images)+len(references(db,ident))>5:raise ValueError('Maximum five images per record')
    used=db.execute('SELECT COALESCE(sum(bytes),0) FROM private_media').fetchone()[0]
    existing={r[0] for r in db.execute('SELECT digest FROM private_media')}
    extra=sum(image['bytes'] for image in images if image['digest'] not in existing)
    if used+extra>_setting('AZELLA_PERSONAL_MEDIA_BYTES',256*1024**2,minimum=1):raise ValueError('Personal media storage limit reached')
    total=used
    for path in library.path.parent.glob('*.sqlite3'):
        if path.is_symlink():raise ValueError('Unsafe private library')
        if path!=library.path:total+=_usage(path)
    if total+extra>_setting('AZELLA_PRIVATE_MEDIA_BYTES',1024**3,minimum=1):raise ValueError('Platform private media storage limit reached')
    if shutil.disk_usage(library.path.parent).free-extra<_setting('STUDIO_MEDIA_MIN_FREE_BYTES',50*1024**2):raise ValueError('Insufficient safe disk space')
    for position,image in enumerate(images):
        data=image['content']
        if image['digest']!=hashlib.sha256(data).hexdigest() or image['bytes']!=len(data) or image['mime']!='image/webp' or not 0<len(data)<=500*1024:raise ValueError('Invalid optimized image')
        db.execute('INSERT OR IGNORE INTO private_media VALUES(?,?,?,?,?)',(image['digest'],data,'image/webp',len(data),time.time()))
        with Image.open(io.BytesIO(data)) as opened:width,height=opened.size
        db.execute('INSERT OR IGNORE INTO private_media_properties VALUES(?,?,?,?)',(image['digest'],width,height,json.dumps({k:image.get(k,'') for k in ('license','attribution','source_url')})))
        db.execute('INSERT INTO private_media_refs VALUES(?,?,?)',(ident,image['digest'],position))


def primary(library,ident,revision,digest):
    initialize(library)
    with transaction(library.path) as db:
        row=db.execute('SELECT * FROM items WHERE id=?',(ident,)).fetchone()
        refs=references(db,ident)
        if not row or row['deleted_at'] is not None or row['revision']!=revision or digest not in refs:raise ValueError('Image or record changed')
        now=time.time()
        db.execute('INSERT INTO versions(item_id,revision,category,payload,state,actor,created_at) VALUES(?,?,?,?,?,?,?)',(ident,row['revision'],row['category'],row['payload'],row['state'],library.user_id,now))
        ordered=[digest]+[d for d in refs if d!=digest]
        db.execute('UPDATE private_media_refs SET position=position+100 WHERE item_id=?',(ident,))
        for index,d in enumerate(ordered):db.execute('UPDATE private_media_refs SET position=? WHERE item_id=? AND digest=?',(index,ident,d))
        db.execute("UPDATE items SET revision=revision+1,state='draft',updated_at=? WHERE id=?",(now,ident))
        db.execute('INSERT INTO actions(item_id,action,actor,created_at) VALUES(?,?,?,?)',(ident,'image_primary',library.user_id,now))
    return decorate(library,library.get(ident))
