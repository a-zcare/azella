"""Reviewed configuration for group workspaces, menus and bounded automation.

Contains no credentials, accounts or executable user code. All documents are
strictly validated again when a single-use, actor-bound preview is applied.
"""
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from azella_core.catalog_storage import reading, transaction

DDL = '''
CREATE TABLE IF NOT EXISTS workspace_config(kind TEXT NOT NULL,scope INTEGER NOT NULL,ident TEXT NOT NULL,revision INTEGER NOT NULL,document TEXT NOT NULL,PRIMARY KEY(kind,scope,ident));
CREATE TABLE IF NOT EXISTS workspace_versions(id INTEGER PRIMARY KEY,kind TEXT NOT NULL,scope INTEGER NOT NULL,ident TEXT NOT NULL,revision INTEGER NOT NULL,document TEXT NOT NULL,actor TEXT NOT NULL,created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS workspace_versions_scope ON workspace_versions(scope,id DESC);
CREATE TABLE IF NOT EXISTS workspace_previews(token TEXT PRIMARY KEY,actor TEXT NOT NULL,fingerprint TEXT NOT NULL,operations TEXT NOT NULL,expires REAL NOT NULL,used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS workspace_jobs(id INTEGER PRIMARY KEY,scope INTEGER NOT NULL,rule TEXT NOT NULL,rule_revision INTEGER NOT NULL,slot TEXT NOT NULL,body TEXT NOT NULL,topic INTEGER,status TEXT NOT NULL,created REAL NOT NULL,remote_id INTEGER,error TEXT,approved_at REAL,UNIQUE(scope,rule,rule_revision,slot));
CREATE TABLE IF NOT EXISTS workspace_rule_cursors(scope INTEGER NOT NULL,rule TEXT NOT NULL,revision INTEGER NOT NULL,last_item INTEGER NOT NULL,PRIMARY KEY(scope,rule,revision));
CREATE TABLE IF NOT EXISTS workspace_health(id INTEGER PRIMARY KEY,scope INTEGER NOT NULL,created REAL NOT NULL,document TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS workspace_health_scope ON workspace_health(scope,id DESC);
CREATE TABLE IF NOT EXISTS workspace_issue_state(scope INTEGER NOT NULL,code TEXT NOT NULL,until REAL NOT NULL,actor TEXT NOT NULL,PRIMARY KEY(scope,code));
'''
GROUP_SETTINGS = {'recipes_enabled','shopping_enabled','antispam_enabled','events_enabled','polls_enabled','recommendations_enabled'}
ACTIONS = {
 'search':('Поиск','library','search'), 'watch':('Фильмы и сериалы','library','search'),
 'read':('Книги','library','search'), 'cook':('Рецепты','recipes','recipes'),
 'places':('Места','library','search'), 'random':('Случайное','random','random'),
 'favorites':('Избранное','personal','favorites'), 'lists':('Мои списки','personal','lists'),
 'tasks':('Заметки и задачи','organizer','hub'), 'activities':('Чем заняться','random','choose'),
 'decision':('Да / нет / возможно','random','yesno'), 'settings':('Настройки','personal','settings'),
 'help':('Помощь',None,'help'),
}
PRESETS = {
 'personal':dict(title='Личный помощник',modules=['organizer','reminders','random','personal','library'],actions=['tasks','activities','decision','search','favorites']),
 'family':dict(title='Семейная группа',modules=['library','personal','recipes','random'],actions=['search','cook','activities','decision','favorites']),
 'media':dict(title='Медиатека',modules=['library','random','personal'],actions=['watch','read','random','favorites','search']),
 'recipes':dict(title='Рецепты',modules=['library','recipes','personal'],actions=['cook','search','favorites','lists']),
 'moderation':dict(title='Модерация',modules=['cleanup','library'],actions=['search','help']),
}


def initialize(db):
    for statement in DDL.split(';'):
        if statement.strip():db.execute(statement)
    columns={r['name'] for r in db.execute('PRAGMA table_info(workspace_jobs)')}
    for name,kind in [('approved_at','REAL'),('item_id','INTEGER'),('approved_by_telegram','INTEGER')]:
        if name not in columns:db.execute('ALTER TABLE workspace_jobs ADD COLUMN '+name+' '+kind)


def encode(value):return json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'))


def scope_id(value):
    if type(value) is not int or not -(2**53-1)<=value<=0:raise ValueError('Нужен отрицательный ID группы или 0')
    return value


def label(value,limit=80):
    if not isinstance(value,str) or not value.strip() or len(value)>limit or any(ord(c)<32 for c in value):raise ValueError('Некорректное название')
    return value.strip()


def timezone(value):
    if not isinstance(value,str):raise ValueError('Нужен часовой пояс')
    try:ZoneInfo(value)
    except (ValueError,ZoneInfoNotFoundError):raise ValueError('Неизвестный часовой пояс') from None
    return value


def validate(kind,scope,ident,document):
    scope_id(scope)
    if not isinstance(ident,str) or not re.fullmatch(r'[a-z0-9_-]{1,40}',ident):raise ValueError('Некорректный ID настройки')
    if not isinstance(document,dict):raise ValueError('Нужен объект настроек')
    if kind=='group':
        if not scope or ident!='main' or set(document)-{'title','active','timezone','topics','settings'}:raise ValueError('Некорректная группа')
        if type(document.get('active')) is not bool:raise ValueError('Нужен статус группы')
        topics=document.get('topics',{})
        if not isinstance(topics,dict) or set(topics)-{'media','book','place','recipe'} or any(type(t) is not int or t<=0 or t>2**31-1 for t in topics.values()) or len(set(topics.values()))!=len(topics):raise ValueError('Темы: уникальные положительные ID')
        settings=document.get('settings',{})
        if not isinstance(settings,dict) or set(settings)-GROUP_SETTINGS or any(type(v) is not bool for v in settings.values()):raise ValueError('Неизвестные параметры группы')
        return dict(title=label(document.get('title')),active=document['active'],timezone=timezone(document.get('timezone','Europe/Riga')),topics=topics,settings=settings)
    if kind=='menu':
        if ident!='main' or set(document)-{'nodes'}:raise ValueError('Некорректное меню')
        nodes=document.get('nodes');seen=set()
        def walk(rows,depth):
            if not isinstance(rows,list) or not rows or len(rows)>20 or depth>2:raise ValueError('Меню: 1–20 кнопок на уровне, до двух уровней')
            result=[]
            for row in rows:
                if not isinstance(row,dict) or set(row)-{'id','label','action','children','audience'}:raise ValueError('Некорректная кнопка')
                key=row.get('id')
                if not isinstance(key,str) or not re.fullmatch(r'[a-z0-9_-]{1,24}',key) or key in seen:raise ValueError('ID кнопок должны быть уникальны')
                seen.add(key)
                if len(seen)>30:raise ValueError('Всего не больше 30 кнопок')
                audience=row.get('audience','users')
                if audience not in ('users','admins','owner'):raise ValueError('Неизвестная роль кнопки')
                value=dict(id=key,label=label(row.get('label'),50),audience=audience)
                if 'children' in row:
                    if 'action' in row:raise ValueError('Выбери действие или вложенное меню')
                    value['children']=walk(row['children'],depth+1)
                else:
                    if row.get('action') not in ACTIONS:raise ValueError('Неизвестное действие меню')
                    value['action']=row['action']
                result.append(value)
            return result
        return dict(nodes=walk(nodes,1))
    if kind=='rule':
        if set(document)-{'title','enabled','trigger','at','timezone','weekdays','category','topic','after_id'}:raise ValueError('Неизвестные параметры правила')
        if type(document.get('enabled')) is not bool:raise ValueError('Нужен статус правила')
        trigger=document.get('trigger','schedule')
        if trigger not in ('schedule','new_item'):raise ValueError('Неизвестное событие')
        if document.get('category') not in ('movie','series','book','place','recipe'):raise ValueError('Выбери категорию')
        at=document.get('at','18:00');days=document.get('weekdays',list(range(7)))
        if not isinstance(at,str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',at):raise ValueError('Время: ЧЧ:ММ')
        if not isinstance(days,list) or not days or len(days)>7 or any(type(d) is not int or d not in range(7) for d in days):raise ValueError('Выбери дни недели')
        topic=document.get('topic');after=document.get('after_id',0)
        if topic is not None and (type(topic) is not int or topic<=0):raise ValueError('Неверная тема')
        if type(after) is not int or after<0:raise ValueError('Неверный курсор новых записей')
        return dict(title=label(document.get('title')),enabled=document['enabled'],trigger=trigger,at=at,timezone=timezone(document.get('timezone','Europe/Riga')),weekdays=sorted(set(days)),category=document['category'],topic=topic,after_id=after)
    if kind=='modules':
        from azella import modules
        if ident!='main' or set(document)-{'enabled','settings'}:raise ValueError('Некорректные параметры модулей')
        modules.validate_changes(scope,document)
        if scope and set(document.get('enabled',{}))-modules.GROUP_MODULES:raise ValueError('Этот модуль настраивается глобально')
        return document
    if kind=='commands':
        from azella import bot_commands
        if ident!='main':raise ValueError('Некорректный профиль команд')
        return bot_commands.validate(scope,dict(document=document,revision=0))
    raise ValueError('Неизвестный вид настроек')


def records(path,kind=None,scopes=None):
    if not Path(path).is_file():return []
    with reading(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='workspace_config'").fetchone():return []
        rows=[dict(r) for r in db.execute('SELECT * FROM workspace_config ORDER BY scope,kind,ident')]
    return [dict(r,document=json.loads(r['document'])) for r in rows if (not kind or r['kind']==kind) and(scopes is None or r['scope'] in scopes)]


def record(path,kind,scope,ident='main'):
    empty=dict(kind=kind,scope=scope,ident=ident,revision=0,document={})
    if not Path(path).is_file():return empty
    with reading(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='workspace_config'").fetchone():return empty
        row=db.execute('SELECT * FROM workspace_config WHERE kind=? AND scope=? AND ident=?',(kind,scope,ident)).fetchone()
        return dict(row,document=json.loads(row['document'])) if row else empty


def version(db,kind,scope,ident,revision,document,actor):
    initialize(db)
    db.execute('INSERT INTO workspace_versions(kind,scope,ident,revision,document,actor,created) VALUES(?,?,?,?,?,?,?)',(kind,scope,ident,revision,encode(document),str(actor),time.time()))


def current(path,kind,scope,ident):
    if kind=='modules':
        from azella import modules
        value=modules.configuration(path,scope)
        return dict(revision=value.pop('revision'),document=value)
    if kind=='commands':
        from azella import bot_commands
        return bot_commands.config(path,scope)
    return record(path,kind,scope,ident)


def fingerprint(path,operations):
    from azella import modules,bot_commands
    value=[dict(kind=o['kind'],scope=o['scope'],ident=o['ident'],current=current(path,o['kind'],o['scope'],o['ident'])) for o in operations]
    value.extend([modules.fingerprint(path),bot_commands.signature(path)])
    return hashlib.sha256(encode(value).encode()).hexdigest()


def permitted(user,kind,scope):
    if user['role']=='admin':return True
    return user['role']=='group_admin' and scope<0 and scope in user.get('group_scopes',[]) and kind in ('group','menu','rule','modules','commands')


def preview(path,user,operations):
    if not isinstance(operations,list) or not 1<=len(operations)<=50:raise ValueError('От 1 до 50 изменений')
    clean=[];seen=set();changes=[]
    for op in operations:
        if not isinstance(op,dict) or set(op)-{'kind','scope','ident','revision','document'}:raise ValueError('Некорректное изменение')
        kind=op.get('kind');scope=scope_id(op.get('scope'));ident=op.get('ident','main')
        if not permitted(user,kind,scope):raise PermissionError('Нет доступа к этой области')
        if kind=='group' and user['role']!='admin' and not record(path,kind,scope)['revision']:raise PermissionError('Подключает группу общий администратор')
        value=validate(kind,scope,ident,op.get('document'))
        key=(kind,scope,ident)
        if key in seen:raise ValueError('Настройка указана дважды')
        seen.add(key);before=current(path,*key)
        if type(op.get('revision')) is not int or op['revision']!=before['revision']:raise ValueError('Настройки изменились. Обнови страницу.')
        if kind=='modules' and not scope:
            from azella import modules
            before=dict(before,document=dict(enabled=before['document'].get('enabled',{}),settings={k:modules.setting(k,path) for k in modules.FIELDS}))
        if kind=='group' and user['role']!='admin' and value['active']!=before['document']['active']:raise PermissionError('Подключение группы меняет общий администратор')
        if kind=='rule' and not before['revision'] and len(records(path,'rule',{scope}))>=50:raise ValueError('Не больше 50 правил на область')
        if kind=='group' and not before['revision'] and len(records(path,'group'))>=100:raise ValueError('Не больше 100 подключённых групп')
        clean.append(dict(kind=kind,scope=scope,ident=ident,revision=op['revision'],document=value))
        if value!=before['document']:changes.append(dict(kind=kind,scope=scope,ident=ident,before=before['document'],after=value))
    if not changes:raise ValueError('Нет изменений')
    token=secrets.token_urlsafe(32)
    with transaction(path) as db:
        initialize(db)
        db.execute('DELETE FROM workspace_previews WHERE expires<?',(time.time(),))
        db.execute('INSERT INTO workspace_previews VALUES(?,?,?,?,?,0)',(hashlib.sha256(token.encode()).hexdigest(),str(user['id']),fingerprint(path,clean),encode(clean),time.time()+300))
    return dict(token=token,changes=changes,expires_seconds=300)


def apply(path,user,token):
    if not isinstance(token,str) or not 20<=len(token)<=100:raise ValueError('Нужен предпросмотр')
    with transaction(path) as db:
        initialize(db)
        row=db.execute('SELECT * FROM workspace_previews WHERE token=? AND actor=? AND used=0 AND expires>?',(hashlib.sha256(token.encode()).hexdigest(),str(user['id']),time.time())).fetchone()
        if not row:raise ValueError('Предпросмотр истёк или использован')
        operations=json.loads(row['operations'])
        if fingerprint(path,operations)!=row['fingerprint']:raise ValueError('Настройки изменились. Проверь заново.')
        for op in operations:
            kind,scope,ident=op['kind'],op['scope'],op['ident'];value=validate(kind,scope,ident,op['document'])
            if not permitted(user,kind,scope):raise PermissionError('Права на область отозваны')
            before=current(path,kind,scope,ident)
            if kind=='group' and user['role']!='admin' and (not before['revision'] or value['active']!=before['document']['active']):raise PermissionError('Подключение группы меняет общий администратор')
            if kind=='modules':
                from azella import modules
                modules._write(db,path,scope,dict(value,revision=op['revision']),str(user['id']))
            elif kind=='commands':
                from azella import bot_commands
                bot_commands.initialize(db)
                version(db,kind,scope,ident,before['revision'],before['document'],user['id'])
                db.execute('INSERT INTO command_config VALUES(?,?,?) ON CONFLICT(scope) DO UPDATE SET revision=excluded.revision,document=excluded.document',(scope,op['revision']+1,encode(value)))
                db.execute('INSERT INTO command_audit(scope,actor,created,document) VALUES(?,?,?,?)',(scope,str(user['id']),time.time(),encode(value)))
                version(db,kind,scope,ident,op['revision']+1,value,user['id'])
            else:
                if kind=='rule' and not before['revision'] and db.execute("SELECT count(*) FROM workspace_config WHERE kind='rule' AND scope=?",(scope,)).fetchone()[0]>=50:raise ValueError('Не больше 50 правил на область')
                if kind=='group' and not before['revision'] and db.execute("SELECT count(*) FROM workspace_config WHERE kind='group'").fetchone()[0]>=100:raise ValueError('Не больше 100 подключённых групп')
                if not before['revision']:version(db,kind,scope,ident,0,{},user['id'])
                db.execute('INSERT INTO workspace_config VALUES(?,?,?,?,?) ON CONFLICT(kind,scope,ident) DO UPDATE SET revision=excluded.revision,document=excluded.document',(kind,scope,ident,op['revision']+1,encode(value)))
                version(db,kind,scope,ident,op['revision']+1,value,user['id'])
                if kind=='group' and scope==int(os.getenv('TARGET_CHAT_ID','0') or 0):
                    for key in GROUP_SETTINGS:db.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,'true' if value['settings'].get(key,False) else 'false'))
        db.execute('UPDATE workspace_previews SET used=1 WHERE token=?',(row['token'],))
    return dict(ok=True)


def history(path,user):
    with transaction(path) as db:
        initialize(db)
        rows=[dict(r) for r in db.execute('SELECT * FROM workspace_versions ORDER BY id DESC LIMIT 500')]
    return [dict(r,document=json.loads(r['document'])) for r in rows if permitted(user,r['kind'],r['scope'])][:100]


def export(path,user):
    from azella import modules,bot_commands
    rows=[dict(kind=r['kind'],scope=r['scope'],ident=r['ident'],revision=r['revision'],document=r['document']) for r in records(path) if permitted(user,r['kind'],r['scope'])]
    scopes={0} if user['role']=='admin' else set(user.get('group_scopes',[]))
    if user['role']=='admin':scopes.update(r['scope'] for r in records(path,'group'))
    for scope in sorted(scopes):
        for kind in ('modules','commands'):
            value=current(path,kind,scope,'main');doc=value['document']
            if kind=='modules' and scope==0:doc=dict(doc,settings={key:modules.setting(key,path) for key in modules.FIELDS})
            rows.append(dict(kind=kind,scope=scope,ident='main',revision=value['revision'],document=doc))
    return dict(format='azella-configuration',version=1,operations=rows,notice='Без ключей, аккаунтов, сессий, каталога и личных записей. Импорт требует проверки текущих версий.')


def import_operations(path,data):
    if not isinstance(data,dict) or data.get('format')!='azella-configuration' or data.get('version')!=1 or not isinstance(data.get('operations'),list):raise ValueError('Нужен экспорт конфигурации Azella версии 1')
    if len(data['operations'])>50:raise ValueError('Импортируй не больше 50 настроек за раз')
    return [dict(op,revision=current(path,op['kind'],scope_id(op['scope']),op.get('ident','main'))['revision']) for op in data['operations']]


def preset(path,key,scope):
    from azella import modules
    if key not in PRESETS:raise ValueError('Неизвестный набор')
    if scope and key=='personal':raise ValueError('Личный помощник настраивается в глобальной области')
    selected=PRESETS[key];allowed=modules.GROUP_MODULES if scope else modules.MODULES.keys()
    settings={'bot_recipes_enabled':True,'bot_shopping_enabled':True} if not scope and key in ('recipes','family') else {}
    # Additive: unrelated modules, provider gates, deletion modes and budgets are preserved.
    operations=[dict(kind='modules',scope=scope,ident='main',revision=modules.configuration(path,scope)['revision'],document=dict(enabled={m:True for m in selected['modules'] if m in allowed},settings=settings)),dict(kind='menu',scope=scope,ident='main',revision=record(path,'menu',scope)['revision'],document=dict(nodes=[dict(id=a,label=ACTIONS[a][0],action=a,audience='users') for a in selected['actions']]))]
    if scope and key in ('recipes','family'):
        from azella.group_workspaces import groups
        group=next((r for r in groups(path,int(os.getenv('TARGET_CHAT_ID','0') or 0)) if r['scope']==scope),None)
        if not group:raise ValueError('Сначала подключи группу в мастере')
        doc=dict(group['document'],settings=dict(group['document']['settings'],recipes_enabled=True,shopping_enabled=True))
        operations.append(dict(kind='group',scope=scope,ident='main',revision=group['revision'],document=doc))
    return operations
