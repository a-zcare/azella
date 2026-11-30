"""Small, isolated SQLite transactions for catalog changes and source tracking."""
from contextlib import contextmanager
import json
import sqlite3
import time
from pathlib import Path

from azella_core.catalog import CHANGE_INSERT, change_values, duplicate, encoded

# SQLite's default rollback-journal mode is preserved.  Keep each lock wait
# short, then retry only transaction acquisition/commit: the transaction body
# is never replayed, so callers may safely contain non-idempotent SQL writes.
BUSY_TIMEOUT_MS = 250
BUSY_RETRIES = 5
BUSY_DEADLINE_SECONDS = 3.1
BUSY_BACKOFF_SECONDS = (0.05, 0.1, 0.2, 0.4, 0.8)


def is_busy_error(exc):
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, 'sqlite_errorcode', None)
    if isinstance(code, int) and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return True
    name = getattr(exc, 'sqlite_errorname', '')
    return name.startswith(('SQLITE_BUSY', 'SQLITE_LOCKED'))


def sqlite_error_label(exc):
    """Return non-sensitive SQLite diagnostics for operational logs."""
    if not isinstance(exc, sqlite3.Error):
        return type(exc).__name__
    code = getattr(exc, 'sqlite_errorcode', None)
    name = getattr(exc, 'sqlite_errorname', None)
    if is_busy_error(exc):
        return f'SQLiteBusy(code={code},name={name or "SQLITE_BUSY"})'
    return type(exc).__name__


def _retry_lock(operation):
    deadline = time.monotonic() + BUSY_DEADLINE_SECONDS
    for attempt in range(BUSY_RETRIES + 1):
        try:
            return operation()
        except sqlite3.OperationalError as exc:
            if not is_busy_error(exc) or attempt == BUSY_RETRIES:
                raise
            delay = BUSY_BACKOFF_SECONDS[min(attempt, len(BUSY_BACKOFF_SECONDS) - 1)]
            # Stop further acquisition/commit retries after scheduler or I/O
            # delays consume the budget; never replay a transaction body.
            if deadline-time.monotonic() <= delay+BUSY_TIMEOUT_MS/1000:
                raise
            time.sleep(delay)
            if time.monotonic() >= deadline:
                raise


def connect(path, *, readonly=False):
    if str(path).startswith('file:azella-memory-'):
        uri = str(path)
    else:
        uri = Path(path).resolve(strict=True).as_uri() + ('?mode=ro' if readonly else '?mode=rw')
    db = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    db.execute(f'PRAGMA busy_timeout={BUSY_TIMEOUT_MS}')
    db.row_factory = sqlite3.Row
    return db


@contextmanager
def reading(path):
    db = connect(path, readonly=True)
    try:
        yield db
    finally:
        db.close()


@contextmanager
def transaction(path):
    db = connect(path)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        _retry_lock(lambda: db.execute('BEGIN IMMEDIATE'))
        yield db
        _retry_lock(db.commit)
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def source_item_ids(db, chat_id, message_id):
    ids = {r[0] for r in db.execute('SELECT item_id FROM imported_sources WHERE chat_id=? AND message_id=?', (chat_id, message_id))}
    ids.update(r[0] for r in db.execute('SELECT item_id FROM publications WHERE chat_id=? AND message_id=?', (chat_id, message_id)))
    ids.update(r[0] for r in db.execute('''SELECT p.item_id FROM publication_sources s JOIN publications p
        ON p.chat_id=s.source_chat_id AND p.message_id=s.published_message_id
        WHERE s.source_chat_id=? AND s.source_message_id=?''', (chat_id, message_id)))
    # Legacy manual publications stored submission/item links in their audit details.
    for row in db.execute('''SELECT a.details FROM audit_log a WHERE a.action='submission_published'
        AND EXISTS (SELECT 1 FROM submissions s WHERE s.source_chat_id=?
                    AND s.source_message_id=? AND s.status='published')''', (chat_id, message_id)):
        details = json.loads(row[0])
        found = db.execute('SELECT 1 FROM submissions WHERE id=? AND source_chat_id=? AND source_message_id=?',
                           (details.get('submission_id'), chat_id, message_id)).fetchone()
        if found and details.get('item_id') is not None:
            ids.add(details['item_id'])
    if len(ids) > 1:
        raise ValueError('Conflicting source-message mappings')
    return ids


def source_target(path, chat_id, message_id):
    with reading(path) as db:
        ids = source_item_ids(db, chat_id, message_id)
        if ids:
            row = db.execute('SELECT * FROM items WHERE id=?', (next(iter(ids)),)).fetchone()
            if row is None:
                raise ValueError('Source mapping points to a missing catalog entry')
            return dict(row) | {'item_id': row['id'], 'submission_id': None}
        row = db.execute('SELECT * FROM submissions WHERE source_chat_id=? AND source_message_id=?', (chat_id, message_id)).fetchone()
        if row:
            return dict(row) | {'item_id': None, 'submission_id': row['id'], 'title': json.loads(row['payload'])['title']}
    return None


def is_duplicate(db, category, payload, exclude_item_id=None, exclude_submission_id=None):
    # Recipe names are never a deduplication rule. Source-message IDs still
    # protect against replay. Legacy blocking can be enabled explicitly.
    if category=='recipe':return False
    if category in ('movie','series','anime','book'):
        has_settings=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone()
        mode=db.execute("SELECT value FROM settings WHERE key='block_duplicates'").fetchone() if has_settings else None
        if not mode or mode[0]!='true':return False
    proposed = dict(payload, category=category)
    for row in db.execute('SELECT id,category,title,payload FROM items'):
        if row['id'] == exclude_item_id:
            continue
        existing = json.loads(row['payload']) | {'category': row['category'], 'title': row['title']}
        if duplicate(proposed, existing):
            return True
    for row in db.execute("SELECT id,category,payload FROM submissions WHERE status IN ('pending','review','publishing')"):
        if row['id'] == exclude_submission_id:
            continue
        if duplicate(proposed, json.loads(row['payload']) | {'category': row['category']}):
            return True
    return False


def queue_change(path, target, category, proposed, reason, *, chat_id=None, message_id=None, text=None, edit_at=None):
    values = change_values(target, category, proposed, reason, chat_id=chat_id, message_id=message_id, text=text, edit_at=edit_at)
    with transaction(path) as db:
        table = 'items' if target.get('item_id') is not None else 'submissions'
        ident = target.get('item_id') or target['submission_id']
        current = db.execute(f'SELECT * FROM {table} WHERE id=?', (ident,)).fetchone()
        if not current or current['payload'] != target['payload'] or current['category'] != target['category']:
            return None
        if table == 'submissions' and current['status'] not in ('pending', 'publishing'):
            return None
        if edit_at is not None:
            latest = db.execute('SELECT MAX(edit_at) FROM catalog_changes WHERE source_chat_id=? AND source_message_id=?', (chat_id, message_id)).fetchone()[0]
            if latest is not None and edit_at <= latest:
                return None
        cur = db.execute(CHANGE_INSERT, values)
        if not cur.rowcount:
            return None
        if edit_at is not None:
            db.execute("UPDATE catalog_changes SET status='superseded' WHERE source_chat_id=? AND source_message_id=? AND status='pending' AND id!=?", (chat_id, message_id, cur.lastrowid))
        db.execute('INSERT INTO audit_log(action,details) VALUES(?,?)', ('catalog_change_queued', encoded({'change_id': cur.lastrowid, 'reason': reason})))
        return cur.lastrowid


def list_changes(path, limit=10):
    with reading(path) as db:
        return [dict(r) for r in db.execute("SELECT * FROM catalog_changes WHERE status='pending' ORDER BY id LIMIT ?", (limit,))]


def decide_change(path, ident, approve, actor_id):
    with transaction(path) as db:
        change = db.execute('SELECT * FROM catalog_changes WHERE id=?', (ident,)).fetchone()
        if not change or change['status'] != 'pending':
            return 'processed'
        if not approve:
            db.execute("UPDATE catalog_changes SET status='rejected' WHERE id=?", (ident,))
            db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)', ('catalog_change_rejected', actor_id, encoded({'change_id': ident})))
            return 'rejected'
        if change['reason'].startswith('ambiguous_source_edit'):
            return 'ambiguous'
        table = 'items' if change['item_id'] is not None else 'submissions'
        target_id = change['item_id'] or change['submission_id']
        row = db.execute(f'SELECT * FROM {table} WHERE id=?', (target_id,)).fetchone()
        if not row or row['payload'] != change['base_payload'] or row['category'] != change['base_category'] or (table == 'items' and row['title'] != change['base_title']):
            db.execute("UPDATE catalog_changes SET status='superseded' WHERE id=?", (ident,))
            return 'stale'
        if table == 'submissions' and row['status'] != 'pending':
            return 'busy'
        payload = json.loads(change['payload'])
        if is_duplicate(db, change['category'], payload, change['item_id'], change['submission_id']):
            return 'duplicate'
        payload['verification'] = 'Одобрено вручную администратором'
        db.execute('''INSERT INTO catalog_versions(item_id,submission_id,category,title,payload,reason,actor_id)
            VALUES(?,?,?,?,?,?,?)''', (change['item_id'], change['submission_id'], row['category'], change['base_title'], row['payload'], 'approved_change:' + str(ident), actor_id))
        if table == 'items':
            db.execute('UPDATE items SET category=?,title=?,payload=? WHERE id=?', (change['category'], payload['title'], encoded(payload), target_id))
        else:
            db.execute('UPDATE submissions SET category=?,payload=? WHERE id=?', (change['category'], encoded(payload), target_id))
        db.execute("UPDATE catalog_changes SET status='approved' WHERE id=?", (ident,))
        db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)', ('catalog_change_approved', actor_id, encoded({'change_id': ident, 'item_id': change['item_id'], 'submission_id': change['submission_id']})))
        return 'approved'


def record_publication(path, submission_id, payload, chat_id, message_id, actor_id):
    """Commit catalog item, both source mappings and audit as one transaction."""
    with transaction(path) as db:
        row = db.execute("SELECT * FROM submissions WHERE id=? AND status='publishing'", (submission_id,)).fetchone()
        if not row or source_item_ids(db, row['source_chat_id'], row['source_message_id']):
            raise ValueError('Submission is already published or not claimed')
        if is_duplicate(db, row['category'], payload, exclude_submission_id=submission_id):
            raise ValueError('Duplicate publication')
        raw = encoded(payload)
        cur = db.execute('INSERT INTO items(category,title,payload) VALUES(?,?,?)', (row['category'], payload['title'], raw))
        item_id = cur.lastrowid
        db.execute('INSERT INTO publications(item_id,chat_id,message_id,topic_id) VALUES(?,?,?,?)', (item_id, chat_id, message_id, row['topic_id']))
        db.execute('INSERT INTO imported_sources(chat_id,message_id,item_id) VALUES(?,?,?)', (row['source_chat_id'], row['source_message_id'], item_id))
        original = json.loads(row['payload'])
        db.execute('''INSERT INTO publication_sources(submission_id,source_text,source_user_id,source_chat_id,source_message_id,published_message_id)
            VALUES(?,?,?,?,?,?)''', (submission_id, original.get('source_text') or row['payload'], row['user_id'], row['source_chat_id'], row['source_message_id'], message_id))
        db.execute("UPDATE submissions SET status='published' WHERE id=?", (submission_id,))
        db.execute('''UPDATE catalog_changes SET item_id=?,submission_id=NULL,base_category=?,base_title=?,base_payload=?
            WHERE submission_id=? AND status='pending' ''', (item_id, row['category'], payload['title'], raw, submission_id))
        db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)', ('submission_published', actor_id, encoded({'submission_id': submission_id, 'item_id': item_id, 'chat_id': chat_id, 'message_id': message_id})))
        return item_id


def replace_submission(path, ident, payload, user_id=None):
    with transaction(path) as db:
        row = db.execute("SELECT * FROM submissions WHERE id=? AND status='pending'", (ident,)).fetchone()
        if not row or (user_id is not None and row['user_id'] != user_id):
            return False
        old = json.loads(row['payload'])
        # User/admin corrections cannot rebind a source or silently discard imported media.
        merged = old | payload
        for key in ('source_chat_id', 'source_message_id', 'source_topic_id', 'source_text', 'local_image'):
            if key in old:
                merged[key] = old[key]
        from azella_core.catalog import normalize
        merged = normalize(row['category'], merged)
        if is_duplicate(db, row['category'], merged, exclude_submission_id=ident):
            return False
        if merged != old:
            db.execute('''INSERT INTO catalog_versions(submission_id,category,title,payload,reason,actor_id)
                VALUES(?,?,?,?,?,?)''', (ident, row['category'], old['title'], row['payload'], 'submission_corrected', user_id))
            db.execute('UPDATE submissions SET payload=? WHERE id=?', (encoded(merged), ident))
            db.execute("UPDATE catalog_changes SET status='superseded' WHERE submission_id=? AND status='pending'", (ident,))
        return True


def submit(path, user_id, category, payload, chat_id, message_id, topic_id):
    from azella_core.catalog import normalize
    payload = normalize(category, payload)
    with transaction(path) as db:
        if source_item_ids(db, chat_id, message_id) or db.execute('SELECT 1 FROM submissions WHERE source_chat_id=? AND source_message_id=?', (chat_id, message_id)).fetchone():
            return None
        if is_duplicate(db, category, payload):
            return None
        cur = db.execute('INSERT INTO submissions(user_id,category,payload,source_chat_id,source_message_id,topic_id) VALUES(?,?,?,?,?,?)',
                         (user_id, category, encoded(payload), chat_id, message_id, topic_id))
        return cur.lastrowid


def add_from_source(path, actor_id, category, payload, chat_id, message_id, topic_id):
    """Atomically add an explicitly authorized owner's source message to the catalog.

    The source mapping doubles as an idempotency key, so concurrent/replayed updates
    cannot create a second catalog item. This path does not create a submission or
    publish a Telegram message.
    """
    from azella_core.catalog import normalize
    payload = normalize(category, payload)
    with transaction(path) as db:
        existing = source_item_ids(db, chat_id, message_id)
        if existing:
            return next(iter(existing)), False
        if db.execute('SELECT 1 FROM submissions WHERE source_chat_id=? AND source_message_id=?',
                      (chat_id, message_id)).fetchone():
            return None, False
        if is_duplicate(db, category, payload):
            raise ValueError('Duplicate catalog item')
        cur = db.execute('INSERT INTO items(category,title,payload) VALUES(?,?,?)',
                         (category, payload['title'], encoded(payload)))
        item_id = cur.lastrowid
        db.execute('INSERT INTO imported_sources(chat_id,message_id,item_id) VALUES(?,?,?)',
                   (chat_id, message_id, item_id))
        db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)',
                   ('owner_submission_auto_approved', actor_id,
                    encoded({'item_id': item_id, 'category': category, 'chat_id': chat_id,
                             'message_id': message_id, 'topic_id': topic_id})))
        return item_id, True


def claim_submission(path, ident, expected_payload=None):
    with transaction(path) as db:
        row = db.execute("SELECT * FROM submissions WHERE id=? AND status='pending'", (ident,)).fetchone()
        if not row or (expected_payload is not None and row['payload'] != expected_payload):
            return False
        if db.execute("SELECT 1 FROM catalog_changes WHERE submission_id=? AND status='pending'", (ident,)).fetchone():
            return False
        if is_duplicate(db, row['category'], json.loads(row['payload']), exclude_submission_id=ident):
            return False
        db.execute("UPDATE submissions SET status='publishing' WHERE id=?", (ident,))
        return True


def pending_changes_for_submission(path, ident):
    with reading(path) as db:
        return bool(db.execute("SELECT 1 FROM catalog_changes WHERE submission_id=? AND status='pending'", (ident,)).fetchone())


def claim_scheduled_post(path, ident):
    """Reserve before Telegram I/O; uncertain sends require manual reconciliation.

    enabled=-1 is deliberately never retried automatically, including after restart.
    Uses the existing integer column, without a schema migration.
    """
    with transaction(path) as db:
        cur = db.execute("UPDATE scheduled_posts SET enabled=-1 WHERE id=? AND enabled=1 AND next_at<=datetime('now')", (ident,))
        if cur.rowcount:
            audit_details = encoded({'id': ident})
            db.execute('INSERT INTO audit_log(action,details) VALUES(?,?)', ('schedule_claimed', audit_details))
        return bool(cur.rowcount)


def add_item(path, category, payload):
    from azella_core.catalog import normalize
    payload = normalize(category, payload)
    with transaction(path) as db:
        if is_duplicate(db, category, payload):
            raise ValueError('Duplicate catalog item')
        cur = db.execute('INSERT INTO items(category,title,payload) VALUES(?,?,?)', (category, payload['title'], encoded(payload)))
        return cur.lastrowid


def finish_scheduled_post(path, ident):
    with transaction(path) as db:
        db.execute('UPDATE scheduled_posts SET enabled=0 WHERE id=? AND enabled=-1', (ident,))


def random_item(path, user_id, category):
    if category not in ('movie','series','book','place','recipe','anime'):
        raise ValueError('Invalid category')
    # Studio stores anime compatibly as movies in SQLite, with an explicit kind.
    anime = "(i.category='anime' OR json_extract(i.payload,'$._studio_kind')='anime' OR lower(COALESCE(json_extract(i.payload,'$.type'),'')) IN ('anime','аниме') OR instr(lower(COALESCE(json_extract(i.payload,'$.genres'),'')),'anime')>0 OR instr(COALESCE(json_extract(i.payload,'$.genres'),''),'аниме')>0 OR instr(COALESCE(json_extract(i.payload,'$.genres'),''),'Аниме')>0)"
    selected = "i.category IN ('movie','series','anime') AND " + anime if category=='anime' else 'i.category=?'
    params = (user_id,user_id) if category=='anime' else (user_id,user_id,category)
    with transaction(path) as db:
        row = db.execute("SELECT i.* FROM items i LEFT JOIN recommendations r ON r.item_id=i.id AND r.user_id=? LEFT JOIN statuses s ON s.item_id=i.id AND s.user_id=? WHERE CASE WHEN json_valid(i.payload) THEN ("+selected+") AND COALESCE(json_extract(i.payload,'$._studio_archived'),0)=0 ELSE false END AND r.item_id IS NULL AND COALESCE(s.status,'') NOT IN ('done','skip') ORDER BY RANDOM() LIMIT 1", params).fetchone()
        if row:
            db.execute('INSERT INTO recommendations(user_id,item_id) VALUES(?,?)', (user_id,row['id']))
        return dict(row) if row else None


def set_submission_status(path, ident, status):
    # A rejection/check arriving after a publication claim must never release it.
    with transaction(path) as db:
        cur=db.execute("UPDATE submissions SET status=? WHERE id=? AND status IN ('pending','review')", (status,ident))
        return bool(cur.rowcount)


def bind_topic(path, category, thread_id):
    with transaction(path) as db:
        db.execute('DELETE FROM topic_bindings WHERE category=? OR thread_id=?', (category,thread_id))
        db.execute('INSERT INTO topic_bindings(category,thread_id) VALUES(?,?)', (category,thread_id))
