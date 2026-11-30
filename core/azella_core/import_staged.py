"""Offline classified catalog import. No Telegram or bot configuration dependencies."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path, PurePosixPath
import sqlite3
import tempfile

CATEGORIES = {'place', 'book', 'movie', 'series', 'recipe'}
SOURCE_SCHEMA = '''CREATE TABLE IF NOT EXISTS imported_sources (
    chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL REFERENCES items(id), PRIMARY KEY(chat_id,message_id))'''
STAGED_SCHEMA = '''CREATE TABLE IF NOT EXISTS staged_import_records (
    chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL REFERENCES items(id), source_json TEXT NOT NULL,
    PRIMARY KEY(chat_id,message_id))'''


def load_entries(input_path, photos_dir):
    rows = json.loads(Path(input_path).read_text(encoding='utf-8'))
    if not isinstance(rows, list):
        raise ValueError('Expected a classified JSON array')
    root = Path(photos_dir).resolve(strict=True)
    if not root.is_dir():
        raise ValueError('Photos directory must be an existing directory')
    entries = []
    for row in rows:
        if not isinstance(row, dict) or row.get('category') not in CATEGORIES:
            raise ValueError('Invalid classified category')
        if not isinstance(row.get('title'), str) or not row['title'].strip():
            raise ValueError('Missing title')
        mid = row.get('source_message_id')
        if type(mid) is not int or mid <= 0:
            raise ValueError('Invalid source message ID')
        payload = dict(row)
        if row['category'] == 'recipe':
            # Reuse the catalog's structured recipe contract; unknown source fields
            # survive normalization and the original row is retained separately.
            from azella_core.catalog import normalize
            payload = normalize('recipe', payload)
        if 'local_image' in row:
            value = row['local_image']
            if not isinstance(value, str) or not value or '\\' in value or '\x00' in value:
                raise ValueError('Invalid local image path')
            parts = PurePosixPath(value).parts
            if '..' in parts or '.' in value.split('/'):
                raise ValueError('Image path traversal')
            name = PurePosixPath(value).name
            suffix = Path(name).suffix.lower()
            # Staging creates exactly <source_message_id>.<image extension>.
            if suffix not in {'.jpg', '.jpeg', '.png', '.webp'} or name != f'{mid}{suffix}':
                raise ValueError('Image filename must match source message ID')
            if len(parts) > 1 and parts[-2] != 'photos' and Path(value).parent != root:
                raise ValueError('Unexpected image directory')
            candidate = root / name
            if candidate.is_symlink():
                raise ValueError('Symlink image is not allowed')
            image = candidate.resolve(strict=True)
            if not image.is_relative_to(root) or not image.is_file() or not 0 < image.stat().st_size <= 15_000_000:
                raise ValueError('Invalid server image')
            payload['local_image'] = str(image)
        entries.append((row, payload))
    return entries


def duplicate(a, b):
    if a['category']==b['category']=='recipe':return False
    if a['category'] != b['category']:
        return False
    for field in ('external_id', 'map_url'):
        if a.get(field) and a[field] == b.get(field):
            return True
    if a['title'].strip().casefold() != b['title'].strip().casefold():
        return False
    if a['category'] in {'movie', 'series'}:
        return str(a.get('year', '')) == str(b.get('year', ''))
    if a['category'] == 'book':
        # Missing author in a legacy entry must not bypass title detection.
        return not a.get('author') or not b.get('author') or str(a['author']).strip().casefold() == str(b['author']).strip().casefold()
    return True


def backup_database(database):
    database = Path(database).resolve()
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    with tempfile.NamedTemporaryFile(prefix=database.name + '.backup-' + stamp + '-', dir=database.parent, delete=False) as file:
        backup = Path(file.name)
    try:
        with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True) as source:
            with sqlite3.connect(backup) as target:
                source.backup(target)
                if target.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('Backup integrity check failed')
    except BaseException:
        backup.unlink(missing_ok=True)
        raise
    return str(backup)


def import_staged(database, input_path, photos_dir, chat_id, *, dry_run=True):
    if type(chat_id) is not int or chat_id >= 0:
        raise ValueError('Specify a negative numeric Telegram chat ID')
    entries = load_entries(input_path, photos_dir)
    database = Path(database).resolve(strict=True)
    mode = 'ro' if dry_run else 'rw'
    db = sqlite3.connect(database.as_uri() + '?mode=' + mode, uri=True, timeout=30)
    report = {'scanned': len(entries), 'added': 0, 'duplicates': 0, 'categories': {}, 'dry_run': dry_run, 'backup': None}
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN' if dry_run else 'BEGIN IMMEDIATE')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        existing = []
        for ident, category, title, raw in db.execute('SELECT id,category,title,payload FROM items'):
            payload = json.loads(raw)
            payload.update(category=category, title=title)
            existing.append((ident, payload))
        sources = {}
        for table in ('imported_sources', 'publications'):
            if table in tables:
                for cid, mid, iid in db.execute(f'SELECT chat_id,message_id,item_id FROM {table}'):
                    sources[(cid, mid)] = iid
        reserved = set()
        for table in ('submissions', 'publication_sources'):
            if table in tables:
                reserved.update(db.execute(f'SELECT source_chat_id,source_message_id FROM {table}'))
        if 'submissions' in tables:
            for category, raw in db.execute("SELECT category,payload FROM submissions WHERE status IN ('pending','review','publishing')"):
                payload = json.loads(raw)
                payload['category'] = category
                existing.append((None, payload))
        if not dry_run:
            # The writer lock prevents another writer changing the DB during backup/import.
            report['backup'] = backup_database(database)
            db.execute(SOURCE_SCHEMA)
            db.execute(STAGED_SCHEMA)
        counts = Counter()
        for source, payload in entries:
            key = (chat_id, source['source_message_id'])
            if 'source_chat_id' in source and source['source_chat_id'] != chat_id:
                raise ValueError('Source chat ID conflicts with --chat-id')
            iid = sources.get(key)
            is_dup = key in sources or key in reserved
            if is_dup:
                report['duplicates'] += 1
            else:
                report['added'] += 1
                counts[payload['category']] += 1
                if not dry_run:
                    iid = db.execute('INSERT INTO items(category,title,payload) VALUES(?,?,?)', (payload['category'], payload['title'], json.dumps(payload, ensure_ascii=False))).lastrowid
                else:
                    iid = -report['added']
                existing.append((iid, payload))
            reserved.add(key)
            if iid is not None:
                sources[key] = iid
                if not dry_run:
                    db.execute('INSERT OR IGNORE INTO imported_sources VALUES(?,?,?)', (*key, iid))
                    db.execute('INSERT OR IGNORE INTO staged_import_records VALUES(?,?,?,?)', (*key, iid, json.dumps(source, ensure_ascii=False)))
        report['categories'] = dict(counts)
        if dry_run:
            db.rollback()
        else:
            db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--photos-dir', type=Path, required=True, help='Existing validated server media directory; photos must already be deployed here')
    parser.add_argument('--chat-id', type=int, required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--dry-run', action='store_true', help='Read-only preview (default)')
    modes.add_argument('--apply', action='store_true', help='Back up and atomically import')
    args = parser.parse_args()
    try:
        report = import_staged(args.database, args.input, args.photos_dir, args.chat_id, dry_run=not args.apply)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f'Import failed: {exc}\n')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
