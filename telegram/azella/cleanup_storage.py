"""Metadata-only cleanup ledger. Never deletes catalog/source/history rows."""
import json
from azella_core.catalog_storage import transaction, reading

TEMPORARY = {'temporary_response', 'random_result', 'search_result', 'moderation_notice', 'command_confirmation', 'diagnostic_message', 'menu'}
DDL = (
    '''CREATE TABLE IF NOT EXISTS bot_message_cleanup (
        id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
        topic_id INTEGER, message_type TEXT NOT NULL, created_at TEXT NOT NULL,
        expires_at TEXT, status TEXT NOT NULL, deleted_at TEXT, last_error TEXT,
        attempt_count INTEGER NOT NULL DEFAULT 0, bot_id INTEGER NOT NULL,
        epoch TEXT NOT NULL, submission_id INTEGER, change_id INTEGER,
        retention_seconds INTEGER, next_attempt_at TEXT,
        UNIQUE(chat_id,message_id))''',
    'CREATE INDEX IF NOT EXISTS idx_cleanup_due ON bot_message_cleanup(status,expires_at,next_attempt_at)',
    '''CREATE TABLE IF NOT EXISTS cleanup_protected (
        chat_id INTEGER NOT NULL,message_id INTEGER NOT NULL,reason TEXT NOT NULL,
        PRIMARY KEY(chat_id,message_id))''',
    '''CREATE TABLE IF NOT EXISTS cleanup_runs (
        id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, run_date TEXT NOT NULL,
        trigger TEXT NOT NULL, started_at TEXT NOT NULL, completed_at TEXT,
        status TEXT NOT NULL, dry_run INTEGER NOT NULL, deleted INTEGER DEFAULT 0,
        errors INTEGER DEFAULT 0, candidates INTEGER DEFAULT 0)''',
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_cleanup_daily ON cleanup_runs(chat_id,run_date) WHERE trigger='automatic'",
    '''CREATE TABLE IF NOT EXISTS cleanup_lease (
        chat_id INTEGER PRIMARY KEY,owner TEXT NOT NULL,expires_at TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS cleanup_confirmations (
        token TEXT PRIMARY KEY,actor_id INTEGER NOT NULL,chat_id INTEGER NOT NULL,
        expires_at TEXT NOT NULL,ids TEXT NOT NULL,used INTEGER DEFAULT 0)''',
    '''CREATE TRIGGER IF NOT EXISTS cleanup_submission_done AFTER UPDATE OF status ON submissions
        WHEN NEW.status IN ('published','rejected') AND OLD.status NOT IN ('published','rejected')
        BEGIN UPDATE bot_message_cleanup SET expires_at=datetime('now','+' || retention_seconds || ' seconds')
        WHERE submission_id=NEW.id AND status='pending' AND expires_at IS NULL; END''',
    '''CREATE TRIGGER IF NOT EXISTS cleanup_change_done AFTER UPDATE OF status ON catalog_changes
        WHEN NEW.status IN ('approved','rejected','superseded') AND OLD.status='pending'
        BEGIN UPDATE bot_message_cleanup SET expires_at=datetime('now','+' || retention_seconds || ' seconds')
        WHERE change_id=NEW.id AND status='pending' AND expires_at IS NULL; END''',
)


def audit(db, action, details):
    db.execute('INSERT INTO audit_log(action,details) VALUES(?,?)', (action, json.dumps(details)))


def register(path, row):
    with transaction(path) as db:
        if row['message_type'] not in TEMPORARY | {'permanent_catalog', 'protected'}:
            raise ValueError('Unknown cleanup message type')
        if protected_reason(db, row):
            row = dict(row, status='protected', expires_at=None)
        elif active(db, row):
            row = dict(row, expires_at=None)
        if row['status']=='protected':
            db.execute("UPDATE bot_message_cleanup SET status='protected',message_type=?,expires_at=NULL WHERE chat_id=? AND message_id=? AND status!='deleted'", (row['message_type'],row['chat_id'],row['message_id']))
        elif row['message_type']=='menu':
            # Older builds registered menus as protected. An explicit menu
            # edit may safely reclassify that same bot-authored message unless
            # it is tied to a source, pin, or active user record.
            db.execute("""UPDATE bot_message_cleanup SET message_type='menu',created_at=?,
                expires_at=?,status='pending',last_error=NULL,epoch=?,retention_seconds=?
                WHERE chat_id=? AND message_id=? AND status='protected'
                AND NOT EXISTS (SELECT 1 FROM cleanup_protected p
                    WHERE p.chat_id=bot_message_cleanup.chat_id AND p.message_id=bot_message_cleanup.message_id)
                AND NOT EXISTS (SELECT 1 FROM publications p
                    WHERE p.chat_id=bot_message_cleanup.chat_id AND p.message_id=bot_message_cleanup.message_id)
                AND NOT EXISTS (SELECT 1 FROM imported_sources s
                    WHERE s.chat_id=bot_message_cleanup.chat_id AND s.message_id=bot_message_cleanup.message_id)
                AND NOT EXISTS (SELECT 1 FROM submissions s
                    WHERE s.source_chat_id=bot_message_cleanup.chat_id AND s.source_message_id=bot_message_cleanup.message_id)
                AND NOT EXISTS (SELECT 1 FROM publication_sources s
                    WHERE s.source_chat_id=bot_message_cleanup.chat_id AND s.source_message_id=bot_message_cleanup.message_id)""",
                (row['created_at'],row['expires_at'],row['epoch'],row['retention_seconds'],row['chat_id'],row['message_id']))
        keys = list(row)
        db.execute(f"INSERT OR IGNORE INTO bot_message_cleanup ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})", tuple(row.values()))


def latest_menu(path, chat_id, topic_id):
    with reading(path) as db:
        row=db.execute("""SELECT message_id FROM bot_message_cleanup
            WHERE chat_id=? AND topic_id IS ? AND message_type='menu'
            AND status IN ('pending','protected') ORDER BY id DESC LIMIT 1""",
            (chat_id,topic_id)).fetchone()
        return int(row['message_id']) if row else None


def active(db, row):
    for field, table, statuses in [('submission_id', 'submissions', {'pending','review','publishing'}), ('change_id', 'catalog_changes', {'pending'})]:
        if row[field] is not None:
            status = db.execute(f'SELECT status FROM {table} WHERE id=?', (row[field],)).fetchone()
            if not status or status[0] in statuses:
                return True
    return False


def protected_reason(db, row):
    key = (row['chat_id'], row['message_id'])
    if row['message_type'] not in TEMPORARY:
        return 'permanent_or_unknown'
    if db.execute('SELECT 1 FROM cleanup_protected WHERE chat_id=? AND message_id=?', key).fetchone():
        return 'explicit_protection'
    for table in ('publications','imported_sources'):
        if db.execute(f'SELECT 1 FROM {table} WHERE chat_id=? AND message_id=?', key).fetchone():
            return 'catalog_or_source'
    if db.execute('SELECT 1 FROM submissions WHERE source_chat_id=? AND source_message_id=?', key).fetchone():
        return 'user_source'
    if db.execute('SELECT 1 FROM publication_sources WHERE source_chat_id=? AND source_message_id=?', key).fetchone():
        return 'user_source'
    return None


def protect(path, chat_id, message_id, reason):
    with transaction(path) as db:
        db.execute('INSERT OR IGNORE INTO cleanup_protected VALUES(?,?,?)', (chat_id,message_id,reason))
        db.execute("UPDATE bot_message_cleanup SET status='protected',expires_at=NULL,last_error=? WHERE chat_id=? AND message_id=? AND status!='deleted'", (reason,chat_id,message_id))


def visibility_gap(path, chat_id, epoch):
    with transaction(path) as db:
        db.execute("UPDATE bot_message_cleanup SET status='uncertain',last_error='interrupted_delete' WHERE chat_id=? AND status='processing'", (chat_id,))
        # Pending messages have a known Telegram message ID and are rechecked
        # for source links and current pins immediately before deletion.
        # A polling gap alone must not strand all old temporary responses.
        kinds=tuple(TEMPORARY)
        db.execute(f"""UPDATE bot_message_cleanup SET status='pending',
            expires_at=CASE WHEN retention_seconds IS NULL THEN NULL
                ELSE datetime(created_at,'+' || retention_seconds || ' seconds') END,
            last_error=NULL
            WHERE chat_id=? AND status='protected' AND last_error='pin_visibility_gap'
            AND message_type IN ({','.join('?' for _ in kinds)})""",(chat_id,*kinds))


def candidates(path, chat_id, bot_id, topics, now, limit=100, ids=None):
    with reading(path) as db:
        rows = db.execute("SELECT * FROM bot_message_cleanup WHERE chat_id=? AND bot_id=? AND status='pending' AND expires_at<=? AND (next_attempt_at IS NULL OR next_attempt_at<=?) ORDER BY expires_at,id LIMIT ?", (chat_id,bot_id,now,now,limit)).fetchall()
        return [dict(r) for r in rows if r['topic_id'] in topics and not protected_reason(db,r) and not active(db,r) and (ids is None or r['id'] in ids)]


def claim(path, ident, chat_id, bot_id, topics):
    with transaction(path) as db:
        row = db.execute("SELECT * FROM bot_message_cleanup WHERE id=? AND status='pending' AND chat_id=? AND bot_id=?", (ident,chat_id,bot_id)).fetchone()
        if not row or row['topic_id'] not in topics or protected_reason(db,row) or active(db,row):
            return False
        db.execute("UPDATE bot_message_cleanup SET status='processing',attempt_count=attempt_count+1 WHERE id=?", (ident,))
        return True


def finish(path, ident, status, now, error=None, next_attempt=None):
    with transaction(path) as db:
        db.execute('UPDATE bot_message_cleanup SET status=?,deleted_at=?,last_error=?,next_attempt_at=? WHERE id=?', (status,now if status=='deleted' else None,error,next_attempt,ident))
        audit(db,'cleanup_result',{'ledger_id':ident,'status':status,'error':error})


def acquire(path, chat_id, owner, now, expires):
    with transaction(path) as db:
        existing = db.execute('SELECT owner,expires_at FROM cleanup_lease WHERE chat_id=?', (chat_id,)).fetchone()
        if existing and existing[0]!=owner and existing[1]>now:
            return False
        db.execute('INSERT OR REPLACE INTO cleanup_lease VALUES(?,?,?)', (chat_id,owner,expires))
        return True


def release(path, chat_id, owner):
    with transaction(path) as db:
        db.execute('DELETE FROM cleanup_lease WHERE chat_id=? AND owner=?', (chat_id,owner))


def start_run(path, chat_id, day, trigger, now, dry):
    with transaction(path) as db:
        cur = db.execute("INSERT OR IGNORE INTO cleanup_runs(chat_id,run_date,trigger,started_at,status,dry_run) VALUES(?,?,?,?,'running',?)", (chat_id,day,trigger,now,int(dry)))
        if cur.rowcount:
            return cur.lastrowid
        # The per-day uniqueness guard still prevents rerunning a completed
        # automatic cleanup. A failed/locked pass can resume under the caller's
        # freshly acquired lease; already-claimed Telegram deletions are not
        # selected again by the cleanup ledger.
        if trigger == 'automatic':
            row=db.execute('SELECT id,status FROM cleanup_runs WHERE chat_id=? AND run_date=? AND trigger=?',
                           (chat_id,day,trigger)).fetchone()
            if row and row['status'] in ('busy','running'):
                db.execute("UPDATE cleanup_runs SET started_at=?,completed_at=NULL,status='running',dry_run=? WHERE id=?",
                           (now,int(dry),row['id']))
                return row['id']
        return None


def finish_run(path, ident, now, report):
    with transaction(path) as db:
        db.execute('UPDATE cleanup_runs SET completed_at=?,status=?,deleted=deleted+?,errors=errors+?,candidates=MAX(candidates,?) WHERE id=?', (now,report['status'],report['deleted'],report['errors'],report['candidates'],ident))
        audit(db,'cleanup_run',dict(report,run_id=ident))


def confirmation(path, token, actor_id, chat_id, expires, ids, *, manual=False):
    with transaction(path) as db:
        db.execute('INSERT INTO cleanup_confirmations VALUES(?,?,?,?,?,0)', (token,actor_id,chat_id,expires,json.dumps({'ids': ids, 'manual': True} if manual else ids)))


def consume_confirmation(path, token, actor_id, chat_id, now, *, manual=False):
    with transaction(path) as db:
        row=db.execute('SELECT ids FROM cleanup_confirmations WHERE token=? AND actor_id=? AND chat_id=? AND expires_at>? AND used=0', (token,actor_id,chat_id,now)).fetchone()
        if not row:
            return None
        payload = json.loads(row[0])
        stored_manual = isinstance(payload, dict) and payload.get('manual') is True
        if stored_manual != manual:
            return None
        db.execute('UPDATE cleanup_confirmations SET used=1 WHERE token=?', (token,))
        return payload['ids'] if stored_manual else payload


def status(path, chat_id):
    with reading(path) as db:
        counts=dict(db.execute('SELECT status,COUNT(*) FROM bot_message_cleanup WHERE chat_id=? GROUP BY status', (chat_id,)))
        last=db.execute('SELECT * FROM cleanup_runs WHERE chat_id=? ORDER BY id DESC LIMIT 1', (chat_id,)).fetchone()
        return {'counts':counts,'last_run':dict(last) if last else None}
