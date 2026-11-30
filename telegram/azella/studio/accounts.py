"""Account controls and granular grants. Session checks load current grants every time."""
import json
from datetime import datetime, timedelta, timezone
import secrets
from azella.studio.auth import digest, password_hash, verify
from azella.studio.domain import text

CAPABILITIES = {'library','ai','draft','publish'}
DEFAULT_GRANTS = {'admin':CAPABILITIES,'editor':{'library','draft'},'viewer':set(),'group_admin':set()}


def scopes(value):
    if not isinstance(value,list) or len(value)>100 or any(type(v) is not int or not -(2**53)<v<0 for v in value):raise ValueError('Укажи до 100 отрицательных ID групп')
    return sorted(set(value))


def manages_group(user,scope):
    return user['role']=='admin' or (user['role']=='group_admin' and type(scope) is int and scope<0 and scope in user.get('group_scopes',[]))


def allows(user, capability):
    if user['role']=='group_admin':return False
    if user['role']=='admin':
        return True
    return user.get('capabilities',{}).get(capability, capability in DEFAULT_GRANTS[user['role']]) is True


def can_view_unreviewed(user):
    """Editorial grants may inspect drafts; ordinary readers see approved facts."""
    return any(allows(user,grant) for grant in ('library','publish'))


class Accounts:
    def list_users(self):
        return self.query('SELECT id,username,role,enabled,capabilities,telegram_id,group_scopes FROM studio_users ORDER BY id')

    def account_action(self, actor, ident, operation, data):
        ident=int(ident)
        with self.connection() as db:
            # Serialize last-admin checks across simultaneous role/enable changes.
            db.execute('SELECT pg_advisory_xact_lock(1891700130)')
            user=db.execute('SELECT * FROM studio_users WHERE id=%s FOR UPDATE',(ident,)).fetchone()
            if not user:
                raise ValueError('Пользователь не найден')
            if operation=='grants':
                grants=data.get('capabilities',{})
                role=data.get('role',user['role'])
                if role not in DEFAULT_GRANTS or not isinstance(grants,dict) or set(grants)-CAPABILITIES or any(type(v) is not bool for v in grants.values()):
                    raise ValueError('Некорректные права')
                if role=='group_admin' and any(grants.values()):raise ValueError('Администратору группы нельзя выдать глобальные права. Выбери другую роль для доступа к общей библиотеке.')
                groups=scopes(data.get('group_scopes',user['group_scopes']))
                if role=='group_admin' and not groups:raise ValueError('Назначь хотя бы одну группу')
                enabled=data.get('enabled',user['enabled'])
                if type(enabled) is not bool:
                    raise ValueError('Некорректный статус')
                if user['role']=='admin' and user['enabled'] and (role!='admin' or not enabled):
                    if db.execute("SELECT count(*) AS n FROM studio_users WHERE role='admin' AND enabled").fetchone()['n']<=1:
                        raise ValueError('Нельзя отключить последнего администратора')
                db.execute('UPDATE studio_users SET role=%s,enabled=%s,capabilities=%s::jsonb,group_scopes=%s::jsonb WHERE id=%s',(role,enabled,json.dumps(grants),json.dumps(groups),ident))
                if not enabled or(role!='admin' and not grants.get('draft',role=='editor')):
                    db.execute('UPDATE studio_series SET enabled=false WHERE user_id=%s',(ident,))
                if not enabled or(role!='admin' and not grants.get('library',role=='editor')):
                    db.execute('UPDATE studio_sources SET enabled=false,generation=generation+1,claim_token=NULL,claimed_at=NULL WHERE user_id=%s',(ident,))
                if not enabled or(role!='admin' and not grants.get('publish',False)):
                    db.execute("INSERT INTO studio_post_versions(post_id,revision,snapshot,user_id) SELECT p.id,p.revision,to_jsonb(p),%s FROM studio_posts p WHERE p.approved_by=%s AND p.status IN ('approved','scheduled')",(actor,ident))
                    db.execute("UPDATE studio_posts SET status='draft',approved_by=NULL,scheduled_at=NULL,revision=revision+1 WHERE approved_by=%s AND status IN ('approved','scheduled')",(ident,))
            elif operation=='reset_password':
                db.execute('UPDATE studio_users SET password=%s WHERE id=%s',(password_hash(data['password']),ident))
            elif operation=='unlink_telegram':
                db.execute('UPDATE studio_users SET telegram_id=NULL WHERE id=%s',(ident,))
            elif operation!='revoke_sessions':
                raise ValueError('Неизвестная операция')
            db.execute('DELETE FROM studio_sessions WHERE user_id=%s',(ident,))
            db.execute('DELETE FROM studio_link_codes WHERE user_id=%s',(ident,))
            self.audit(db,actor,'account_'+operation,{'id':ident,**({'role':role,'enabled':enabled,'capabilities':grants,'group_scopes':groups} if operation=='grants' else {})})

    def change_password(self, ident, old_password, new_password):
        with self.connection() as db:
            user=db.execute('SELECT password FROM studio_users WHERE id=%s AND enabled FOR UPDATE',(ident,)).fetchone()
            if not user or not verify(old_password,user['password']):
                raise ValueError('Текущий пароль неверен')
            db.execute('UPDATE studio_users SET password=%s WHERE id=%s',(password_hash(new_password),ident))
            db.execute('DELETE FROM studio_sessions WHERE user_id=%s',(ident,))
            db.execute('DELETE FROM studio_link_codes WHERE user_id=%s',(ident,))
            self.audit(db,ident,'password_changed')

    def link_code(self, user):
        code=secrets.token_urlsafe(24)
        with self.connection() as db:
            db.execute('DELETE FROM studio_link_codes WHERE user_id=%s OR expires_at<now()',(user,))
            db.execute('INSERT INTO studio_link_codes VALUES(%s,%s,%s)',(digest(code),user,datetime.now(timezone.utc)+timedelta(minutes=5)))
        return code

    def redeem_link(self, code, telegram_id):
        with self.connection() as db:
            row=db.execute('DELETE FROM studio_link_codes WHERE token=%s AND expires_at>now() RETURNING user_id',(digest(code),)).fetchone()
            if not row:
                raise ValueError('Код истёк или уже использован')
            current=db.execute('SELECT telegram_id FROM studio_users WHERE id=%s AND enabled FOR UPDATE',(row['user_id'],)).fetchone()
            if not current or (current['telegram_id'] and current['telegram_id']!=telegram_id):
                raise ValueError('Сначала отвяжи старый Telegram через администратора')
            db.execute('UPDATE studio_users SET telegram_id=%s WHERE id=%s',(int(telegram_id),row['user_id']))
            self.audit(db,row['user_id'],'telegram_linked')
            return row['user_id']

    def collections(self, user, reviewed_only=False):
        if reviewed_only:
            return self.query("""SELECT c.*,COALESCE(jsonb_agg(ci.item_id) FILTER(WHERE ci.item_id IS NOT NULL AND EXISTS(SELECT 1 FROM studio_items i WHERE i.id=ci.item_id AND i.trashed_at IS NULL AND NOT i.archived AND i.lifecycle IN ('approved','published'))),'[]') AS item_ids
                FROM studio_collections c LEFT JOIN studio_collection_items ci ON ci.collection_id=c.id WHERE c.user_id=%s AND c.library_key='global' AND c.mode='manual' GROUP BY c.id ORDER BY c.id""",(user,))
        return self.query('''SELECT c.*,COALESCE(jsonb_agg(ci.item_id) FILTER(WHERE ci.item_id IS NOT NULL),'[]') AS item_ids
            FROM studio_collections c LEFT JOIN studio_collection_items ci ON ci.collection_id=c.id
            WHERE c.user_id=%s AND c.library_key='global' AND c.mode='manual' GROUP BY c.id ORDER BY c.id''',(user,))

    def collection_action(self,user,data,reviewed_only=False):
        with self.connection() as db:
            if data.get('operation')=='create':
                return db.execute('INSERT INTO studio_collections(user_id,name) VALUES(%s,%s) RETURNING id',(user,text(data['name'],100))).fetchone()['id']
            row=db.execute("SELECT id FROM studio_collections WHERE id=%s AND user_id=%s AND library_key='global' AND mode='manual' FOR UPDATE",(int(data['id']),user)).fetchone()
            if not row:
                raise ValueError('Коллекция недоступна')
            if data['operation']=='add':
                if reviewed_only and not db.execute("SELECT id FROM studio_items WHERE id=%s AND trashed_at IS NULL AND NOT archived AND lifecycle IN ('approved','published') FOR SHARE",(int(data['item_id']),)).fetchone():raise ValueError('Карточка недоступна')
                db.execute('INSERT INTO studio_collection_items VALUES(%s,%s) ON CONFLICT DO NOTHING',(row['id'],int(data['item_id'])))
            elif data['operation']=='remove':
                db.execute('DELETE FROM studio_collection_items WHERE collection_id=%s AND item_id=%s',(row['id'],int(data['item_id'])))
            elif data['operation']=='rename':
                db.execute('UPDATE studio_collections SET name=%s WHERE id=%s',(text(data['name'],100),row['id']))
            else:
                raise ValueError('Неизвестная операция')
            db.execute('UPDATE studio_collections SET revision=revision+1,updated_at=now() WHERE id=%s',(row['id'],))
            return row['id']


    def collection_items(self, user, ident, offset=0, limit=60, reviewed_only=False):
        ident, offset, limit = int(ident), max(0, int(offset)), max(1, min(100, int(limit)))
        with self.connection() as db:
            if not db.execute("SELECT id FROM studio_collections WHERE id=%s AND user_id=%s AND library_key='global' AND mode='manual'", (ident, user)).fetchone():
                raise ValueError('Коллекция недоступна')
            rows = db.execute('''SELECT i.id,i.title,i.kind,i.archived FROM studio_items i
                JOIN studio_collection_items ci ON ci.item_id=i.id
                WHERE ci.collection_id=%s AND i.trashed_at IS NULL AND (%s OR (NOT i.archived AND i.lifecycle IN ('approved','published'))) ORDER BY i.id DESC LIMIT %s OFFSET %s''', (ident,not reviewed_only, limit+1, offset)).fetchall()
            return dict(rows=rows[:limit], has_more=len(rows)>limit, offset=offset, limit=limit)


    def active_sessions(self,token):
        return self.query("SELECT s.id,s.user_id,u.username,s.created_at,s.expires_at,(s.token=%s) AS current FROM studio_sessions s JOIN studio_users u ON u.id=s.user_id WHERE s.expires_at>now() ORDER BY s.id DESC LIMIT 300",(digest(token),))

    def revoke_session(self,actor,ident):
        with self.connection() as db:
            row=db.execute('DELETE FROM studio_sessions WHERE id=%s RETURNING user_id',(int(ident),)).fetchone()
            if not row:raise ValueError('Сессия уже завершена')
            self.audit(db,actor,'session_revoked',{'session_id':int(ident),'user_id':row['user_id']})
