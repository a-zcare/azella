"""Transactional, once-only identity/number upgrade. Never merges or rekeys records."""
import json
import uuid
from azella.studio.domain import validate_item

NAME = 'catalog-identity-numbers-v2'


def upgrade(db):
    db.execute('CREATE TABLE IF NOT EXISTS studio_data_migrations(name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now(), report JSONB NOT NULL)')
    if db.execute('SELECT 1 FROM studio_data_migrations WHERE name=%s', (NAME,)).fetchone():
        return
    rows = db.execute('SELECT * FROM studio_items ORDER BY id FOR UPDATE').fetchall()
    prepared, identities, collisions = [], {}, []
    for row in rows:
        item = validate_item(row)
        if item['identity'] in identities:
            collisions.append([identities[item['identity']], row['id']])
        identities[item['identity']] = row['id']
        prepared.append((row, item))
    if collisions:
        raise ValueError('Catalog migration requires duplicate review; no rows changed. Item IDs: ' + json.dumps(collisions[:20]))
    # Stage identities to avoid unique conflicts during a permutation. One transaction rolls back everything.
    prefix = 'migration:' + uuid.uuid4().hex + ':'
    db.execute('UPDATE studio_items SET identity=%s || id::text', (prefix,))
    changed = 0
    for row, item in prepared:
        different = row['attributes'] != item['attributes'] or row['identity'] != item['identity']
        if different:
            from azella.studio.content_tools import snapshot
            before = snapshot(db, row['id'])
            before['identity'] = row['identity']
            db.execute('INSERT INTO studio_item_versions(item_id,revision,snapshot,user_id) VALUES(%s,%s,%s::jsonb,NULL)',
                       (row['id'], row['revision'], json.dumps(before, default=str)))
            db.execute("UPDATE studio_items SET attributes=%s::jsonb,identity=%s,revision=revision+1,editorial_state='draft',updated_at=now() WHERE id=%s",
                       (json.dumps(item['attributes']), item['identity'], row['id']))
            changed += 1
        else:
            db.execute('UPDATE studio_items SET identity=%s WHERE id=%s', (item['identity'], row['id']))
    report = json.dumps({'scanned': len(rows), 'changed': changed, 'merged': 0, 'deleted': 0})
    db.execute('INSERT INTO studio_data_migrations(name,report) VALUES(%s,%s::jsonb)', (NAME, report))
    db.execute("INSERT INTO studio_audit(action,details) VALUES('catalog_normalized',%s::jsonb)", (report,))
