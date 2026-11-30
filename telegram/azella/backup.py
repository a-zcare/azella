"""SQLite online snapshots and offline restore. No raw copying of live WAL files."""
import argparse
import hashlib
import json
import os
import sqlite3
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from contextlib import closing


def checksum(path):
    digest=hashlib.sha256()
    with open(path,'rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):digest.update(chunk)
    return digest.hexdigest()


def integrity(connection):
    if connection.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise ValueError('SQLite integrity check failed')
    if connection.execute('PRAGMA foreign_key_check').fetchall():
        raise ValueError('SQLite foreign key check failed')


def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)


def backup(database, destination):
    destination=Path(destination).resolve()
    if destination.exists() or destination.with_suffix(destination.suffix+'.json').exists():
        raise FileExistsError('Backup destination exists')
    destination.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(prefix='.azella-backup-',dir=destination.parent)
    os.close(fd)
    temp=Path(temp)
    try:
        with closing(readonly(database)) as source, closing(sqlite3.connect(temp)) as target:
            source.backup(target)
            integrity(target)
        digest=checksum(temp)
        # Exclusive creation prevents accidental overwrite even with concurrent operators.
        fd=os.open(destination,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        with os.fdopen(fd,'wb') as target,temp.open('rb') as source:
            shutil.copyfileobj(source,target,length=1024*1024)
            target.flush()
            os.fsync(target.fileno())
        manifest={'sha256':digest,'integrity':'ok','created_at':datetime.now(timezone.utc).isoformat()}
        fd=os.open(destination.with_suffix(destination.suffix+'.json'),os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        with os.fdopen(fd,'w',encoding='utf-8') as target:
            json.dump(manifest,target,indent=2)
        return manifest
    finally:
        temp.unlink(missing_ok=True)


def restore(snapshot, destination):
    snapshot,destination=Path(snapshot).resolve(),Path(destination).resolve()
    if destination.exists() or any(Path(str(destination)+suffix).exists() for suffix in ('-wal','-shm','-journal')):
        raise FileExistsError('Restore only to an absent offline destination')
    manifest=json.loads(snapshot.with_suffix(snapshot.suffix+'.json').read_text(encoding='utf-8'))
    if checksum(snapshot) != manifest['sha256']:
        raise ValueError('Backup checksum mismatch')
    with closing(readonly(snapshot)) as source:
        integrity(source)
    # Reuse verified SQLite backup API, restoring to a new path only.
    backup(snapshot,destination)
    return destination


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation',choices=('backup','restore','check'))
    parser.add_argument('source')
    parser.add_argument('destination',nargs='?')
    args=parser.parse_args()
    try:
        if args.operation=='check':
            with closing(readonly(args.source)) as connection:
                integrity(connection)
        elif args.destination:
            (backup if args.operation=='backup' else restore)(args.source,args.destination)
        else:
            parser.error('Destination required')
    except (OSError,ValueError,sqlite3.Error,KeyError):
        parser.exit(2,'Backup operation failed; verify paths, integrity and checksum locally.\n')
    print(json.dumps({'operation':args.operation,'status':'ok'}))


if __name__=='__main__':
    main()



def before_rc_upgrade(database):
    """Snapshot existing DB once before adding RC tables. Memory DBs are excluded."""
    if str(database).startswith('file:azella-memory-') or str(database)==':memory:':return None
    path=Path(database)
    if not path.exists() or path.stat().st_size==0:return None
    with closing(readonly(path)) as db:
        tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if {'companion_preferences','companion_memory','companion_input','azella_roles','recipe_ui_input'}<=tables:return None
    import uuid
    folder=path.parent/'backups'
    if folder.is_symlink():raise ValueError('Backup directory cannot be a symlink')
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    destination=folder/('pre-rc-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')+'-'+uuid.uuid4().hex[:8]+'.sqlite3')
    backup(path,destination)
    return destination
