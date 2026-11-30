"""Reversible global-library deletion, version comparison and conservative expiry."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import os

RETENTION_DAYS = 30
LOG = logging.getLogger('studio')


def retention_days():
    try:
        value = int(os.getenv('STUDIO_RECYCLE_RETENTION_DAYS', str(RETENTION_DAYS)))
    except ValueError:
        raise ValueError('Срок хранения корзины: 1–3650 дней') from None
    if not 1 <= value <= 3650:
        raise ValueError('Срок хранения корзины: 1–3650 дней')
    return value


def listing(repo, *, offset=0, limit=100):
    limit, offset = max(1, min(200, int(limit))), max(0, int(offset))
    with repo.connection() as db:
        rows = db.execute("""SELECT 'item' AS kind,id,title AS name,trashed_at,revision FROM studio_items WHERE trashed_at IS NOT NULL
            UNION ALL SELECT 'category',id,name,trashed_at,NULL FROM studio_categories WHERE trashed_at IS NOT NULL
            ORDER BY trashed_at DESC,kind,id LIMIT %s OFFSET %s""", (limit + 1, offset)).fetchall()
    return dict(rows=rows[:limit], has_more=len(rows) > limit, offset=offset,
                retention_days=retention_days(), purge_enabled=os.getenv('STUDIO_RECYCLE_PURGE_ENABLED', 'false') == 'true')


def _table(kind):
    if kind not in ('item', 'category'):
        raise ValueError('Неверный тип записи корзины')
    return 'studio_items' if kind == 'item' else 'studio_categories'


def change(repo, actor, kind, ident, operation, *, revision=None, confirmed=False):
    if confirmed is not True:
        raise ValueError('Подтверди изменение корзины')
    if operation not in ('trash', 'restore'):
        raise ValueError('Неизвестная операция корзины')
    table, ident = _table(kind), int(ident)
    with repo.connection() as db:
        # Serialize category parent/child checks and item lifecycle transitions.
        db.execute('SELECT pg_advisory_xact_lock(1891700142)')
        if kind == 'item' and operation == 'trash':
            # Queue claims lock posts before the item guard; use the same order.
            db.execute('SELECT id FROM studio_posts WHERE item_id=%s FOR UPDATE', (ident,)).fetchall()
        row = db.execute('SELECT * FROM ' + table + ' WHERE id=%s FOR UPDATE', (ident,)).fetchone()
        if not row:
            raise ValueError('Запись недоступна')
        if operation == 'trash' and row['trashed_at'] is not None:
            return dict(ok=True, unchanged=True)
        if operation == 'restore' and row['trashed_at'] is None:
            return dict(ok=True, unchanged=True)
        if kind == 'item':
            if type(revision) is not int or row['revision'] != revision:
                raise ValueError('Карточка изменилась. Обнови страницу.')
            if operation == 'trash':
                posts = db.execute('SELECT id,status FROM studio_posts WHERE item_id=%s FOR UPDATE', (ident,)).fetchall()
                if any(post['status'] in ('sending', 'uncertain') for post in posts):
                    raise ValueError('Сначала сверь неподтверждённую отправку этой карточки')
            snapshot = dict(row)
            snapshot['tags'] = [r['name'] for r in db.execute('SELECT t.name FROM studio_tags t JOIN studio_item_tags it ON it.tag_id=t.id WHERE it.item_id=%s ORDER BY t.name', (ident,))]
            snapshot['category_ids'] = [r['category_id'] for r in db.execute('SELECT category_id FROM studio_item_categories WHERE item_id=%s ORDER BY category_id', (ident,))]
            db.execute('INSERT INTO studio_item_versions(item_id,revision,snapshot,user_id) VALUES(%s,%s,%s::jsonb,%s)',
                       (ident, row['revision'], json.dumps(snapshot, default=str), actor))
            if operation == 'trash':
                db.execute('UPDATE studio_items SET trashed_at=now(),trash_previous_archived=archived,archived=true,revision=revision+1,updated_at=now() WHERE id=%s', (ident,))
                db.execute("UPDATE studio_posts SET status='cancelled',approved_by=NULL,scheduled_at=NULL WHERE item_id=%s AND status IN ('draft','approved','scheduled','failed')", (ident,))
            else:
                db.execute('UPDATE studio_items SET trashed_at=NULL,archived=COALESCE(trash_previous_archived,false),trash_previous_archived=NULL,revision=revision+1,updated_at=now() WHERE id=%s', (ident,))
        else:
            if operation == 'trash':
                if db.execute('SELECT 1 FROM studio_categories WHERE parent_id=%s AND trashed_at IS NULL LIMIT 1', (ident,)).fetchone():
                    raise ValueError('Сначала перемести или убери в корзину дочерние категории')
                db.execute('UPDATE studio_categories SET trashed_at=now() WHERE id=%s', (ident,))
            else:
                if row['parent_id'] and db.execute('SELECT 1 FROM studio_categories WHERE id=%s AND trashed_at IS NOT NULL', (row['parent_id'],)).fetchone():
                    raise ValueError('Сначала восстанови родительскую категорию')
                db.execute('UPDATE studio_categories SET trashed_at=NULL WHERE id=%s', (ident,))
        repo.audit(db, actor, 'recycle_' + operation, {'kind': kind, 'id': ident, 'outcome': 'ok'})
    return dict(ok=True)


def _flat(value, prefix=''):
    if isinstance(value, dict):
        result = {}
        for key, nested in value.items():
            path = (prefix + '.' if prefix else '') + key
            result.update(_flat(nested, path))
        return result
    return {prefix: value}


def compare(repo, ident, version):
    """Field-level diff for an existing historical version, including trashed cards."""
    with repo.connection() as db:
        current = db.execute('SELECT * FROM studio_items WHERE id=%s', (int(ident),)).fetchone()
        previous = db.execute('SELECT * FROM studio_item_versions WHERE id=%s AND item_id=%s', (int(version), int(ident))).fetchone()
        if not current or not previous:
            raise ValueError('Версия недоступна')
        current['tags'] = [r['name'] for r in db.execute('SELECT t.name FROM studio_tags t JOIN studio_item_tags it ON it.tag_id=t.id WHERE it.item_id=%s ORDER BY t.name', (ident,))]
        current['category_ids'] = [r['category_id'] for r in db.execute('SELECT category_id FROM studio_item_categories WHERE item_id=%s ORDER BY category_id', (ident,))]
    keys = ('title', 'kind', 'description', 'attributes', 'sources', 'tags', 'category_ids', 'archived', 'editorial_state')
    before, after = (_flat({key: row.get(key) for key in keys}) for row in (previous['snapshot'], current))
    fields = sorted(before.keys() | after.keys())
    return dict(item_id=int(ident), version=previous['revision'], author=previous['user_id'], timestamp=previous['created_at'],
                changes=[dict(field=key, before=before.get(key), after=after.get(key)) for key in fields if before.get(key) != after.get(key)])


def versions(repo, ident):
    return repo.query('SELECT id,revision,user_id,created_at FROM studio_item_versions WHERE item_id=%s ORDER BY revision DESC LIMIT 100', (int(ident),))


def _referenced(db, table, ident, *, ignore_versions=False):
    """Inspect all FK references, including future tables; never cascade a purge."""
    from psycopg import sql
    refs = db.execute("""SELECT n.nspname AS schema,c.relname AS table,a.attname AS column
        FROM pg_constraint fk JOIN pg_class c ON c.oid=fk.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace
        CROSS JOIN LATERAL unnest(fk.conkey) k(attnum)
        JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.attnum
        WHERE fk.contype='f' AND fk.confrelid=%s::regclass""", (table,)).fetchall()
    for ref in refs:
        if ignore_versions and ref['table'] == 'studio_item_versions':
            continue
        found = db.execute(sql.SQL('SELECT 1 FROM {}.{} WHERE {}=%s LIMIT 1').format(
            sql.Identifier(ref['schema']), sql.Identifier(ref['table']), sql.Identifier(ref['column'])), (ident,)).fetchone()
        if found:
            return True
    return False


def purge_expired(repo, actor=None, *, limit=50):
    """Opt-in maintenance. Preserve synced, linked, published and media-backed rows."""
    if os.getenv('STUDIO_RECYCLE_PURGE_ENABLED', 'false') != 'true':
        return dict(enabled=False, purged=0, skipped=0)
    limit = max(1, min(100, int(limit)))
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days())
    purged = skipped = 0
    with repo.connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(1891700142)')
        for table, kind in (('studio_items', 'item'), ('studio_categories', 'category')):
            rows = db.execute('SELECT * FROM ' + table + ' WHERE trashed_at<%s ORDER BY trashed_at,id FOR UPDATE SKIP LOCKED LIMIT %s', (cutoff, limit)).fetchall()
            for row in rows:
                if row.get('legacy_id') is not None or _referenced(db, table, row['id'], ignore_versions=kind == 'item'):
                    skipped += 1
                    continue
                if kind == 'item':
                    db.execute('DELETE FROM studio_item_versions WHERE item_id=%s', (row['id'],))
                db.execute('DELETE FROM ' + table + ' WHERE id=%s', (row['id'],))
                repo.audit(db, actor, 'recycle_purged', {'kind': kind, 'id': row['id'], 'outcome': 'ok'})
                purged += 1
    return dict(enabled=True, purged=purged, skipped=skipped)


async def worker(repo):
    while True:
        try:
            if os.getenv('STUDIO_RECYCLE_PURGE_ENABLED', 'false') == 'true':
                await asyncio.to_thread(purge_expired, repo)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('recycle_purge_failed %s', type(exc).__name__)
        await asyncio.sleep(3600)
