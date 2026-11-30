"""Short-lived session step-up bound to current identity and privileges.

Only opaque hashes are stored; a changed password, role, link or scope invalidates
an earlier confirmation. Failed checks are durably rate-limited across restarts.
"""
import hashlib
import json
import os
from azella.studio.auth import digest, verify


def fingerprint(user):
    fields = ('id', 'password', 'role', 'telegram_id', 'capabilities', 'group_scopes', 'enabled')
    return hashlib.sha256(json.dumps({key:user.get(key) for key in fields}, sort_keys=True, default=str).encode()).hexdigest()


def required(path, method):
    if method in ('GET', 'HEAD', 'OPTIONS') or os.getenv('STUDIO_REQUIRE_REAUTH', 'true').lower() == 'false':
        return False
    if path.startswith(('/api/automation/scoped-primary','/api/automation/scoped-policy','/api/automation/scoped-jobs/')):return True
    if path in ('/api/automation/providers','/api/automation/policies','/api/automation/images','/api/automation/apply') or path.startswith('/api/automation/jobs/'):return True
    if path in ('/api/library2/profiles','/api/library2/collections'):return True
    if path.startswith('/api/library2/collections/') and method!='GET':return True
    if path in ('/api/account/discord-link','/api/account/link', '/api/account/password', '/api/modules/apply', '/api/modules', '/api/commands/apply', '/api/universal/apply', '/api/import/commit', '/api/legacy-schedules', '/api/sources', '/api/recycle', '/api/storage/apply', '/api/transfers/apply', '/api/transfers/review', '/api/content/templates', '/api/library-quality'):
        return True
    return path.startswith(('/api/catalog-publishing', '/api/users', '/api/operations', '/api/sync', '/api/control/sessions/', '/api/posts/', '/api/series', '/api/recycle/groups', '/api/content/review', '/api/transfers/')) or path.startswith('/api/content/') and any(value in path for value in ('/batches/', '/history/', '/duplicate', '/enrichment/', '/media'))


def current(db, user_id):
    return db.execute('SELECT * FROM studio_users WHERE id=%s AND enabled FOR SHARE', (user_id,)).fetchone()


def grant(repo, token, user):
    """Call only after successful password verification, including a fresh login."""
    with repo.connection() as db:
        latest = current(db, user['id'])
        if not latest or fingerprint(latest) != fingerprint(user):
            return False
        inserted = db.execute('''INSERT INTO studio_stepup(token,fingerprint,expires_at) SELECT token,%s,now()+interval '5 minutes'
            FROM studio_sessions WHERE token=%s AND user_id=%s AND expires_at>now()
            ON CONFLICT(token) DO UPDATE SET fingerprint=excluded.fingerprint,expires_at=excluded.expires_at''',
            (fingerprint(latest), digest(token), user['id']))
        if not inserted.rowcount:return False
        repo.audit(db, user['id'], 'security.stepup', {'outcome':'ok'})
        return True


def valid(repo, token, user_id):
    with repo.connection() as db:
        user = current(db, user_id)
        if not user:return False
        row = db.execute('''SELECT fingerprint FROM studio_stepup p JOIN studio_sessions s USING(token)
            WHERE p.token=%s AND s.user_id=%s AND p.expires_at>now() AND s.expires_at>now()''', (digest(token),user_id)).fetchone()
        return bool(row and row['fingerprint'] == fingerprint(user))


def confirm(repo, token, user_id, password):
    # Commit reservation before slow password verification so concurrent attempts
    # cannot all pass the same rate-limit count.
    with repo.connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(%s)', (1980000000+int(user_id),))
        db.execute("DELETE FROM studio_stepup_attempts WHERE created_at<now()-interval '15 minutes'")
        count = db.execute('SELECT count(*) AS count FROM studio_stepup_attempts WHERE user_id=%s', (user_id,)).fetchone()['count']
        if count >= 6:
            repo.audit(db,user_id,'security.stepup',{'outcome':'throttled'})
            return 'throttled'
        db.execute('INSERT INTO studio_stepup_attempts(user_id) VALUES(%s)',(user_id,))
        user = current(db,user_id)
    if not user or not verify(password, user['password']) or not grant(repo,token,user):
        with repo.connection() as db:repo.audit(db,user_id,'security.stepup',{'outcome':'denied'})
        return 'denied'
    with repo.connection() as db:db.execute('DELETE FROM studio_stepup_attempts WHERE user_id=%s',(user_id,))
    return 'ok'


def reserve_login(repo, address):
    """Durable, serialized rate limit shared by restarts and Studio processes."""
    key=digest(address)
    with repo.connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(%s)',(int(key[:15],16),))
        db.execute("DELETE FROM studio_login_attempts WHERE created_at<now()-interval '15 minutes'")
        count=db.execute('SELECT count(*) AS count FROM studio_login_attempts WHERE address_hash=%s',(key,)).fetchone()['count']
        if count>=8:return False
        db.execute('INSERT INTO studio_login_attempts(address_hash) VALUES(%s)',(key,))
        return True


def finish_login(repo,address):
    with repo.connection() as db:db.execute('DELETE FROM studio_login_attempts WHERE address_hash=%s',(digest(address),))
