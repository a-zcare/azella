"""Studio management: serve, migrate, create-user, import-legacy."""
import argparse
import getpass
import json
import os
from pathlib import Path
import uuid

from dotenv import load_dotenv
from azella.studio.repository import Repository


def import_legacy(repo, database, destination):
    from azella.backup import backup, readonly, integrity
    from contextlib import closing
    snapshot = Path(destination) / ('pre-studio-' + uuid.uuid4().hex + '.sqlite3')
    backup(database, snapshot)
    with closing(readonly(snapshot)) as source:
        integrity(source)
        rows = source.execute('SELECT id,category,title,payload FROM items ORDER BY id').fetchall()
    # Validate everything before opening a write transaction. Original payloads are preserved.
    from azella.studio.domain import validate_item
    prepared = []
    for ident, kind, title, payload in rows:
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError('Invalid legacy payload')
        prepared.append((ident, validate_item(dict(kind=kind, title=title,
                        description=str(data.get('description', '')), attributes=data,
                        tags=data.get('tags', [])))))
    with repo.connection() as target:
        target.execute('SELECT pg_advisory_xact_lock(1891700124)')
        inserted = 0
        for ident, item in prepared:
            # Previously migrated IDs are never silently overwritten.
            if target.execute('SELECT 1 FROM studio_items WHERE legacy_id=%s', (ident,)).fetchone():
                continue
            if target.execute('SELECT 1 FROM studio_deleted_identities WHERE identity=%s OR legacy_id=%s',(item['identity'],ident)).fetchone():continue
            projection=item['attributes'].get('_studio_id')
            if projection is not None and not target.execute('SELECT 1 FROM studio_items WHERE id=%s',(projection,)).fetchone():continue
            target.execute('INSERT INTO studio_types(name) VALUES(%s) ON CONFLICT DO NOTHING', (item['kind'],))
            inserted += repo._put(target, item, legacy_id=ident,preserve_duplicates=True) is not None
        repo.audit(target, None, 'legacy_catalog_imported', {'source_rows': len(rows), 'inserted': inserted,
                                                           'snapshot': snapshot.name})
    return {'snapshot': str(snapshot), 'source_rows': len(rows), 'inserted': inserted,
            'skipped_existing_or_duplicates': len(rows) - inserted}


def main():
    load_dotenv(Path.cwd() / '.env')
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    serve = commands.add_parser('serve')
    serve.add_argument('--host', default='127.0.0.1')
    serve.add_argument('--port', type=int, default=8080)
    commands.add_parser('migrate')
    preflight=commands.add_parser('preflight')
    preflight.add_argument('--strict',action='store_true',help='Exit 2 when local setup checks fail; never changes data')
    commands.add_parser('sync')
    commands.add_parser('backup')
    key=commands.add_parser('create-backup-key');key.add_argument('path')
    for command in ('encrypt-backup','decrypt-backup'):
        crypto=commands.add_parser(command);crypto.add_argument('source');crypto.add_argument('destination');crypto.add_argument('--key-file',required=True)
    local_media = commands.add_parser('import-local-media')
    local_media.add_argument('--root', required=True)
    check=commands.add_parser('verify-backup');check.add_argument('folder')
    recover=commands.add_parser('restore-backup');recover.add_argument('folder');recover.add_argument('--media',required=True);recover.add_argument('--sqlite',required=True)
    user = commands.add_parser('create-user')
    user.add_argument('username')
    user.add_argument('--role', choices=('admin', 'editor', 'viewer'), default='admin')
    legacy = commands.add_parser('import-legacy')
    legacy.add_argument('--database', default=os.getenv('DATABASE_PATH', 'data/azella.sqlite3'))
    legacy.add_argument('--backups', default='data/backups')
    args = parser.parse_args()
    if args.command=='create-backup-key':
        from azella.backup_crypto import generate_key
        generate_key(args.path)
        print(json.dumps({'created':True,'key_file':args.path}));return
    if args.command in ('encrypt-backup','decrypt-backup'):
        from azella.backup_crypto import encrypt_bundle,decrypt_bundle
        operation=encrypt_bundle if args.command=='encrypt-backup' else decrypt_bundle
        print(json.dumps({'path':str(operation(args.source,args.destination,args.key_file))}));return
    if args.command=='verify-backup':
        from azella.studio.operations import verify_bundle
        print(json.dumps(verify_bundle(args.folder)));return
    if args.command=='restore-backup':
        from azella.studio.operations import restore_bundle
        target=os.getenv('STUDIO_RESTORE_DATABASE_URL')
        if not target:parser.error('Set STUDIO_RESTORE_DATABASE_URL to a new empty database')
        print(json.dumps(restore_bundle(args.folder,target,args.media,args.sqlite)));return
    if args.command=='preflight':
        from azella.studio.preflight import report
        result=report()
        print(json.dumps(result,ensure_ascii=False,indent=2))
        if args.strict and result['setup_issues']:raise SystemExit(2)
        return
    repo = Repository(os.getenv('STUDIO_DATABASE_URL'))
    if args.command == 'serve':
        from aiohttp import web
        from azella.studio.server import create_app
        import logging
        logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s %(message)s')
        # Never let HTTP client logs expose bot-token URLs.
        logging.getLogger('httpx').setLevel(logging.WARNING)
        logging.getLogger('httpcore').setLevel(logging.WARNING)
        web.run_app(create_app(repo, publish=os.getenv('STUDIO_PUBLISHING_ENABLED', 'false') == 'true'),
                    host=args.host, port=args.port, access_log=None)
        return
    # Backups must capture the old schema before candidate migrations.
    if args.command != 'backup':repo.migrate()
    if args.command == 'create-user':
        password = getpass.getpass('Password (12–256 characters): ')
        if password != getpass.getpass('Repeat password: '):
            parser.error('Passwords do not match')
        print(json.dumps({'id': repo.create_user(args.username, password, args.role)}))
    elif args.command == 'import-legacy':
        print(json.dumps(import_legacy(repo, args.database, args.backups)))
    elif args.command=='import-local-media':
        from azella.studio.media import import_local_media
        print(json.dumps(import_local_media(repo,args.root,os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'))))
    elif args.command=='sync':
        from azella.studio.sync import sync_once
        print(json.dumps(sync_once(repo,os.getenv('DATABASE_PATH','data/azella.sqlite3'))))
    elif args.command=='backup':
        from azella.studio.operations import backup_bundle
        print(json.dumps({'folder':str(backup_bundle(repo,os.getenv('STUDIO_BACKUP_DIRECTORY','data/backups/studio'),os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'),os.getenv('DATABASE_PATH','data/azella.sqlite3'))),'verified':True}))
    else:
        print('Migrations applied')


if __name__ == '__main__':
    main()
