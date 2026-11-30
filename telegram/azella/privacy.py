"""Bounded, identity-scoped exports and reviewable erasure requests.

The financial ledger and shared/audit content are deliberately retained for
operator review. This module is not an assertion of legal retention compliance.
No passwords, sessions, recovery codes or authentication tokens are exported.
"""
import json
import os
from pathlib import Path
import secrets
import time

from azella_core.catalog_storage import reading, transaction

SCHEMA = '''
CREATE TABLE IF NOT EXISTS privacy_requests(
 id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL,created REAL NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','processing','completed','rejected','failed')),
 decided REAL,started REAL,actor INTEGER,note TEXT NOT NULL DEFAULT '',report TEXT NOT NULL DEFAULT '{}');
CREATE UNIQUE INDEX IF NOT EXISTS privacy_one_pending ON privacy_requests(user_id)
 WHERE status IN ('pending','processing');
CREATE INDEX IF NOT EXISTS privacy_requests_owner ON privacy_requests(status,id);
CREATE TABLE IF NOT EXISTS privacy_audit(
 id INTEGER PRIMARY KEY,request_id INTEGER NOT NULL,actor INTEGER NOT NULL,
 action TEXT NOT NULL,created REAL NOT NULL,details TEXT NOT NULL DEFAULT '{}');
'''
# A closed table/column registry prevents future secret tables from silently
# becoming part of exports. Missing optional feature tables are simply absent.
PERSONAL = {
    'companion_preferences':'user_id', 'companion_memory':'user_id',
    'favorites':'user_id', 'statuses':'user_id', 'recommendations':'user_id',
    'kitchen_pantry':'user_id', 'kitchen_shopping':'user_id',
    'user_preferences':'user_id', 'notification_subscriptions':'user_id',
    'community_ratings':'user_id', 'club_votes':'user_id', 'event_rsvp':'user_id',
    'item_reviews':'user_id', 'hub_profiles':'user_id', 'hub_entries':'user_id',
    'hub_lists':'owner', 'hub_members':'user_id', 'hub_votes':'user_id',
    'private_documents':'user_id', 'private_document_fts':'user_id',
    'document_consent':'user_id', 'user_limits':'user_id',
    'submissions':'user_id', 'social_events':'owner_id', 'scheduled_posts':'created_by',
    'platform_requests':'user_id', 'privacy_requests':'user_id',
}
ERASE = (
    'companion_memory','companion_input','companion_preferences',
    'favorites','statuses','recommendations','kitchen_pantry','kitchen_shopping',
    'kitchen_actions','user_preferences','notification_subscriptions',
    'community_ratings','club_votes','event_rsvp','item_reviews',
    'private_document_fts','private_documents','document_consent','document_delete_tokens',
    'avatar_gallery','feature_actions','flood_events','user_limits','navigation_sessions','recipe_ui_input',
)
RETAINED = [
    'confirmed and pending financial ledger, payment references and immutable subscription terms',
    'security, administrative, moderation and privacy request audit history',
    'shared library content, public posts, submissions and historical versions pending manual review',
    'previous backup copies until configured retention; restore must reapply erasure restrictions',
    'Telegram and external recipient copies outside the application database',
]
MAX_EXPORT_ROWS = 10000
MAX_EXPORT_BYTES = 16 * 1024 * 1024


def _positive(user):
    if type(user) is not int or not 0 < user < 2**53:
        raise ValueError('Нужен подтверждённый Telegram ID')
    return user


def initialize(path):
    with transaction(path) as db:
        for statement in SCHEMA.split(';'):
            if statement.strip(): db.execute(statement)
        if 'started' not in {r[1] for r in db.execute('PRAGMA table_info(privacy_requests)')}:
            db.execute('ALTER TABLE privacy_requests ADD COLUMN started REAL')


def _tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _rows(db, table, column, user):
    rows = [dict(r) for r in db.execute(f'SELECT * FROM {table} WHERE {column}=? LIMIT ?', (user, MAX_EXPORT_ROWS + 1))]
    if len(rows) > MAX_EXPORT_ROWS:
        raise ValueError('Слишком большой экспорт. Запроси у владельца отдельную полную выгрузку.')
    # IDs for actions and auth challenges are not part of the personal export.
    return [{k:v for k,v in row.items() if k not in ('password','token','csrf','code','claim_token')} for row in rows]


def export_database(path, user):
    _positive(user)
    result = {}
    with reading(path) as db:
        tables = _tables(db)
        if 'usage_daily' in tables and len(os.getenv('AZELLA_METRICS_KEY',''))>=32:
            import hashlib,hmac
            token=hmac.new(os.environ['AZELLA_METRICS_KEY'].encode(),('user:'+str(user)).encode(),hashlib.sha256).hexdigest()
            values=[dict(r) for r in db.execute("SELECT day,command,category,count,CASE WHEN scope='personal' THEN 'personal' ELSE 'group' END AS scope FROM usage_daily WHERE actor=? LIMIT ?",(token,MAX_EXPORT_ROWS+1))]
            if len(values)>MAX_EXPORT_ROWS:raise ValueError('Слишком большой экспорт статистики. Обратись к владельцу.')
            result['command_usage']=values
        for table,column in PERSONAL.items():
            if table in tables:
                result[table] = _rows(db,table,column,user)
        if 'ai_requests' in tables:
            columns = {r[1] for r in db.execute('PRAGMA table_info(ai_requests)')}
            fields = [c for c in ('id','user_id','day','status','input_tokens','output_tokens','cost','reserved_cost','created_at') if c in columns]
            result['ai_usage'] = [dict(r) for r in db.execute('SELECT '+','.join(fields)+' FROM ai_requests WHERE user_id=? LIMIT ?', (user,MAX_EXPORT_ROWS+1))]
            if len(result['ai_usage']) > MAX_EXPORT_ROWS: raise ValueError('Слишком большой экспорт AI. Обратись к владельцу.')
        if 'platform_usage' in tables:
            fields='action,messages,ai_requests,tokens_reserved,created'
            result['platform_usage']=[dict(r) for r in db.execute('SELECT '+fields+' FROM platform_usage WHERE user_id=? LIMIT ?',(user,MAX_EXPORT_ROWS+1))]
            if len(result['platform_usage'])>MAX_EXPORT_ROWS:raise ValueError('Слишком большой экспорт использования. Обратись к владельцу.')
        if 'platform_resource_events' in tables:
            result['resource_usage']=[dict(r) for r in db.execute('SELECT action,module,created,state,request FROM platform_resource_events WHERE user_id=? ORDER BY created LIMIT ?',(user,MAX_EXPORT_ROWS+1))]
            if len(result['resource_usage'])>MAX_EXPORT_ROWS:raise ValueError('Слишком большой экспорт ресурсов. Обратись к владельцу.')
        if 'platform_identities' in tables:
            result['access_identity'] = [dict(r) for r in db.execute("SELECT kind,subject,role,enabled,allow_until,blocked_until FROM platform_identities WHERE kind='user' AND subject=?",(user,))]
        if 'platform_subscriptions' in tables:
            result['subscriptions'] = [dict(r) for r in db.execute("SELECT id,terms,starts,expires,suspended,revoked,created FROM platform_subscriptions WHERE kind='user' AND subject=? LIMIT ?",(user,MAX_EXPORT_ROWS+1))]
            if len(result['subscriptions']) > MAX_EXPORT_ROWS: raise ValueError('Слишком большой экспорт подписок. Обратись к владельцу.')
        if 'payment_intents' in tables:
            result['payments'] = [dict(r) for r in db.execute("SELECT id,purpose,amount,currency,status,created,confirmed FROM payment_intents WHERE subject_type='user' AND subject_id=? LIMIT ?",(user,MAX_EXPORT_ROWS+1))]
            if len(result['payments']) > MAX_EXPORT_ROWS: raise ValueError('Слишком большой экспорт платежей. Обратись к владельцу.')
    return result


def known_databases(root):
    """Use only existing configured group paths; never open an arbitrary caller path."""
    from azella.group_workspaces import groups, database
    paths = [('primary',str(root))]
    primary = int(os.getenv('TARGET_CHAT_ID','0') or 0)
    for group in groups(root,primary):
        path = Path(database(root,group['scope'],primary))
        if path.is_file() and str(path) != str(root):
            if path.is_symlink() or path.parent.is_symlink(): raise ValueError('Небезопасный путь базы группы')
            paths.append(('group:'+str(group['scope']),str(path)))
    return paths


def export_personal(root,user):
    _positive(user)
    result = dict(telegram_id=user,generated_at=time.time(),databases={},retained_domains=RETAINED,
                  limitations=['Account-specific external platform exports and shared authored content require operator review.'])
    for name,path in known_databases(root):
        value = export_database(path,user)
        if name == 'primary' or any(value.values()):
            result['databases'][name] = value
    encoded = json.dumps(result,ensure_ascii=False,allow_nan=False)
    if len(encoded.encode()) > MAX_EXPORT_BYTES: raise ValueError('Экспорт больше 16 МБ. Запроси полную выгрузку у владельца.')
    return result


def requests(path,user=None):
    if user is not None: _positive(user)
    initialize(path)
    with reading(path) as db:
        query = 'SELECT * FROM privacy_requests' + (' WHERE user_id=?' if user is not None else '') + ' ORDER BY id DESC LIMIT 100'
        return [dict(r) | {'report':json.loads(r['report'])} for r in db.execute(query,() if user is None else (user,))]


def request_deletion(path,user,*,confirmation,cooldown=86400,now=None):
    _positive(user); initialize(path)
    if confirmation != 'DELETE': raise ValueError('Для заявки на удаление введи DELETE')
    if type(cooldown) is not int or not 60 <= cooldown <= 604800: raise ValueError('Некорректный интервал заявок')
    now = time.time() if now is None else float(now)
    with transaction(path) as db:
        existing = db.execute("SELECT id FROM privacy_requests WHERE user_id=? AND status IN ('pending','processing')",(user,)).fetchone()
        if existing: return dict(id=existing['id'],existing=True)
        previous = db.execute('SELECT created FROM privacy_requests WHERE user_id=? ORDER BY id DESC LIMIT 1',(user,)).fetchone()
        if previous and previous['created'] > now-cooldown: raise ValueError('Повторная заявка пока недоступна. Обратись к владельцу.')
        ident = db.execute('INSERT INTO privacy_requests(user_id,created) VALUES(?,?)',(user,now)).lastrowid
        db.execute("INSERT INTO privacy_audit(request_id,actor,action,created) VALUES(?,?,'requested',?)",(ident,user,now))
        return dict(id=ident,existing=False)


def erase_database(path,user):
    """One atomic personal-state purge per SQLite DB; safe to repeat after failure."""
    _positive(user);counts={}
    with transaction(path) as db:
        tables=_tables(db)
        if 'usage_daily' in tables:
            import os,hashlib,hmac
            key=os.getenv('AZELLA_METRICS_KEY','')
            if len(key)>=32:
                token=hmac.new(key.encode(),('user:'+str(user)).encode(),hashlib.sha256).hexdigest()
                counts['usage_daily']=db.execute('DELETE FROM usage_daily WHERE actor=?',(token,)).rowcount
            else:
                # A missing pseudonym key must not leave unlinkable personal counters behind.
                counts['usage_daily']=db.execute('DELETE FROM usage_daily').rowcount
        if 'hub_entries' in tables:
            if 'hub_votes' in tables:
                db.execute('DELETE FROM hub_votes WHERE user_id=? OR entry_id IN(SELECT id FROM hub_entries WHERE user_id=?)',(user,user))
            if 'hub_history' in tables:
                db.execute('DELETE FROM hub_history WHERE user_id=? OR entry_id IN(SELECT id FROM hub_entries WHERE user_id=?)',(user,user))
            counts['hub_entries']=db.execute('DELETE FROM hub_entries WHERE user_id=?',(user,)).rowcount
            if 'hub_lists' in tables:
                # Keep other members' content by detaching it before removing
                # the departing owner's list and its memberships.
                db.execute('UPDATE hub_entries SET list_id=NULL WHERE list_id IN(SELECT id FROM hub_lists WHERE owner=?)',(user,))
                if 'hub_members' in tables:
                    db.execute('DELETE FROM hub_members WHERE user_id=? OR list_id IN(SELECT id FROM hub_lists WHERE owner=?)',(user,user))
                db.execute('DELETE FROM hub_lists WHERE owner=?',(user,))
        for table in ('hub_profiles','hub_previews') + ERASE:
            if table in tables:
                columns={r[1] for r in db.execute(f'PRAGMA table_info({table})')}
                if 'user_id' in columns: counts[table]=db.execute(f'DELETE FROM {table} WHERE user_id=?',(user,)).rowcount
        if 'ai_requests' in tables:
            # Preserve spend and replay accounting, remove the personal link.
            columns={r[1] for r in db.execute('PRAGMA table_info(ai_requests)')}
            assignment='user_id=NULL'+(',feedback=NULL' if 'feedback' in columns else '')
            counts['ai_anonymized']=db.execute('UPDATE ai_requests SET '+assignment+' WHERE user_id=?',(user,)).rowcount
        if 'platform_identities' in tables:
            db.execute("UPDATE platform_identities SET enabled=0,authenticated=0 WHERE kind='user' AND subject=?",(user,))
        if 'platform_subscriptions' in tables:
            db.execute("UPDATE platform_subscriptions SET revoked=1,renew_free=0,renewal_requested=0 WHERE kind='user' AND subject=?",(user,))
        if 'platform_requests' in tables:
            db.execute('UPDATE platform_requests SET username=? WHERE user_id=?',('',user))
        if 'scheduled_posts' in tables:
            db.execute('UPDATE scheduled_posts SET enabled=0 WHERE created_by=?',(user,))
    return counts


def decide(path,ident,*,actor,owner_id,approve,note='',erase_studio=None,erase_library=None):
    _positive(actor);_positive(owner_id)
    if actor != owner_id: raise PermissionError('Только владелец может обрабатывать удаление')
    if type(approve) is not bool: raise ValueError('Нужно approve=true/false')
    if not isinstance(note,str) or len(note)>500: raise ValueError('Комментарий: до 500 символов')
    initialize(path)
    with transaction(path) as db:
        row=db.execute('SELECT * FROM privacy_requests WHERE id=?',(int(ident),)).fetchone()
        stale = row and row['status']=='processing' and (row['started'] or 0) < time.time()-600
        if not row or (row['status'] not in ('pending','failed') and not stale): raise ValueError('Заявка уже обработана или выполняется')
        if row['user_id']==owner_id: raise ValueError('Удаление владельца требует отдельной локальной процедуры восстановления')
        if not approve:
            db.execute("UPDATE privacy_requests SET status='rejected',decided=?,actor=?,note=? WHERE id=?",(time.time(),actor,note,ident))
            db.execute("INSERT INTO privacy_audit(request_id,actor,action,created) VALUES(?,?,'rejected',?)",(ident,actor,time.time()))
            return dict(status='rejected')
        db.execute("UPDATE privacy_requests SET status='processing',actor=?,note=?,started=? WHERE id=?",(actor,note,time.time(),ident))
    report=dict(erased={},retained_domains=RETAINED,requires_manual_review=True)
    try:
        for name,database in known_databases(path): report['erased'][name]=erase_database(database,row['user_id'])
        if erase_library is not None:
            report['personal_library']=erase_library(row['user_id'])
            from azella.resource_quotas import erase_identity
            report['resource_identity']=erase_identity(path,row['user_id'])
        else: report['personal_library']='not_processed: manual review required'
        if erase_studio is not None: report['studio']=erase_studio(row['user_id'])
        else: report['studio']='not_processed: manual review required'
    except BaseException:
        # Cross-database erasure is intentionally checkpointed and retryable,
        # never falsely described as a single distributed transaction.
        with transaction(path) as db:
            db.execute("UPDATE privacy_requests SET status='failed',report=? WHERE id=?",(json.dumps(report),ident))
            db.execute("INSERT INTO privacy_audit(request_id,actor,action,created) VALUES(?,?,'failed',?)",(ident,actor,time.time()))
        raise
    with transaction(path) as db:
        db.execute("UPDATE privacy_requests SET status='completed',decided=?,report=? WHERE id=?",(time.time(),json.dumps(report),ident))
        db.execute("INSERT INTO privacy_audit(request_id,actor,action,created) VALUES(?,?,'personal_state_erased',?)",(ident,actor,time.time()))
    # 'completed' is a processing state, not proof all retained domains erased.
    return dict(status='completed',report=report)
