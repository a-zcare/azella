"""Reviewable orphan cleanup; registered assets are retained for all references."""
import hashlib,json,re,secrets,time
from pathlib import Path
from azella.studio.media import inventory,storage_lock

def preview(repo,folder,actor):
    root=Path(folder);candidates=[]
    for row in inventory(repo,folder)['orphaned'][:500]:
        p=root/row['digest'];st=p.stat()
        if not p.is_symlink() and st.st_mtime<time.time()-86400:
            candidates.append(dict(digest=row['digest'],bytes=st.st_size,mtime=st.st_mtime_ns))
    token=secrets.token_urlsafe(32)
    with repo.connection() as db:
        db.execute('DELETE FROM studio_storage_previews WHERE expires_at<now()')
        db.execute("INSERT INTO studio_storage_previews(token,actor,document,expires_at) VALUES(%s,%s,%s::jsonb,now()+interval '15 minutes')",(hashlib.sha256(token.encode()).hexdigest(),actor,json.dumps(candidates)))
    return dict(token=token,candidates=candidates,bytes=sum(r['bytes'] for r in candidates),policy='unregistered_files_older_than_24_hours')

def apply(repo,folder,actor,token,confirmed=False):
    if confirmed is not True or not isinstance(token,str):raise ValueError('Подтверди проверенный список')
    removed=[];skipped=[]
    with storage_lock(folder),repo.connection() as db:
        row=db.execute('SELECT * FROM studio_storage_previews WHERE token=%s AND actor=%s AND expires_at>now() AND NOT used FOR UPDATE',(hashlib.sha256(token.encode()).hexdigest(),actor)).fetchone()
        if not row:raise ValueError('Предпросмотр недоступен')
        for item in row['document']:
            key=item['digest'];p=Path(folder)/key
            if not re.fullmatch(r'[a-f0-9]{64}',key) or p.is_symlink() or not p.is_file():skipped.append(key);continue
            stat=p.stat()
            if db.execute('SELECT 1 FROM studio_media WHERE digest=%s',(key,)).fetchone() or stat.st_size!=item['bytes'] or stat.st_mtime_ns!=item['mtime']:skipped.append(key);continue
            with p.open('rb') as f:actual=hashlib.file_digest(f,'sha256').hexdigest()
            if actual!=key:skipped.append(key);continue
            p.unlink();removed.append(key)
            from azella.modules import database
            from azella.quota_context import release_storage
            release_storage(database(),'global:'+key)
        db.execute('UPDATE studio_storage_previews SET used=true WHERE token=%s',(row['token'],))
        repo.audit(db,actor,'storage.orphans.delete',dict(removed=len(removed),skipped=len(skipped)))
    return dict(removed=removed,skipped=skipped)
