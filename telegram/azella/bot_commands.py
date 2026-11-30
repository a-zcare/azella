"""Command availability and Telegram menu profiles. Owner access cannot be reduced."""
import asyncio
import hashlib
import json
import secrets
import time
from pathlib import Path
from azella_core.catalog_storage import reading,transaction
from azella.command_menu import PUBLIC_COMMANDS,OWNER_COMMANDS,GROUP_COMMANDS,GROUP_ADMIN_COMMANDS,COMMAND_LANGUAGES
from azella_core.command_catalog import ADMIN_COMMANDS
from azella import modules

EXTRA_USER=(('reminders','Ближайшие напоминания'),('recipe','Открыть рецепты'),('kitchen','Мои продукты'),('shopping','Список покупок'),('preferences','Предпочтения'),('recommend','Подобрать из каталога'),('mealplan','План питания'),('language','Язык интерфейса'),('poll','Голосование'),('event','Событие'),('rate','Оценить'),('reviews','Отзывы'),('badges','Достижения'),('recipe_import','Импорт рецепта'),('substitute','Замена ингредиентов'),('studio_link','Связать Studio'),('studio_collections','Коллекции Studio'),('studio_add','Черновик в Studio'))
EXTRA_USER+=(('ai_memory','Память AI'),('platform_link','Связать Discord'),('platform_unlink','Удалить связь с Discord'),('platform_data','Данные моей платформы'))
EXTRA_USER+=(('mylibrary','Моя личная библиотека'),('ask','Спросить AI'),('filter','Фильтры поиска'),('history','История'),('mylist','Мои отметки'),('stats','Статистика каталога'))
EXTRA_ADMIN=(('admin','Администрирование'),('cleanup_manual','Ручная очистка'),('clearwarn','Снять предупреждения'),('warnings','Предупреждения'),('reformat','Обработка каталога'),('restore','Восстановление'),('unban','Разбанить'),('review_moderate','Модерация отзывов'),('ai_status','Статус AI'))
ALIASES={'cleanup_manual':'cleanup_now','cleanup_settings':'cleanup_settings','cleanup_on':'cleanup_on','cleanup_off':'cleanup_off','cleanup_preview':'cleanup_preview','cleanup_status':'cleanup_status','cleanup':'cleanup','catalog_enrich':'catalog_enrich','system_settings':'system_settings'}
OWNER_EXTRA=(('commands','Все команды владельца'),)
CATALOG={}
for audience,entries in (('users',PUBLIC_COMMANDS+EXTRA_USER),('admins',ADMIN_COMMANDS+EXTRA_ADMIN),('owner',OWNER_COMMANDS+OWNER_EXTRA)):
    for name,description in entries:
        if name not in CATALOG or audience=='owner':CATALOG[name]=dict(name=name,description=description,audience=audience,module=modules.bot_module(name))
# Match handler authority, rather than inferring permissions from the legacy menu scope.
CATALOG['roles']['audience']='admins'
CATALOG['reset_random']['audience']='users'
CATALOG['add']['audience']='owner'
PROFILES=('default','private','groups','admins')
DDL='''CREATE TABLE IF NOT EXISTS command_config(scope INTEGER PRIMARY KEY,revision INTEGER NOT NULL,document TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS command_audit(id INTEGER PRIMARY KEY,scope INTEGER NOT NULL,actor TEXT NOT NULL,created REAL NOT NULL,document TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS command_previews(token TEXT PRIMARY KEY,scope INTEGER NOT NULL,actor TEXT NOT NULL,document TEXT NOT NULL,fingerprint TEXT NOT NULL,expires REAL NOT NULL,used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS command_runtime(key TEXT PRIMARY KEY,document TEXT NOT NULL);'''


def initialize(db):
    for statement in DDL.split(';'):
        if statement.strip():db.execute(statement)


def defaults():
    users=[name for name,c in CATALOG.items() if c['audience']=='users']
    admins=[name for name,c in CATALOG.items() if c['audience']!='owner']
    public=[name for name,_ in PUBLIC_COMMANDS]
    admin=[name for name in dict.fromkeys([*public,*(name for name,_ in ADMIN_COMMANDS+EXTRA_ADMIN)]) if CATALOG[name]['audience']!='owner']
    return dict(allowed_users=users,allowed_admins=admins,menus=dict(default=public,private=public,groups=[name for name,_ in GROUP_COMMANDS],admins=admin))


def _load(db,scope):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='command_config'").fetchone():return dict(revision=0,document={})
    row=db.execute('SELECT * FROM command_config WHERE scope=?',(scope,)).fetchone()
    return dict(revision=row['revision'],document=json.loads(row['document'])) if row else dict(revision=0,document={})


def config(path,scope=0):
    if not Path(path).is_file():return dict(revision=0,document={})
    with reading(path) as db:return _load(db,scope)


def compose(base,group=None):
    result=defaults();result.update({k:v for k,v in base.items() if k!='menus'});result['menus'].update(base.get('menus',{}))
    if group is not None:
        for key in ('allowed_users','allowed_admins'):
            if key in group:result[key]=[name for name in result[key] if name in group[key]]
        result['menus'].update(group.get('menus',{}))
    return result


def effective(path,scope=0):
    return compose(config(path)['document'],config(path,scope)['document'] if scope<0 else None)


def signature(path,scope=None):
    if scope is not None:value=[config(path),config(path,scope),modules.enabled('commands',path)]
    else:
        rows=[]
        if Path(path).is_file():
            with reading(path) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='command_config'").fetchone():rows=[dict(r) for r in db.execute('SELECT * FROM command_config ORDER BY scope')]
        roles=[]
        if Path(path).is_file():
            with reading(path) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='azella_roles'").fetchone():roles=[dict(r) for r in db.execute("SELECT chat_id,user_id,role FROM azella_roles ORDER BY chat_id,user_id")]
        value=[rows,roles,modules.enabled('commands',path)]
    from azella.workspace_config import records
    value.append(records(path,'group',None if scope is None else {scope}))
    value.append([GROUP_COMMANDS,GROUP_ADMIN_COMMANDS,COMMAND_LANGUAGES])
    return hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()


def validate(scope,data):
    if type(scope) is not int or not -(2**53)<scope<=0:raise ValueError('Неверная группа')
    if not isinstance(data,dict) or type(data.get('revision')) is not int:raise ValueError('Нужна версия настроек')
    document=data.get('document')
    if not isinstance(document,dict) or set(document)-{'allowed_users','allowed_admins','menus'}:raise ValueError('Неверные настройки команд. Доступ владельца не настраивается.')
    for key,audience in (('allowed_users','users'),('allowed_admins','admins')):
        if key not in document:continue
        values=document[key]
        if not isinstance(values,list) or len(values)>200 or any(not isinstance(n,str) for n in values) or len(set(values))!=len(values) or any(not isinstance(n,str) or n not in CATALOG or CATALOG[n]['audience']=='owner' or(audience=='users' and CATALOG[n]['audience']!='users') for n in values):raise ValueError('Список содержит команды другой роли или неизвестные команды')
    menus=document.get('menus',{})
    if not isinstance(menus,dict) or set(menus)-set(('groups','admins') if scope else PROFILES):raise ValueError('Профиль меню не доступен в этой области')
    for profile,names in menus.items():
        audience='allowed_admins' if profile=='admins' else 'allowed_users'
        allowed=document.get(audience,defaults()[audience])
        if not isinstance(names,list) or len(names)>100 or any(not isinstance(n,str) for n in names) or len(set(names))!=len(names) or any(not isinstance(n,str) or n not in allowed for n in names):raise ValueError('В меню — до 100 разрешённых команд соответствующей роли')
    return document


def snapshot(path,scope=0):
    current=config(path,scope);value=effective(path,scope);history=[];runtime={}
    if Path(path).is_file():
        with reading(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='command_audit'").fetchone():history=[dict(r) for r in db.execute('SELECT actor,created,document FROM command_audit WHERE scope=? ORDER BY id DESC LIMIT 30',(scope,))]
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='command_runtime'").fetchone():
                row=db.execute("SELECT document FROM command_runtime WHERE key='menus'").fetchone()
                if row:runtime=json.loads(row[0])
    pending=(runtime.get('acknowledged',{}).get('group:'+str(scope))!=signature(path,scope) or any(label.startswith('group:'+str(scope)+':') for label in runtime.get('pending_scopes',[]))) if scope else runtime.get('signature')!=signature(path) or runtime.get('status')!='ok'
    public_runtime={key:runtime[key] for key in ('status','updated_at') if key in runtime}
    if scope:
        public_runtime['status']='ok' if not pending else 'unverified'
        public_runtime['pending_scopes']=[label for label in runtime.get('pending_scopes',[]) if label.startswith('group:'+str(scope)+':')]
    else:public_runtime['pending_scopes']=runtime.get('pending_scopes',[])
    return dict(scope=scope,revision=current['revision'],document=value,global_document=effective(path),override=current['document'],catalog=list(CATALOG.values()),profiles=list(('groups','admins') if scope else PROFILES),fingerprint=signature(path,scope),runtime=public_runtime,pending=pending,history=history,owner_access='all',customization_enabled=modules.enabled('commands',path),menu_limit=100,owner_menu_count=min(100,len(CATALOG)))


def preview(path,scope,data,actor):
    document=validate(scope,data)
    with transaction(path) as db:
        initialize(db);current=_load(db,scope)
        if current['revision']!=data['revision'] or(data.get('fingerprint') and data['fingerprint']!=signature(path,scope)):raise ValueError('Команды изменились. Обнови страницу.')
        before=effective(path,scope);after=compose(config(path)['document'],document) if scope else compose(document)
        changes=[]
        for key in ('allowed_users','allowed_admins'):
            if set(before[key])!=set(after[key]):changes.append(dict(field=key,added=sorted(set(after[key])-set(before[key])),removed=sorted(set(before[key])-set(after[key]))))
        for key in document.get('menus',{}):
            if before['menus'][key]!=after['menus'][key]:changes.append(dict(field='menu:'+key,before=before['menus'][key],after=after['menus'][key]))
        if not changes and document!=current['document']:changes.append(dict(field='inheritance',before=current['document'],after=document))
        if not changes:raise ValueError('Нет изменений')
        token=secrets.token_urlsafe(24)
        db.execute('DELETE FROM command_previews WHERE expires<?',(time.time(),))
        db.execute('INSERT INTO command_previews VALUES(?,?,?,?,?,?,0)',(hashlib.sha256(token.encode()).hexdigest(),scope,str(actor),json.dumps(data),signature(path,scope),time.time()+300))
    return dict(token=token,changes=changes,owner_access='all')


def apply(path,scope,token,actor):
    if not isinstance(token,str):raise ValueError('Нужен предпросмотр')
    with transaction(path) as db:
        initialize(db)
        row=db.execute('SELECT * FROM command_previews WHERE token=? AND scope=? AND actor=? AND expires>? AND used=0',(hashlib.sha256(token.encode()).hexdigest(),scope,str(actor),time.time())).fetchone()
        if not row or row['fingerprint']!=signature(path,scope):raise ValueError('Предпросмотр истёк, использован или команды уже изменились')
        from azella.workspace_config import version
        before=_load(db,scope)
        version(db,'commands',scope,'main',before['revision'],before['document'],actor)
        data=json.loads(row['document']);document=validate(scope,data);revision=_load(db,scope)['revision']+1
        version(db,'commands',scope,'main',revision,document,actor)
        db.execute('INSERT INTO command_config VALUES(?,?,?) ON CONFLICT(scope) DO UPDATE SET revision=excluded.revision,document=excluded.document',(scope,revision,json.dumps(document)))
        db.execute('INSERT INTO command_audit(scope,actor,created,document) VALUES(?,?,?,?)',(scope,str(actor),time.time(),json.dumps(document)))
        db.execute('UPDATE command_previews SET used=1 WHERE token=?',(row['token'],))
    return dict(ok=True,pending=True)


def allowed(path,name,*,admin=False,owner=False,scope=0):
    path,scope=modules.configuration_path(path,scope)
    if owner or not modules.enabled('commands',path):return True
    if name not in CATALOG:name=ALIASES.get(name,name)
    if name not in CATALOG:return True # Existing handlers remain the authority for extensions not in the catalog.
    minimum=CATALOG[name]['audience']
    if minimum=='owner' or(minimum=='admins' and not admin):return False
    return name in effective(path,scope)['allowed_admins' if admin else 'allowed_users']


def menu_entries(path,profile,scope=0,*,group_menu=False):
    if scope:
        from azella.workspace_config import record
        registration=record(path,'group',scope)
        if registration['revision'] and not registration['document']['active']:return []
    value=effective(path,scope) if modules.enabled('commands',path) else defaults()
    key='allowed_admins' if profile=='admins' else 'allowed_users'
    names=value['menus'][profile]
    # Old Studio snapshots persisted the previous complete default. Recognize
    # only that exact legacy list, without rewriting stored configuration.
    if profile=='groups' and names==[name for name,_ in PUBLIC_COMMANDS]:names=[name for name,_ in GROUP_COMMANDS]
    if profile=='admins' and (scope<0 or group_menu):
        names=[name for name,_ in GROUP_COMMANDS+GROUP_ADMIN_COMMANDS if name in names]
    return [(name,CATALOG[name]['description']) for name in names if name in value[key]][:100]


def callback_command(value):
    if value.startswith('catalogpub:'):return 'publish'
    if value.startswith('chance:'):return 'yesno' if value.endswith('decision') else 'do'
    if value.startswith('random:'):return 'random'
    if value.startswith('mod:'):return 'review'
    if value.startswith('role:'):return 'roles'
    if value.startswith('rf:'):return 'reformat'
    if value.startswith('docs:'):return 'documents'
    if value.startswith('rag:'):return 'document_answer'
    if value.startswith('cleanup_'):return 'cleanup_now' if value.startswith('cleanup_manual') else 'cleanup'
    if value.startswith('x:'):
        parts=value.split(':')
        family=parts[1] if len(parts)>1 else ''
        if family in ('shop','shopping'):return 'shopping'
        if family=='pantry':return 'kitchen'
        if family in ('import','import_cancel'):return 'recipe_import'
    if value.startswith('ui:'):return 'search'
    if value.startswith(('fav:','done:','skip:')):return 'favorites'
    if value.startswith('hub:'):return 'reminders' if value.endswith(':upcoming') else 'hub'
    if value.startswith('voice:'):return 'voice'
    if value.startswith('image:'):return 'photo'
    if value.startswith(('sm:','stickers:')):return 'stickers'
    if value.startswith('rc2'):return 'recipes'
    if value.startswith('v1:'):
        return {'watch':'search','read':'search','places':'search','search':'search','cook':'recipes','mine':'favorites','activity':'do','decision':'yesno','random':'random'}.get(value.split(':')[1])
    return None


def admin_targets(path,admin_ids,target_chat_id):
    admins=set(admin_ids)
    if Path(path).is_file():
        with reading(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='azella_roles'").fetchone():admins.update(r[0] for r in db.execute("SELECT DISTINCT user_id FROM azella_roles WHERE role='ADMIN' AND chat_id=? LIMIT 200",(target_chat_id or 0,)))
    return admins


def runtime(path):
    if Path(path).is_file():
        with reading(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='command_runtime'").fetchone():
                row=db.execute("SELECT document FROM command_runtime WHERE key='menus'").fetchone()
                if row:return json.loads(row[0])
    return {}


async def apply_menus(bot,path,owner_id,target_chat_id=None,admin_ids=()):
    from aiogram.types import BotCommand,BotCommandScopeDefault,BotCommandScopeAllPrivateChats,BotCommandScopeAllGroupChats,BotCommandScopeAllChatAdministrators,BotCommandScopeChat,BotCommandScopeChatAdministrators,BotCommandScopeChatMember,MenuButtonCommands
    initial=await asyncio.to_thread(signature,path);errors=[];acknowledged={}
    previous=await asyncio.to_thread(runtime,path)
    async def send(entries,scope,label):
        try:
            await bot.set_my_commands([BotCommand(command=name,description=description) for name,description in entries],scope=scope)
            return True
        except asyncio.CancelledError:raise
        except Exception:errors.append(label);return False
    async def remove(scope,label,languages=('',)):
        ok=True
        for language in languages:
            try:
                if language:await bot.delete_my_commands(scope=scope,language_code=language)
                else:await bot.delete_my_commands(scope=scope)
            except asyncio.CancelledError:raise
            except Exception:errors.append(label+(':'+language if language else ''));ok=False
        return ok
    profiles=[('default',BotCommandScopeDefault()),('private',BotCommandScopeAllPrivateChats()),('groups',BotCommandScopeAllGroupChats()),('admins',BotCommandScopeAllChatAdministrators())]
    for profile,scope in profiles:
        await send(await asyncio.to_thread(menu_entries,path,profile,group_menu=profile=='admins'),scope,'global:'+profile)
        if profile in ('groups','admins'):await remove(scope,'global:'+profile+':localized',COMMAND_LANGUAGES)
    groups=set()
    if target_chat_id and target_chat_id<0:groups.add(target_chat_id)
    if Path(path).is_file():
        with reading(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='command_config'").fetchone():groups.update(r[0] for r in db.execute('SELECT scope FROM command_config WHERE scope<0'))
    from azella.workspace_config import records
    groups.update(r['scope'] for r in records(path,'group'))
    # Track narrower scopes: removed groups/roles must not leave a command list
    # that overrides the global compact fallback after a restart.
    members=set()
    for group in sorted(groups):
        known_admins=set(admin_ids)|set(previous.get('admin_ids',[]))|set(previous.get('owner_ids',[]))
        for ident in known_admins-{owner_id}:members.add((group,ident))
        if owner_id:members.add((group,owner_id))
    if Path(path).is_file():
        with reading(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='azella_roles'").fetchone():
                for row in db.execute("SELECT chat_id,user_id FROM azella_roles WHERE role='ADMIN' AND chat_id<0"):
                    if row[0] in groups:members.add((row[0],row[1]))
    for group in sorted(groups):
        normal_scope=BotCommandScopeChat(chat_id=group);admin_scope=BotCommandScopeChatAdministrators(chat_id=group)
        normal=await send(await asyncio.to_thread(menu_entries,path,'groups',group),normal_scope,'group:'+str(group)+':users')
        admin=await send(await asyncio.to_thread(menu_entries,path,'admins',group),admin_scope,'group:'+str(group)+':admins')
        localized=await remove(normal_scope,'group:'+str(group)+':users:localized',COMMAND_LANGUAGES)
        localized=await remove(admin_scope,'group:'+str(group)+':admins:localized',COMMAND_LANGUAGES) and localized
        if normal and admin and localized:acknowledged['group:'+str(group)]=await asyncio.to_thread(signature,path,group)
    for group in sorted(set(previous.get('group_ids',[]))-groups):
        for scope,label in ((BotCommandScopeChat(chat_id=group),'users'),(BotCommandScopeChatAdministrators(chat_id=group),'admins')):
            await remove(scope,'group:'+str(group)+':'+label+':revoke',('',*COMMAND_LANGUAGES))
    old_members={tuple(pair) for pair in previous.get('member_scopes',[])}
    # These per-user group overrides take precedence over every group/admin
    # profile. Remove known historical overrides and inherit the correct scope.
    for group,ident in sorted(old_members|members):
        await remove(BotCommandScopeChatMember(chat_id=group,user_id=ident),'group:'+str(group)+':member:'+str(ident)+':revoke',('',*COMMAND_LANGUAGES))
    admins=await asyncio.to_thread(admin_targets,path,admin_ids,target_chat_id)
    obsolete=(set(previous.get('admin_ids',[]))|set(previous.get('owner_ids',[])))-admins-{owner_id}
    for ident in obsolete:await remove(BotCommandScopeChat(chat_id=ident),'private:'+str(ident)+':revoke')
    for ident in admins-{owner_id}:await send(await asyncio.to_thread(menu_entries,path,'admins'),BotCommandScopeChat(chat_id=ident),'private:'+str(ident)+':admin')
    if owner_id:
        entries=list(dict(PUBLIC_COMMANDS+ADMIN_COMMANDS+OWNER_COMMANDS+OWNER_EXTRA+EXTRA_USER+EXTRA_ADMIN).items())[:100]
        await send(entries,BotCommandScopeChat(chat_id=owner_id),'private:'+str(owner_id)+':owner')
    try:await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except asyncio.CancelledError:raise
    except Exception:errors.append('menu_button')
    if await asyncio.to_thread(signature,path)!=initial:errors.append('configuration_changed');acknowledged={}
    return dict(errors=errors,acknowledged=acknowledged,configuration_signature=initial,admin_ids=sorted(admins),owner_ids=[owner_id] if owner_id else [],group_ids=sorted(groups),member_scopes=[list(pair) for pair in sorted(old_members|members)] if errors else [])


async def synchronize(bot,path,owner_id,target_chat_id=None,admin_ids=()):
    """One awaited startup/update pass; persist only command synchronization state."""
    previous=await asyncio.to_thread(runtime,path)
    try:
        result=await apply_menus(bot,path,owner_id,target_chat_id,admin_ids)
        ok=not result['errors']
        state=dict(previous,status='ok' if ok else 'error',updated_at=time.time(),pending_scopes=result['errors'],acknowledged=dict(previous.get('acknowledged',{}),**result['acknowledged']))
        for key in ('admin_ids','owner_ids','group_ids','member_scopes'):
            state[key]=result[key] if ok else sorted({tuple(v) if isinstance(v,list) else v for v in previous.get(key,[])+result[key]})
        if ok:state['signature']=result['configuration_signature']
    except asyncio.CancelledError:raise
    except Exception:state=dict(previous,status='error',updated_at=time.time())
    def save():
        with transaction(path) as db:
            initialize(db);db.execute("INSERT INTO command_runtime VALUES('menus',?) ON CONFLICT(key) DO UPDATE SET document=excluded.document",(json.dumps(state),))
    await asyncio.to_thread(save)
    return state


async def worker(bot,path,owner_id,target_chat_id=None,admin_ids=(),*,initial_signature=None):
    applied=initial_signature
    while True:
        wanted=await asyncio.to_thread(signature,path)
        if wanted!=applied:
            try:
                state=await synchronize(bot,path,owner_id,target_chat_id,admin_ids)
                if state['status']=='ok':applied=state['signature']
            except asyncio.CancelledError:raise
            except Exception:pass
        await asyncio.sleep(60)
