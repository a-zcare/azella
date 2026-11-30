"""Explicit chat-scoped roles. Telegram rights remain an additional check."""
from enum import IntEnum
import json
from azella_core.catalog_storage import transaction

DDL='''CREATE TABLE IF NOT EXISTS azella_roles(chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
role TEXT NOT NULL CHECK(role IN ('ADMIN','MODERATOR','USER')),PRIMARY KEY(chat_id,user_id));'''

class Role(IntEnum):
    USER=0
    MODERATOR=1
    ADMIN=2
    OWNER=3

REQUIRED={'read':Role.USER,'moderate':Role.MODERATOR,'catalog':Role.ADMIN,'avatars':Role.ADMIN,
          'roles':Role.ADMIN,'system':Role.OWNER}

class PermissionService:
    def __init__(self,path,owner_id,admins=()):
        self.path=path
        self.owner_id=owner_id
        self.admins=frozenset(admins)

    def role(self,user,chat):
        from azella.platform_access import enabled,AccessEngine
        if enabled():
            from azella.modules import configuration_path
            engine=AccessEngine(configuration_path(self.path)[0],self.owner_id)
            if self.owner_id and user==self.owner_id:return Role.OWNER
            identity=engine.identity('user',user)
            if engine._active(identity,__import__('time').time()):return Role.USER
            return {'User':Role.USER,'Moderator':Role.MODERATOR,'Admin':Role.ADMIN}.get(identity['role'],Role.USER)
        if self.owner_id and user==self.owner_id:return Role.OWNER
        if user in self.admins:return Role.ADMIN
        with transaction(self.path) as db:
            row=db.execute('SELECT role FROM azella_roles WHERE chat_id=? AND user_id=?',(chat,user)).fetchone()
            return Role[row[0]] if row else Role.USER

    def allows(self,user,chat,action):
        from azella.platform_access import enabled,AccessEngine
        if enabled():
            if action not in REQUIRED:return False
            from azella.modules import configuration_path
            return AccessEngine(configuration_path(self.path)[0],self.owner_id).authorize(user,'access',group_id=chat if chat and chat<0 else None,minimum=REQUIRED[action].name.title()).allowed
        return action in REQUIRED and self.role(user,chat)>=REQUIRED[action]

    def assign(self,actor,chat,target,role,*,confirmed=False):
        if not confirmed:raise PermissionError('Confirmation required')
        from azella.platform_access import enabled,AccessEngine
        if enabled():
            if role not in ('USER','MODERATOR','ADMIN'):raise ValueError('Invalid role')
            from azella.modules import configuration_path
            engine=AccessEngine(configuration_path(self.path)[0],self.owner_id)
            engine._owner(actor)
            if target==actor or target==self.owner_id:raise PermissionError('Protected identity')
            current=engine.identity('user',target)
            if not current:raise PermissionError('Allowlisted identity required')
            engine.allow(actor,'user',target,role={'USER':'User','MODERATOR':'Moderator','ADMIN':'Admin'}[role],allow_until=current['allow_until'])
            return
        if type(target) is not int or target<=0 or target==actor or target==self.owner_id or target in self.admins:
            raise PermissionError('Protected identity or self assignment')
        if role not in ('USER','MODERATOR','ADMIN'):raise ValueError('Invalid role')
        if type(chat) is not int or chat>=0:raise ValueError('Group scope required')
        with transaction(self.path) as db:
            def effective(user):
                if self.owner_id and user==self.owner_id:return Role.OWNER
                if user in self.admins:return Role.ADMIN
                row=db.execute('SELECT role FROM azella_roles WHERE chat_id=? AND user_id=?',(chat,user)).fetchone()
                return Role[row[0]] if row else Role.USER
            actor_role=effective(actor)
            if actor_role<Role.ADMIN or (role=='ADMIN' and actor_role!=Role.OWNER) or effective(target)>=actor_role:
                raise PermissionError('Insufficient role')
            db.execute('INSERT INTO azella_roles VALUES(?,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET role=excluded.role',(chat,target,role))
            db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)',('role_changed',actor,json.dumps({'chat_id':chat,'target':target,'role':role})))

    def can_moderate(self,actor,chat,target):
        return actor!=target and self.role(actor,chat)>=Role.MODERATOR and self.role(actor,chat)>self.role(target,chat)
