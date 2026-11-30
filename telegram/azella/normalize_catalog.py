"""Idempotent historical normalization. No Telegram calls, never posts history."""
import argparse
import asyncio
from collections import Counter
import json
from pathlib import Path
import sqlite3

from azella_core.catalog import CATALOG_DDL, CHANGE_INSERT, change_values, encoded, normalize, safe_enrich, duplicate
from azella_core.import_staged import backup_database
from azella.media import MediaError, photo_for


def snapshot(db):
    return [tuple(r) for r in db.execute('SELECT id,category,title,payload FROM items ORDER BY id')]


async def normalize_database(database, *, dry_run=True, media_dir=None, online=False, chat_id=None, expected_count=None):
    path = Path(database).resolve(strict=True)
    if chat_id is not None and (type(chat_id) is not int or chat_id >= 0):
        raise ValueError('Source chat ID must be negative')
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as reader:
        reader.execute('BEGIN')
        rows = snapshot(reader)
        if expected_count is not None and len(rows) != expected_count:
            raise ValueError(f'Expected {expected_count} catalog entries; found {len(rows)}')
        tables = {r[0] for r in reader.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        fingerprints = {r[0] for r in reader.execute('SELECT fingerprint FROM catalog_changes')} if 'catalog_changes' in tables else set()
        legacy_sources = []
        if 'publication_sources' in tables and 'publications' in tables:
            legacy_sources.extend(reader.execute('''SELECT s.source_chat_id,s.source_message_id,p.item_id FROM publication_sources s
                JOIN publications p ON p.chat_id=s.source_chat_id AND p.message_id=s.published_message_id
                WHERE s.source_chat_id IS NOT NULL AND s.source_message_id IS NOT NULL'''))
        if 'submissions' in tables and 'audit_log' in tables:
            for (details,) in reader.execute("SELECT details FROM audit_log WHERE action='submission_published'"):
                data = json.loads(details)
                source = reader.execute('SELECT source_chat_id,source_message_id FROM submissions WHERE id=?', (data.get('submission_id'),)).fetchone()
                if source and data.get('item_id') is not None:
                    legacy_sources.append((*source, data['item_id']))
        existing_sources = dict(((r[0], r[1]), r[2]) for r in reader.execute('SELECT chat_id,message_id,item_id FROM imported_sources')) if 'imported_sources' in tables else {}
    report = {'total': len(rows), 'changed': 0, 'unchanged': 0, 'review_candidates': 0,
              'source_mappings_added': 0, 'categories': dict(Counter(r[1] for r in rows)),
              'media_errors': [], 'dry_run': dry_run, 'backup': None}
    plan = []
    all_sources = dict(existing_sources)
    for ident, category, title, raw in rows:
        original = json.loads(raw)
        payload = normalize(category, original, title)
        suggestions, note = {}, ''
        if online:
            result = await safe_enrich(category, payload)
            enriched = normalize(category, result.payload)
            creates_duplicate = any(
                other_id != ident
                and duplicate(enriched, json.loads(other_raw) | {'category': other_category, 'title': other_title})
                and not duplicate(payload, json.loads(other_raw) | {'category': other_category, 'title': other_title})
                for other_id, other_category, other_title, other_raw in rows)
            suggestions, note = dict(result.suggestions), result.note
            if creates_duplicate:
                suggestions.update({k: v for k, v in enriched.items() if v != payload.get(k)})
                note = 'duplicate_identity:' + note
            else:
                payload = enriched
        try:
            photo_for(payload, media_dir)
        except MediaError:
            report['media_errors'].append({'id': ident, 'reason': 'invalid_or_unconfigured_media'})
        changed = payload != original or title != payload['title']
        report['changed' if changed else 'unchanged'] += 1
        target = {'item_id': ident, 'submission_id': None, 'category': category,
                  'title': payload['title'] if changed else title, 'payload': encoded(payload) if changed else raw}
        review = None
        if suggestions:
            review = change_values(target, category, normalize(category, payload | suggestions), 'provider_review:' + note)
            if review[-1] not in fingerprints:
                report['review_candidates'] += 1
        cid = payload.get('source_chat_id', chat_id)
        mid = payload.get('source_message_id')
        if cid is not None and mid is not None:
            if type(cid) is not int or cid >= 0 or type(mid) is not int or mid <= 0:
                raise ValueError('Invalid source reference for item ' + str(ident))
            legacy_sources.append((cid, mid, ident))
        plan.append((ident, category, title, raw, payload, changed, review))
    valid_ids = {r[0] for r in rows}
    for cid, mid, iid in legacy_sources:
        if iid not in valid_ids:
            raise ValueError('Source mapping refers to a missing item')
        key = (cid, mid)
        if key in all_sources and all_sources[key] != iid:
            raise ValueError('Conflicting source-message mappings')
        all_sources[key] = iid
    for (cid, mid), iid in all_sources.items():
        if type(cid) is not int or cid >= 0 or type(mid) is not int or mid <= 0 or iid not in valid_ids:
            raise ValueError('Invalid existing source-message mapping')
    report['source_mappings_added'] = len(all_sources) - len(existing_sources)
    if dry_run:
        return report
    if report['media_errors']:
        raise ValueError('Media validation failed; configure --media-dir and review the dry-run report')
    db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=30)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        if snapshot(db) != rows:
            raise ValueError('Catalog changed during planning; run normalization again')
        report['backup'] = backup_database(path)
        for statement in CATALOG_DDL:
            db.execute(statement)
        # Source mapping changes made by an importer during online planning are also checked.
        for key, iid in all_sources.items():
            current = db.execute('SELECT item_id FROM imported_sources WHERE chat_id=? AND message_id=?', key).fetchone()
            if current and current[0] != iid:
                raise ValueError('Source mapping changed during planning')
            db.execute('INSERT OR IGNORE INTO imported_sources VALUES(?,?,?)', (*key, iid))
        for ident, category, title, raw, payload, changed, review in plan:
            if changed:
                db.execute('''INSERT INTO catalog_versions(item_id,category,title,payload,reason)
                    VALUES(?,?,?,?,?)''', (ident, category, title, raw, 'normalize_v12'))
                db.execute('UPDATE items SET title=?,payload=? WHERE id=?', (payload['title'], encoded(payload), ident))
            if review:
                db.execute(CHANGE_INSERT, review)
        db.execute('INSERT INTO audit_log(action,details) VALUES(?,?)', ('catalog_normalized_v12', encoded({k: v for k, v in report.items() if k != 'backup'})))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--media-dir', type=Path, help='Allowlisted directory containing existing local photos')
    parser.add_argument('--chat-id', type=int, help='Explicit source chat for legacy payloads with message IDs but no chat ID')
    parser.add_argument('--expected-count', type=int, help='Abort if the catalog count differs from the reviewed count')
    parser.add_argument('--enrich', action='store_true', help='Opt in to provider requests; conflicts require admin review')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='Read-only planning (default)')
    mode.add_argument('--apply', action='store_true', help='Back up and atomically normalize')
    args = parser.parse_args()
    try:
        result = asyncio.run(normalize_database(args.database, dry_run=not args.apply, media_dir=args.media_dir,
                                              online=args.enrich, chat_id=args.chat_id, expected_count=args.expected_count))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f'Normalization failed: {type(exc).__name__}: {exc}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
