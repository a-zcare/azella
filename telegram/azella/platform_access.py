"""Durable private access policy. Secrets never enter audit details.

The engine always denies unknown identities. AZELLA_PRIVATE_ACCESS controls its
rollout around legacy entry points; it is not an authorization bypass inside
this engine. Uses the ROOT bot SQLite database, never a group database.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import calendar
import json
import os
import secrets
import re
import time
from azella_core.catalog_storage import transaction, reading
from azella.resource_quotas import DDL as RESOURCE_DDL
from azella.studio.auth import password_hash, verify, digest

ROLES = {'User': 0, 'Moderator': 1, 'Admin': 2, 'Owner': 3, 'Blocked': -1}
PUBLIC = frozenset({'start', 'help', 'access', 'subscription', 'usage', 'renew', 'donate'})
DDL = '''
CREATE TABLE IF NOT EXISTS platform_schema(version INTEGER PRIMARY KEY,applied REAL NOT NULL);
CREATE TABLE IF NOT EXISTS platform_identities(kind TEXT NOT NULL CHECK(kind IN ('user','group')),subject INTEGER NOT NULL,role TEXT NOT NULL DEFAULT 'User',enabled INTEGER NOT NULL DEFAULT 1,allow_until REAL,blocked_until REAL,authenticated INTEGER NOT NULL DEFAULT 0,require_members INTEGER NOT NULL DEFAULT 1,PRIMARY KEY(kind,subject));
CREATE TABLE IF NOT EXISTS platform_settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS platform_plans(id INTEGER PRIMARY KEY,name TEXT NOT NULL,version INTEGER NOT NULL,document TEXT NOT NULL,archived INTEGER NOT NULL DEFAULT 0,created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS platform_subscriptions(id INTEGER PRIMARY KEY,kind TEXT NOT NULL,subject INTEGER NOT NULL,plan_id INTEGER,terms TEXT NOT NULL,starts REAL NOT NULL,expires REAL,suspended INTEGER NOT NULL DEFAULT 0,revoked INTEGER NOT NULL DEFAULT 0,renew_free INTEGER NOT NULL DEFAULT 0,renewal_requested INTEGER NOT NULL DEFAULT 0,created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS platform_subscriber ON platform_subscriptions(kind,subject,revoked,expires);
CREATE TABLE IF NOT EXISTS platform_requests(id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL,username TEXT NOT NULL,created REAL NOT NULL,status TEXT NOT NULL DEFAULT 'pending',decided REAL,actor INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS platform_one_pending ON platform_requests(user_id) WHERE status='pending';
CREATE TABLE IF NOT EXISTS platform_auth_attempts(user_id INTEGER NOT NULL,kind TEXT NOT NULL,created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS platform_auth_window ON platform_auth_attempts(user_id,kind,created);
CREATE TABLE IF NOT EXISTS platform_recovery(code TEXT PRIMARY KEY,created REAL NOT NULL,used REAL);
CREATE TABLE IF NOT EXISTS platform_audit(id INTEGER PRIMARY KEY,actor TEXT NOT NULL,action TEXT NOT NULL,target TEXT NOT NULL,outcome TEXT NOT NULL,created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS platform_role_permissions(role TEXT PRIMARY KEY,document TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS platform_flags(scope TEXT NOT NULL,subject TEXT NOT NULL,module TEXT NOT NULL,enabled INTEGER NOT NULL,PRIMARY KEY(scope,subject,module));
CREATE TABLE IF NOT EXISTS platform_notices(subscription_id INTEGER NOT NULL,threshold INTEGER NOT NULL,expires REAL NOT NULL,created REAL NOT NULL,PRIMARY KEY(subscription_id,threshold,expires));
CREATE TABLE IF NOT EXISTS platform_usage(event_key TEXT PRIMARY KEY,user_id INTEGER NOT NULL,group_id INTEGER,action TEXT NOT NULL,messages INTEGER NOT NULL,ai_requests INTEGER NOT NULL,tokens_reserved INTEGER NOT NULL,created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS platform_usage_user ON platform_usage(user_id,created);
CREATE INDEX IF NOT EXISTS platform_usage_group ON platform_usage(group_id,created);
''' + RESOURCE_DDL


def enabled():
    return os.getenv('AZELLA_PRIVATE_ACCESS', 'false').lower() == 'true'


def expiration(amount, unit, start=None):
    """Calendar months/years retain local UTC day where possible; no 30d guess."""
    now = start if start is not None else time.time()
    if unit == 'lifetime': return None
    if unit == 'custom':
        if type(amount) not in (int, float): raise ValueError('Invalid custom expiration')
        value = float(amount)
        if not now < value < 253402300800: raise ValueError('Expiration must be in the future')
        return value
    if type(amount) is not int or not 1 <= amount <= 10000: raise ValueError('Invalid duration')
    if unit in ('hours', 'days', 'weeks'):
        result = now + amount * {'hours': 3600, 'days': 86400, 'weeks': 604800}[unit]
    elif unit in ('months', 'years'):
        date = datetime.fromtimestamp(now, timezone.utc)
        total = date.year * 12 + date.month - 1 + amount * (12 if unit == 'years' else 1)
        year, month = total // 12, total % 12 + 1
        if year > 9999: raise ValueError('Duration too long')
        result = date.replace(year=year, month=month, day=min(date.day, calendar.monthrange(year, month)[1])).timestamp()
    else: raise ValueError('Invalid duration unit')
    if result >= 253402300800: raise ValueError('Duration too long')
    return result


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    role: str = 'User'
    subscription_id: int | None = None


class AccessEngine:
    def __init__(self, path, owner_id=None):
        self.path = str(path)
        value = owner_id if owner_id is not None else os.getenv('OWNER_ID', '0')
        self.owner_id = int(value or 0)

    def initialize(self):
        with transaction(self.path) as db:
            for statement in DDL.split(';'):
                if statement.strip(): db.execute(statement)
            db.execute('INSERT OR IGNORE INTO platform_schema VALUES(1,?)', (time.time(),))
            db.execute('INSERT OR IGNORE INTO platform_schema VALUES(2,?)', (time.time(),))

    def _audit(self, db, actor, action, target='', outcome='ok'):
        db.execute('INSERT INTO platform_audit(actor,action,target,outcome,created) VALUES(?,?,?,?,?)', (str(actor), action, str(target), outcome, time.time()))

    def _owner(self, actor):
        if not self.owner_id or actor != self.owner_id: raise PermissionError('Owner required')

    @staticmethod
    def _identity(kind, subject):
        if kind in ('discord_user','discord_guild'):
            if not isinstance(subject,str) or not re.fullmatch(r'[1-9][0-9]{0,19}',subject):raise ValueError('Invalid Discord identity')
            return
        if kind not in ('user', 'group') or type(subject) is not int or not -(2**53) < subject < 2**53 or (subject <= 0 if kind == 'user' else subject >= 0): raise ValueError('Invalid identity')

    def setting(self, key, default=None):
        with reading(self.path) as db:
            row = db.execute('SELECT value FROM platform_settings WHERE key=?', (key,)).fetchone()
            return json.loads(row['value']) if row else default

    def configure(self, actor, key, value):
        self._owner(actor)
        if key not in ('emergency_stop', 'maintenance', 'maintenance_message', 'request_cooldown', 'donation_url','quota_warning_thresholds'):
            raise ValueError('Unsupported setting')
        if key in ('emergency_stop', 'maintenance') and type(value) is not bool: raise ValueError('Boolean required')
        if key == 'quota_warning_thresholds':
            if not isinstance(value,list) or not 1<=len(value)<=10 or any(type(v) is not int or not 1<=v<=100 for v in value):raise ValueError('Thresholds must be 1..100 percent')
            value=sorted(set(value)|{100})
        if key == 'request_cooldown' and (type(value) is not int or not 60 <= value <= 604800): raise ValueError('Cooldown must be 60..604800 seconds')
        if key == 'maintenance_message' and (not isinstance(value, str) or len(value) > 500): raise ValueError('Message too long')
        if key == 'donation_url':
            from urllib.parse import urlsplit
            if value and (not isinstance(value, str) or urlsplit(value).scheme != 'https' or urlsplit(value).username): raise ValueError('HTTPS donation link required')
        with transaction(self.path) as db:
            db.execute('INSERT INTO platform_settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, json.dumps(value)))
            self._audit(db, actor, 'setting_' + key)

    def identity(self, kind, subject):
        self._identity(kind, subject)
        with reading(self.path) as db:
            row = db.execute('SELECT * FROM platform_identities WHERE kind=? AND subject=?', (kind, subject)).fetchone()
            return dict(row) if row else None

    def allow(self, actor, kind, subject, *, role='User', allow_until=None, require_members=True):
        self._owner(actor); self._identity(kind, subject)
        if role not in ROLES or role in ('Blocked', 'Owner') and subject != self.owner_id: raise ValueError('Invalid role')
        if role == 'Blocked': raise ValueError('Use block operation')
        if allow_until is not None and (type(allow_until) not in (int, float) or not (time.time() < allow_until < 253402300800)): raise ValueError('Invalid expiration')
        if type(require_members) is not bool: raise ValueError('Boolean required')
        with transaction(self.path) as db:
            db.execute('INSERT INTO platform_identities(kind,subject,role,allow_until,require_members) VALUES(?,?,?,?,?) ON CONFLICT(kind,subject) DO UPDATE SET role=excluded.role,enabled=1,allow_until=excluded.allow_until,require_members=excluded.require_members', (kind, subject, role, allow_until, require_members))
            self._audit(db, actor, 'allowlist_added', f'{kind}:{subject}')

    def change_identity(self, actor, kind, subject, operation, until=None):
        self._owner(actor); self._identity(kind, subject)
        if kind == 'user' and subject == self.owner_id: raise ValueError('Owner protected; use emergency recovery')
        if operation not in ('suspend', 'restore', 'remove', 'block', 'unblock', 'revoke_auth'): raise ValueError('Invalid operation')
        if operation != 'block' and until is not None: raise ValueError('Expiration is only supported for block')
        if until is not None and (type(until) not in (int, float) or not (time.time() < until < 253402300800)): raise ValueError('Invalid expiration')
        with transaction(self.path) as db:
            if operation == 'block':
                db.execute('INSERT INTO platform_identities(kind,subject,enabled,blocked_until) VALUES(?,?,0,?) ON CONFLICT(kind,subject) DO UPDATE SET blocked_until=excluded.blocked_until,authenticated=0', (kind, subject, until or -1))
            else:
                column, value = {'suspend': ('enabled', 0), 'restore': ('enabled', 1), 'remove': ('enabled', 0), 'unblock': ('blocked_until', None), 'revoke_auth': ('authenticated', 0)}[operation]
                db.execute(f'UPDATE platform_identities SET {column}=? WHERE kind=? AND subject=?', (value, kind, subject))
                if operation == 'remove': db.execute('UPDATE platform_identities SET authenticated=0 WHERE kind=? AND subject=?', (kind,subject))
            self._audit(db, actor, 'identity_' + operation, f'{kind}:{subject}')

    @staticmethod
    def _active(row, now):
        if not row: return 'allowlist'
        if row['blocked_until'] is not None and (row['blocked_until'] == -1 or not (isinstance(row['blocked_until'], (int, float)) and row['blocked_until'] <= now)): return 'blocked'
        if not row['enabled']: return 'suspended'
        if row['allow_until'] is not None and not (isinstance(row['allow_until'], (int, float)) and now < row['allow_until'] < 253402300800): return 'allowlist_expired'
        return None

    def authorize(self, user_id, command='read', *, group_id=None, minimum='User', require_password=True, module_override=None):
        if minimum not in ROLES or minimum == 'Blocked': return Decision(False, 'permission')
        # Owner bypass is bound to immutable deployment ID, not a mutable DB role.
        if self.owner_id and user_id == self.owner_id: return Decision(True, 'owner', 'Owner')
        now = time.time()
        with reading(self.path) as db:
            settings = {r['key']: json.loads(r['value']) for r in db.execute('SELECT * FROM platform_settings WHERE key IN (\'emergency_stop\',\'maintenance\')')}
            if settings.get('emergency_stop'): return Decision(False, 'emergency_stop')
            if settings.get('maintenance'): return Decision(False, 'maintenance')
            user = db.execute("SELECT * FROM platform_identities WHERE kind='user' AND subject=?", (user_id,)).fetchone()
            # Explicit revocation applies even to groups not requiring individual enrollment.
            if user:
                individual_error = self._active(user, now)
                if individual_error: return Decision(False, individual_error)
            role = user['role'] if user and user['role'] in ROLES and user['role'] != 'Owner' else 'User'
            subjects = [('user', user_id)]
            if group_id is not None:
                group = db.execute("SELECT * FROM platform_identities WHERE kind='group' AND subject=?", (group_id,)).fetchone()
                error = self._active(group, now)
                if error: return Decision(False, 'group_' + error)
                subjects = [('group', group_id)]
                if group['require_members']: subjects.append(('user', user_id))
            if ('user', user_id) in subjects:
                error = self._active(user, now)
                if error: return Decision(False, error)
                if require_password and not user['authenticated']: return Decision(False, 'password', role)
            if ROLES[role] < ROLES[minimum]: return Decision(False, 'permission', role)
            permissions = db.execute('SELECT document FROM platform_role_permissions WHERE role=?', (role,)).fetchone()
            if permissions and command not in PUBLIC and command not in json.loads(permissions['document']): return Decision(False, 'permission', role)
            from azella.modules import bot_module
            module=module_override or bot_module(command)
            if module:
                scopes=[('global','0'),('role',role)]
                if group_id is not None:scopes.append(('group',str(group_id)))
                for flag_scope,flag_subject in scopes:
                    flag=db.execute('SELECT enabled FROM platform_flags WHERE scope=? AND subject=? AND module=?',(flag_scope,flag_subject,module)).fetchone()
                    if flag and not flag['enabled']:return Decision(False,'feature_flag',role)
            subscription_id = None
            for kind, subject in subjects:
                sub = db.execute('SELECT * FROM platform_subscriptions WHERE kind=? AND subject=? AND starts<=? AND (expires IS NULL OR expires>?) AND suspended=0 AND revoked=0 ORDER BY created DESC,id DESC LIMIT 1', (kind, subject, now, now)).fetchone()
                if not sub: return Decision(False, 'subscription', role)
                terms = json.loads(sub['terms']); commands = terms.get('commands')
                if kind == 'group' and terms.get('member_limit') is not None:
                    members = db.execute('SELECT members,observed FROM platform_group_counts WHERE group_id=?',(subject,)).fetchone()
                    if not members or members['observed'] < now-300: return Decision(False,'group_members_unverified',role)
                    if members['members'] > min(terms['member_limit'],1000000): return Decision(False,'quota_group_members',role)
                if commands is not None and command not in PUBLIC and command not in commands: return Decision(False, 'entitlement', role)
                if terms.get('modules') is not None and (command not in PUBLIC or module_override):
                    if module and module not in terms['modules']: return Decision(False,'entitlement',role)
                if module and sub['plan_id'] is not None:
                    flag=db.execute("SELECT enabled FROM platform_flags WHERE scope='plan' AND subject=? AND module=?",(str(sub['plan_id']),module)).fetchone()
                    if flag and not flag['enabled']:return Decision(False,'feature_flag',role)
                subscription_id = sub['id']
            return Decision(True, 'ok', role, subscription_id)

    def feature_flag(self,actor,scope,subject,module,value):
        self._owner(actor)
        from azella.modules import MODULES
        if scope not in ('global','role','plan','group') or module not in MODULES or value is not None and type(value) is not bool:raise ValueError('Invalid flag')
        if scope=='global':subject='0'
        elif scope=='role':
            if subject not in ('User','Moderator','Admin'):raise ValueError('Invalid role')
        else:
            if type(subject) is not int or (subject>=0 if scope=='group' else subject<=0):raise ValueError('Invalid scope')
            subject=str(subject)
        with transaction(self.path) as db:
            if value is None:db.execute('DELETE FROM platform_flags WHERE scope=? AND subject=? AND module=?',(scope,subject,module))
            else:db.execute('INSERT INTO platform_flags VALUES(?,?,?,?) ON CONFLICT(scope,subject,module) DO UPDATE SET enabled=excluded.enabled',(scope,subject,module,int(value)))
            self._audit(db,actor,'feature_flag',f'{scope}:{subject}:{module}')

    def consume(self,user_id,action,event_key,*,group_id=None,messages=0,ai_requests=0,tokens_reserved=0):
        """Atomically reserve quotas before work. Unknown outcomes keep reservation.

        Tokens are conservative input+output reservations, never claimed as actual
        provider billing. Existing AI runtime separately records actual SDK usage.
        """
        if not isinstance(event_key,str) or not 1<=len(event_key)<=250:raise ValueError('Invalid event key')
        self._identity('user',user_id)
        if group_id is not None:self._identity('group',group_id)
        if not isinstance(action,str) or not action or len(action)>80:raise ValueError('Invalid action')
        if any(type(v) is not int or not 0<=v<=1000000 for v in (messages,ai_requests,tokens_reserved)):raise ValueError('Invalid usage')
        now=time.time();date=datetime.fromtimestamp(now,timezone.utc)
        day=date.replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
        month=date.replace(day=1,hour=0,minute=0,second=0,microsecond=0).timestamp()
        with transaction(self.path) as db:
            decision=self.authorize(user_id,action,group_id=group_id)
            if not decision.allowed:return decision
            if user_id==self.owner_id:return decision
            if db.execute('SELECT 1 FROM platform_usage WHERE event_key=?',(event_key,)).fetchone():return Decision(False,'duplicate',decision.role)
            from azella.resource_quotas import contexts, SAFETY, alert
            allocations=contexts(db,user_id,group_id,now)
            alerts=[]
            for kind,subject,sid,limits in allocations:
                column='group_id' if kind in ('group','member') else 'user_id'
                member_filter=' AND user_id=?' if kind=='member' else ''
                args=(subject,)+((user_id,) if kind=='member' else ())
                for metric,increment in (('messages',messages),('ai_requests',ai_requests),('tokens_reserved',tokens_reserved)):
                    if not increment:continue
                    prefix={'messages':'messages','ai_requests':'ai','tokens_reserved':'tokens'}[metric]
                    for period,start in (('daily',day),('monthly',month)):
                        key=prefix+'_'+period
                        limit=limits.get(key)
                        cap=min(limit,SAFETY[key]) if limit is not None else SAFETY[key]
                        used=db.execute(f'SELECT COALESCE(sum({metric}),0) FROM platform_usage WHERE {column}=?{member_filter} AND created>=?',args+(start,)).fetchone()[0]
                        if used+increment>cap:return Decision(False,'quota_'+key,decision.role)
                        alerts.append((kind,subject,sid,key,start,used+increment,cap))
            for args in alerts:alert(db,*args,now,member_user=user_id)
            db.execute('INSERT INTO platform_usage VALUES(?,?,?,?,?,?,?,?)',(event_key,user_id,group_id,action,messages,ai_requests,tokens_reserved,now))
            return decision

    def usage(self,user_id):
        self._identity('user',user_id)
        date=datetime.now(timezone.utc)
        start=date.replace(day=1,hour=0,minute=0,second=0,microsecond=0).timestamp()
        with reading(self.path) as db:
            row=db.execute('SELECT COALESCE(sum(messages),0) AS messages,COALESCE(sum(ai_requests),0) AS ai_requests,COALESCE(sum(tokens_reserved),0) AS tokens_reserved FROM platform_usage WHERE user_id=? AND created>=?',(user_id,start)).fetchone()
            return dict(row)

    def reserve_resources(self,user_id,action,event_key,**resources):
        from azella.resource_quotas import reserve
        return reserve(self,user_id,action,event_key,**resources)

    def finish_resources(self,event_key,*,success,imports=None,media=None):
        from azella.resource_quotas import finish
        return finish(self,event_key,success=success,imports=imports,media=media)

    def release_storage_object(self,object_key):
        from azella.resource_quotas import release_storage
        return release_storage(self,object_key)

    def resource_usage(self,user_id,*,group_id=None):
        from azella.resource_quotas import usage
        return usage(self,user_id,group_id=group_id)

    def update_group_members(self,group_id,count):
        self._identity('group',group_id)
        if type(count) is not int or not 1<=count<=1000000:raise ValueError('Invalid member count')
        with transaction(self.path) as db:
            db.execute('INSERT INTO platform_group_counts VALUES(?,?,?) ON CONFLICT(group_id) DO UPDATE SET members=excluded.members,observed=excluded.observed',(group_id,count,time.time()))

    def claim_group_members_refresh(self,group_id):
        self._identity('group',group_id)
        now=time.time()
        with transaction(self.path) as db:
            count=db.execute('SELECT observed FROM platform_group_counts WHERE group_id=?',(group_id,)).fetchone()
            if count and count['observed']>=now-60:return False
            attempt=db.execute('SELECT attempted FROM platform_group_count_attempts WHERE group_id=?',(group_id,)).fetchone()
            if attempt and attempt['attempted']>=now-60:return False
            db.execute('INSERT INTO platform_group_count_attempts VALUES(?,?) ON CONFLICT(group_id) DO UPDATE SET attempted=excluded.attempted',(group_id,now))
            return True

    def group_members_stale(self,group_id):
        with reading(self.path) as db:
            row=db.execute('SELECT observed FROM platform_group_counts WHERE group_id=?',(group_id,)).fetchone()
            return not row or row['observed']<time.time()-60

    def pending_quota_alerts(self,limit=20):
        if type(limit) is not int or not 1<=limit<=100:raise ValueError('Invalid alert limit')
        with reading(self.path) as db:
            return [dict(row) for row in db.execute('SELECT * FROM platform_quota_alerts WHERE claimed IS NULL ORDER BY id LIMIT ?',(limit,))]

    def finish_quota_alerts(self,ids):
        if not isinstance(ids,list) or len(ids)>100 or any(type(v) is not int or v<=0 for v in ids):raise ValueError('Invalid alert ids')
        with transaction(self.path) as db:
            db.executemany('UPDATE platform_quota_alerts SET claimed=? WHERE id=? AND claimed IS NULL',[(time.time(),v) for v in ids])

    def claim_quota_alerts(self,limit=50):
        if type(limit) is not int or not 1<=limit<=100:raise ValueError('Invalid alert limit')
        with transaction(self.path) as db:
            rows=db.execute('SELECT * FROM platform_quota_alerts WHERE claimed IS NULL ORDER BY id LIMIT ?',(limit,)).fetchall()
            for row in rows:db.execute('UPDATE platform_quota_alerts SET claimed=? WHERE id=?',(time.time(),row['id']))
            return [dict(row) for row in rows]

    def role_permissions(self, actor, role, commands):
        self._owner(actor)
        if role not in ('User', 'Moderator', 'Admin') or not isinstance(commands,list) or len(commands)>500 or any(not isinstance(v,str) or len(v)>80 for v in commands): raise ValueError('Invalid permissions')
        from azella.bot_commands import CATALOG
        if set(commands) - set(CATALOG): raise ValueError('Unknown command')
        with transaction(self.path) as db:
            db.execute('INSERT INTO platform_role_permissions VALUES(?,?) ON CONFLICT(role) DO UPDATE SET document=excluded.document', (role,json.dumps(sorted(set(commands)))))
            self._audit(db,actor,'role_permissions',role)

    def passwords(self, actor, user_password=None, emergency_password=None):
        self._owner(actor)
        if user_password is not None and emergency_password is not None and user_password==emergency_password:raise ValueError('Emergency password must be separate')
        if user_password is not None and self.setting('emergency_password') and verify(user_password,self.setting('emergency_password')):raise ValueError('Emergency password must be separate')
        if emergency_password is not None and self.setting('user_password') and verify(emergency_password,self.setting('user_password')):raise ValueError('Emergency password must be separate')
        values = {k: password_hash(v) for k,v in [('user_password',user_password),('emergency_password',emergency_password)] if v is not None}
        if not values: raise ValueError('Password required')
        with transaction(self.path) as db:
            for key, value in values.items():
                db.execute('INSERT INTO platform_settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key,json.dumps(value)))
                self._audit(db, actor, key + '_changed')

    def authenticate(self, user_id, password, *, emergency=False):
        if type(user_id) is not int or user_id <= 0: return False
        kind = 'emergency' if emergency else 'user'
        now = time.time()
        # The transaction records a bounded attempt before expensive hashing.
        with transaction(self.path) as db:
            db.execute('DELETE FROM platform_auth_attempts WHERE created<?', (now-900,))
            if db.execute('SELECT count(*) FROM platform_auth_attempts WHERE user_id=? AND kind=?', (user_id,kind)).fetchone()[0] >= 5: return False
            db.execute('INSERT INTO platform_auth_attempts VALUES(?,?,?)', (user_id,kind,now))
            row = db.execute('SELECT value FROM platform_settings WHERE key=?', ('emergency_password' if emergency else 'user_password',)).fetchone()
            identity = db.execute("SELECT * FROM platform_identities WHERE kind='user' AND subject=?",(user_id,)).fetchone()
            if emergency:
                if user_id != self.owner_id or not self.owner_id: return False
            elif self._active(identity,now): return False
            encoded = json.loads(row['value']) if row else None
        success = bool(encoded and verify(password, encoded))
        with transaction(self.path) as db:
            # Re-check mutable policy after hash computation / concurrent revocation.
            identity = db.execute("SELECT * FROM platform_identities WHERE kind='user' AND subject=?",(user_id,)).fetchone()
            current = db.execute('SELECT value FROM platform_settings WHERE key=?', ('emergency_password' if emergency else 'user_password',)).fetchone()
            success = success and bool(current and json.loads(current['value'])==encoded) and (emergency or not self._active(identity,time.time()))
            if success:
                if emergency:
                    db.execute("INSERT INTO platform_identities(kind,subject,role,authenticated) VALUES('user',?,'Owner',1) ON CONFLICT(kind,subject) DO UPDATE SET role='Owner',enabled=1,allow_until=NULL,blocked_until=NULL,authenticated=1",(user_id,))
                else: db.execute("UPDATE platform_identities SET authenticated=1 WHERE kind='user' AND subject=?", (user_id,))
                db.execute('DELETE FROM platform_auth_attempts WHERE user_id=? AND kind=?',(user_id,kind))
            self._audit(db,user_id,'emergency_auth' if emergency else 'user_auth',user_id,'ok' if success else 'denied')
        return success

    def recovery_codes(self, actor):
        self._owner(actor)
        codes = [secrets.token_urlsafe(24) for _ in range(8)]
        with transaction(self.path) as db:
            db.execute('DELETE FROM platform_recovery')
            db.executemany('INSERT INTO platform_recovery(code,created) VALUES(?,?)',[(digest(c),time.time()) for c in codes])
            self._audit(db,actor,'recovery_codes_rotated')
        return codes

    def recover(self, owner_id, code):
        self._owner(owner_id)
        with transaction(self.path) as db:
            row = db.execute('UPDATE platform_recovery SET used=? WHERE code=? AND used IS NULL RETURNING code',(time.time(),digest(code))).fetchone()
            if not row: return False
            db.execute("INSERT INTO platform_identities(kind,subject,role,authenticated) VALUES('user',?,'Owner',1) ON CONFLICT(kind,subject) DO UPDATE SET role='Owner',enabled=1,blocked_until=NULL,allow_until=NULL,authenticated=1",(owner_id,))
            self._audit(db,owner_id,'owner_recovered')
        return True

    def request(self, user_id, username=''):
        self._identity('user',user_id)
        if not isinstance(username,str): raise ValueError('Invalid username')
        now = time.time(); cooldown = self.setting('request_cooldown',3600)
        with transaction(self.path) as db:
            identity = db.execute("SELECT * FROM platform_identities WHERE kind='user' AND subject=?",(user_id,)).fetchone()
            if identity and identity['blocked_until'] is not None and (identity['blocked_until']==-1 or not (isinstance(identity['blocked_until'], (int, float)) and identity['blocked_until'] <= now)): raise PermissionError('Blocked')
            previous = db.execute('SELECT * FROM platform_requests WHERE user_id=? ORDER BY id DESC LIMIT 1',(user_id,)).fetchone()
            if previous and previous['status']=='pending': return previous['id'],False
            if previous and previous['created']+cooldown>now: raise ValueError('Please wait before requesting again')
            row = db.execute('INSERT INTO platform_requests(user_id,username,created) VALUES(?,?,?) RETURNING id',(user_id,username[:100],now)).fetchone()
            self._audit(db,user_id,'access_requested',row['id'])
            return row['id'],True

    def decide(self, actor, ident, approve, *, plan_id=None, amount=30, unit='days'):
        self._owner(actor)
        if type(approve) is not bool: raise ValueError('Boolean required')
        expires = expiration(amount,unit) if approve else None
        with transaction(self.path) as db:
            row = db.execute("SELECT * FROM platform_requests WHERE id=? AND status='pending'",(int(ident),)).fetchone()
            if not row: raise ValueError('Request already decided')
            identity = db.execute("SELECT * FROM platform_identities WHERE kind='user' AND subject=?",(row['user_id'],)).fetchone()
            if identity and identity['blocked_until'] is not None and (identity['blocked_until']==-1 or not (isinstance(identity['blocked_until'], (int, float)) and identity['blocked_until'] <= time.time())): raise PermissionError('User blocked')
            if approve:
                terms = self._terms(db,plan_id)
                db.execute("INSERT INTO platform_identities(kind,subject) VALUES('user',?) ON CONFLICT(kind,subject) DO UPDATE SET enabled=1,allow_until=NULL",(row['user_id'],))
                self._grant(db,'user',row['user_id'],plan_id,terms,expires)
            db.execute('UPDATE platform_requests SET status=?,decided=?,actor=? WHERE id=?',('approved' if approve else 'rejected',time.time(),actor,ident))
            self._audit(db,actor,'access_approved' if approve else 'access_rejected',row['user_id'])
            return row['user_id']

    @staticmethod
    def _terms(db,plan_id):
        if plan_id is None: return dict(name='Gift access',price_minor=0,currency='EUR',gift=True)
        row = db.execute('SELECT document FROM platform_plans WHERE id=? AND archived=0',(int(plan_id),)).fetchone()
        if not row: raise ValueError('Active plan required')
        terms = json.loads(row['document'])
        # This operation is a gift, never a claim of collected revenue.
        return dict(terms,gift=True)

    def create_plan(self,actor,name,terms,clone_id=None):
        self._owner(actor)
        if not isinstance(name,str) or not name.strip() or len(name)>100 or not isinstance(terms,dict): raise ValueError('Invalid plan')
        allowed={'price_minor','currency','duration','unit','commands','modules','quotas','member_limit','member_quotas'}
        if set(terms)-allowed: raise ValueError('Unsupported plan fields')
        price=terms.get('price_minor',0)
        if type(price) is not int or not 0<=price<=10**10: raise ValueError('Invalid price')
        currency=terms.get('currency','EUR')
        if not isinstance(currency,str) or len(currency)!=3 or not currency.isascii() or not currency.isupper() or not currency.isalpha(): raise ValueError('Invalid currency')
        expiration(terms.get('duration',30),terms.get('unit','days'))
        for key in ('commands','modules'):
            if key in terms and (not isinstance(terms[key],list) or len(terms[key])>500 or any(not isinstance(v,str) or len(v)>80 for v in terms[key])): raise ValueError('Invalid entitlements')
        quotas=terms.get('quotas',{})
        if not isinstance(quotas,dict) or len(quotas)>50 or any(not isinstance(k,str) or len(k)>80 or (v is not None and (type(v) is not int or not 0<=v<=10**12)) for k,v in quotas.items()): raise ValueError('Invalid quotas')
        from azella.resource_quotas import SUPPORTED
        supported_quotas=SUPPORTED
        if set(quotas)-supported_quotas: raise ValueError('Unsupported quota; not enforced by runtime')
        member_quotas=terms.get('member_quotas',{})
        if not isinstance(member_quotas,dict) or set(member_quotas)-supported_quotas or any(v is not None and (type(v) is not int or not 0<=v<=10**12) for v in member_quotas.values()):raise ValueError('Invalid member quotas')
        if terms.get('member_limit') is not None and (type(terms['member_limit']) is not int or not 1<=terms['member_limit']<=1000000): raise ValueError('Invalid member limit')
        with transaction(self.path) as db:
            version = db.execute('SELECT COALESCE(max(version),0)+1 FROM platform_plans WHERE name=?',(name.strip(),)).fetchone()[0]
            document=dict(terms,name=name.strip(),price_minor=price,currency=currency)
            row=db.execute('INSERT INTO platform_plans(name,version,document,created) VALUES(?,?,?,?) RETURNING id',(name.strip(),version,json.dumps(document),time.time())).fetchone()
            self._audit(db,actor,'plan_version_created',row['id'])
            return row['id']

    def archive_plan(self,actor,ident,archived=True):
        self._owner(actor)
        if type(ident) is not int or type(archived) is not bool:raise ValueError('Invalid plan')
        with transaction(self.path) as db:
            if not db.execute('SELECT 1 FROM platform_plans WHERE id=?',(ident,)).fetchone():raise ValueError('Plan not found')
            db.execute('UPDATE platform_plans SET archived=? WHERE id=?',(int(archived),ident))
            self._audit(db,actor,'plan_archived' if archived else 'plan_restored',ident)

    @staticmethod
    def _grant(db,kind,subject,plan_id,terms,expires,renew_free=False):
        now=time.time()
        if kind in ('discord_user','discord_guild'):subject='discord:'+subject
        return db.execute('INSERT INTO platform_subscriptions(kind,subject,plan_id,terms,starts,expires,renew_free,created) VALUES(?,?,?,?,?,?,?,?) RETURNING id',(kind,subject,plan_id,json.dumps(terms),now,expires,int(renew_free),now)).fetchone()[0]

    def grant(self,actor,kind,subject,*,plan_id=None,amount=30,unit='days',renew_free=False):
        self._owner(actor);self._identity(kind,subject)
        if type(renew_free) is not bool: raise ValueError('Boolean required')
        expires=expiration(amount,unit)
        with transaction(self.path) as db:
            terms=self._terms(db,plan_id)
            # Free renewal is possible only when explicit gift/free agreement exists.
            terms.update(grant_duration=amount,grant_unit=unit)
            ident=self._grant(db,kind,subject,plan_id,terms,expires,renew_free)
            self._audit(db,actor,'subscription_gift',f'{kind}:{subject}')
            return ident

    def subscription_action(self,actor,ident,operation,*,amount=None,unit='days'):
        self._owner(actor)
        if operation not in ('suspend','restore','revoke','expire','extend','renew_free'): raise ValueError('Invalid subscription operation')
        if type(ident) is not int or ident <= 0: raise ValueError('Invalid subscription ID')
        if operation in ('suspend','restore','revoke') and amount is not None: raise ValueError('Amount is not supported for this operation')
        if operation == 'expire' and unit == 'lifetime': raise ValueError('Expiration cannot be lifetime')
        with transaction(self.path) as db:
            row=db.execute('SELECT * FROM platform_subscriptions WHERE id=?',(int(ident),)).fetchone()
            if not row: raise ValueError('Subscription not found')
            if operation in ('suspend','restore','revoke'):
                col='revoked' if operation=='revoke' else 'suspended'
                db.execute(f'UPDATE platform_subscriptions SET {col}=? WHERE id=?',(0 if operation=='restore' else 1,ident))
            elif operation in ('expire','extend'):
                expires=expiration(amount,unit,max(time.time(),row['expires'] or time.time()) if operation=='extend' else None)
                db.execute('UPDATE platform_subscriptions SET expires=? WHERE id=?',(expires,ident))
            else:
                if type(amount) is not bool: raise ValueError('Boolean required')
                terms=json.loads(row['terms'])
                if amount and not (terms.get('gift') or terms.get('price_minor',0)==0): raise ValueError('Paid renewal needs confirmed payment')
                db.execute('UPDATE platform_subscriptions SET renew_free=? WHERE id=?',(int(amount),ident))
            self._audit(db,actor,'subscription_'+operation,ident)

    def subscriptions(self,kind,subject):
        self._identity(kind,subject)
        if kind in ('discord_user','discord_guild'):subject='discord:'+subject
        with reading(self.path) as db:
            return [dict(r,terms=json.loads(r['terms'])) for r in db.execute('SELECT * FROM platform_subscriptions WHERE kind=? AND subject=? ORDER BY id DESC LIMIT 100',(kind,subject))]

    def request_renewal(self,user_id):
        with transaction(self.path) as db:
            db.execute("UPDATE platform_subscriptions SET renewal_requested=1 WHERE kind='user' AND subject=? AND revoked=0",(user_id,))
            self._audit(db,user_id,'renewal_requested',user_id)

    def renew_due_free(self,now=None):
        now=now or time.time();renewed=[]
        with transaction(self.path) as db:
            rows=db.execute('SELECT * FROM platform_subscriptions WHERE renew_free=1 AND expires<=? AND suspended=0 AND revoked=0 LIMIT 100',(now,)).fetchall()
            for row in rows:
                terms=json.loads(row['terms'])
                if not (terms.get('gift') or terms.get('price_minor',0)==0): continue
                expires=expiration(terms.get('grant_duration',terms.get('duration',30)),terms.get('grant_unit',terms.get('unit','days')),now)
                db.execute('UPDATE platform_subscriptions SET expires=? WHERE id=?',(expires,row['id']))
                self._audit(db,'worker','free_subscription_renewed',row['id']);renewed.append(row['id'])
        return renewed

    def claim_expiration_notices(self,now=None):
        """Claim before sending: restart/timeout never duplicates a reminder.

        Catch-up selects only the nearest remaining threshold, avoiding three
        messages at once after a restart. A changed expiry gets fresh reminders.
        """
        now=time.time() if now is None else now
        claimed=[]
        with transaction(self.path) as db:
            stop=db.execute("SELECT value FROM platform_settings WHERE key='emergency_stop'").fetchone()
            if stop and json.loads(stop['value']):return []
            rows=db.execute('SELECT * FROM platform_subscriptions WHERE expires>? AND expires<=? AND revoked=0 AND suspended=0 ORDER BY expires LIMIT 100',(now,now+7*86400)).fetchall()
            for row in rows:
                identity=db.execute('SELECT * FROM platform_identities WHERE kind=? AND subject=?',(row['kind'],row['subject'])).fetchone()
                if not identity or not identity['enabled'] or identity['blocked_until'] is not None and (identity['blocked_until']==-1 or not (isinstance(identity['blocked_until'], (int, float)) and identity['blocked_until'] <= now)):continue
                remaining=row['expires']-now
                threshold=1 if remaining<=86400 else 3 if remaining<=3*86400 else 7
                result=db.execute('INSERT OR IGNORE INTO platform_notices VALUES(?,?,?,?)',(row['id'],threshold,row['expires'],now))
                if result.rowcount:
                    claimed.append(dict(subscription_id=row['id'],kind=row['kind'],subject=row['subject'],expires=row['expires'],threshold=threshold))
                    self._audit(db,'worker','expiration_notice_claimed',row['id'])
        return claimed

    def notice_result(self,ident,outcome):
        if outcome not in ('sent','uncertain'):raise ValueError('Invalid outcome')
        with transaction(self.path) as db:self._audit(db,'worker','expiration_notice',ident,outcome)

    def overview(self):
        with reading(self.path) as db:
            return dict(flags=[dict(r) for r in db.execute('SELECT * FROM platform_flags ORDER BY scope,subject,module')],identities=[dict(r) for r in db.execute('SELECT * FROM platform_identities ORDER BY kind,subject LIMIT 1000')],plans=[dict(r,document=json.loads(r['document'])) for r in db.execute('SELECT * FROM platform_plans ORDER BY id DESC LIMIT 200')],requests=[dict(r) for r in db.execute('SELECT * FROM platform_requests ORDER BY id DESC LIMIT 200')],subscriptions=[dict(r,terms=json.loads(r['terms'])) for r in db.execute('SELECT * FROM platform_subscriptions ORDER BY id DESC LIMIT 500')],audit=[dict(r) for r in db.execute('SELECT * FROM platform_audit ORDER BY id DESC LIMIT 100')],permissions={r['role']:json.loads(r['document']) for r in db.execute('SELECT * FROM platform_role_permissions')},settings={r['key']:json.loads(r['value']) for r in db.execute("SELECT * FROM platform_settings WHERE key NOT IN ('user_password','emergency_password')")})


    def external_entitlement(self,kind,subject,command,*,required=True):
        self._identity(kind,subject)
        if kind not in ('discord_user','discord_guild'):raise ValueError('External scope required')
        from pathlib import Path
        if not Path(self.path).is_file():
            if required:raise PermissionError('Subscription store unavailable')
            return None
        with reading(self.path) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='platform_subscriptions'").fetchone():
                if required:raise PermissionError('Subscription store unavailable')
                return None
            row=db.execute('SELECT * FROM platform_subscriptions WHERE kind=? AND subject=? ORDER BY created DESC,id DESC LIMIT 1',(kind,'discord:'+subject)).fetchone()
            if not row:
                if required:raise PermissionError('Subscription required')
                return None
            now=time.time()
            if row['suspended'] or row['revoked'] or row['starts']>now or row['expires'] is not None and row['expires']<=now:raise PermissionError('Subscription inactive')
            terms=json.loads(row['terms'])
            if terms.get('commands') is not None and command not in terms['commands'] and command not in PUBLIC:raise PermissionError('Command not entitled')
            module='ai' if command=='ask' else 'library'
            if terms.get('modules') is not None and module not in terms['modules']:raise PermissionError('Feature not entitled')
            return dict(row,terms=terms)


def background_allowed(path, action, user_id=None, group_id=None):
    """Fail closed for attributed user-facing jobs in private mode."""
    if not enabled(): return True
    try:
        engine=AccessEngine(path)
        if engine.setting('emergency_stop',False) or engine.setting('maintenance',False):return False
        from azella.modules import MODULES,bot_module
        module=action if action in MODULES else bot_module(action)
        command={'imports':'studio_add','library':'search','ai':'ask','organizer':'hub','personal':'favorites','collections':'studio_collections','publishing':'schedulepost'}.get(action,action)
        return engine.authorize(user_id or 0, command, group_id=group_id, minimum='Moderator' if action in ('publishing','schedulepost') else 'User', require_password=user_id is not None,module_override=module).allowed
    except Exception: return False
