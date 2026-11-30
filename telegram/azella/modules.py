"""Shared, live module switches for Studio and the bot. No credentials in configuration."""
import json
import os
import hashlib
import secrets
import time
from pathlib import Path
from datetime import datetime, timezone
from azella_core.catalog_storage import reading, transaction

# Settings deliberately exclude tokens, identity/permissions, hosts and arbitrary environment.
MODULES = {
 'commands': ('Команды бота','Доступность команд и меню Telegram по ролям. У владельца доступ ко всем командам.',True,()),
 'library': ('Библиотека и поиск', 'Каталог, карточки, единый поиск и экспорт.', True, ()),
 'personal': ('Моё', 'Избранное, отметки и покупки.', True, ()),
 'collections': ('Коллекции Studio', 'Личные подборки и рубрики.', True, ()),
 'organizer': ('Заметки и задачи', 'Личные записи, совместные списки и голосования.', True, ()),
 'reminders': ('Напоминания', 'Личные уведомления и повторение задач.', True, ()),
 'random': ('Случайный выбор', 'Кубики и подбор занятий по условиям.', True, ()),
 'recipes': ('Рецепты', 'Поиск рецептов и работа с ингредиентами.', True, ()),
 'imports': ('Импорт', 'Предпросмотр и подтверждение загрузки материалов.', True, ()),
 'sources': ('Источники', 'Проверка сохранённых источников без автопубликации.', True, ('STUDIO_SOURCES_ENABLED',)),
 'ai': ('AI-помощник', 'Вопросы и подготовка текстов через настроенного провайдера.', True, ()),
 'photos': ('Анализ фотографий', 'Существующий анализ фото через /photo; требуется провайдер.', True, ()),
 'documents': ('Документы', 'Личные документы и поиск по ним.', True, ()),
 'cleanup': ('Очистка сообщений', 'Безопасная ручная и автоматическая очистка отслеживаемых сообщений.', True, ()),
 'voice': ('Голосовые', 'Короткие голосовые: расшифровка через Gemini с отдельным согласием.', False, ()),
 'media': ('Медиатека', 'Файлы и изображения карточек.', True, ()),
 'publishing': ('Публикации', 'Черновики, расписания и согласованная отправка.', True, ('STUDIO_PUBLISHING_ENABLED',)),
 'sync': ('Синхронизация', 'Обмен каталогом Studio и Telegram.', True, ('STUDIO_SYNC_ENABLED',)),
 'enrichment': ('Метаданные', 'Поиск фактов и заполнение карточек.', True, ('STUDIO_ENRICHMENT_ENABLED',)),
 'covers': ('Обложки', 'Загрузка обложек в медиатеку.', True, ('STUDIO_COVERS_ENABLED',)),
 'quality': ('Проверка качества', 'Похожие записи и недостающие поля.', True, ('STUDIO_QUALITY_ENABLED',)),
 'stickers': ('Стикеры', 'Управление через бота с отдельными правами.', True, ()),
}
GROUP_MODULES={'library','personal','random','recipes','ai','cleanup','publishing'}
DEPENDENCIES={'photos':('ai',),'voice':('ai',),'reminders':('organizer',),'quality':('library',),'covers':('library',),'enrichment':('library',),'sync':('library',),'collections':('library',),'sources':('imports',),'recipes':('library',)}
FIELD_MODULES={'timezone':'organizer','task_limit':'organizer','reminder_batch':'reminders','voice_seconds':'voice','activities':'random','bot_stickers_enabled':'stickers','bot_recipes_enabled':'recipes','bot_shopping_enabled':'personal'}
FIELDS = {
 'timezone': dict(label='Часовой пояс новых личных профилей', type='timezone', default='Europe/Riga'),
 'task_limit': dict(label='Личных записей на пользователя, включая корзину', type='int', min=10, max=2000, default=300),
 'reminder_batch': dict(label='Уведомлений за проход обработчика', type='int', min=1, max=50, default=10),
 'voice_seconds': dict(label='Максимальная длительность голосовых, секунд',type='int',min=1,max=30,default=30),
 'activities': dict(label='12 занятий для кубика · по одному в строке', type='activities', default=''),
}
FIELDS.update({
 'bot_stickers_enabled':dict(label='Разрешить Sticker Manager в боте',type='bool',default=False,storage='stickers_enabled'),
 'bot_recipes_enabled':dict(label='Разрешить рецепты в группе',type='bool',default=False,storage='recipes_enabled'),
 'bot_shopping_enabled':dict(label='Разрешить список покупок',type='bool',default=False,storage='shopping_enabled'),
 'bot_ai_enabled':dict(label='Разрешить ответы AI',type='bool',default=False,storage='ai_enabled'),
 'bot_ai_external_enabled':dict(label='Разрешить запросы к внешнему AI-провайдеру',type='bool',default=False,storage='ai_external_enabled'),
 'bot_ai_user_limit':dict(label='AI-запросов на пользователя в сутки',type='int',min=1,max=100,default=5,storage='ai_user_daily_limit'),
 'bot_ai_global_limit':dict(label='AI-запросов всего в сутки',type='int',min=1,max=1000,default=20,storage='ai_global_daily_limit'),
 'bot_ai_monthly_budget':dict(label='Месячный бюджет AI в микро-USD · 0 без отдельного месячного ограничения',type='int',min=0,max=1000000000,default=0,storage='ai_monthly_budget_microusd'),
 'bot_ai_warning_low':dict(label='Первый порог предупреждения AI, %',type='int',min=1,max=100,default=50,storage='ai_warning_low'),
 'bot_ai_warning_high':dict(label='Второй порог предупреждения AI, %',type='int',min=1,max=100,default=80,storage='ai_warning_high'),
 'bot_ai_budget':dict(label='Суточный бюджет AI в микро-USD (1 USD = 1000000)',type='int',min=0,max=1000000000,default=0,storage='ai_daily_budget_microusd'),
 'bot_ai_input_price':dict(label='Цена миллиона входных токенов в микро-USD',type='int',min=0,max=1000000000,default=0,storage='ai_input_microusd_per_million'),
 'bot_ai_output_price':dict(label='Цена миллиона выходных токенов в микро-USD',type='int',min=0,max=1000000000,default=0,storage='ai_output_microusd_per_million'),
})
SCHEMA = '''CREATE TABLE IF NOT EXISTS module_config(scope INTEGER PRIMARY KEY,revision INTEGER NOT NULL,document TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS module_audit(id INTEGER PRIMARY KEY,scope INTEGER NOT NULL,actor TEXT NOT NULL,created_at TEXT NOT NULL,details TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS module_previews(token TEXT PRIMARY KEY,actor TEXT NOT NULL,scope INTEGER NOT NULL,document TEXT NOT NULL,fingerprint TEXT NOT NULL,expires REAL NOT NULL,used INTEGER NOT NULL DEFAULT 0);'''


_DATABASES = {}
def register_database(child,root,scope):
    _DATABASES[str(Path(child).resolve())]=(str(root),scope)

def configuration_path(path,scope=0):
    return _DATABASES.get(str(Path(path).resolve()),(path,scope))


def database(): return os.getenv('DATABASE_PATH', 'data/azella.sqlite3')


def _load(db, scope):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='module_config'").fetchone(): return {'revision':0,'enabled':{},'settings':{}}
    row=db.execute('SELECT revision,document FROM module_config WHERE scope=?',(scope,)).fetchone()
    return dict(json.loads(row['document']),revision=row['revision']) if row else {'revision':0,'enabled':{},'settings':{}}


def configuration(path=None, scope=0):
    path=path or database()
    if not Path(path).is_file():return {'revision':0,'enabled':{},'settings':{}}
    with reading(path) as db:return _load(db,scope)


def states(path=None,scope=0):
    """One read transaction per request; never cache across live changes."""
    path,scope=configuration_path(path or database(),scope)
    global_config={'enabled':{}};group=None;paused=False
    if Path(path).is_file():
        with reading(path) as db:
            db.execute('BEGIN')
            global_config=_load(db,0)
            if scope<0:
                group=_load(db,scope)
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='workspace_config'").fetchone():
                    row=db.execute("SELECT document FROM workspace_config WHERE kind='group' AND scope=? AND ident='main'",(scope,)).fetchone()
                    paused=bool(row and not json.loads(row['document'])['active'])
    result={}
    def active(key):
        if key not in result:
            requested=global_config['enabled'].get(key,MODULES[key][2]) and (not group or group['enabled'].get(key,True))
            result[key]=bool(not paused and requested and all(active(parent) for parent in DEPENDENCIES.get(key,())))
        return result[key]
    for key in MODULES:active(key)
    return result


def enabled(name,path=None,scope=0):
    return states(path,scope).get(name,False) if name in MODULES else False


def blocked_groups(name,path=None):
    path=path or database()
    if not Path(path).is_file():return []
    with reading(path) as db:
        db.execute('BEGIN');excluded=set()
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='module_config'").fetchone():
            excluded.update(str(row['scope']) for row in db.execute('SELECT scope,document FROM module_config WHERE scope<0') if json.loads(row['document']).get('enabled',{}).get(name) is False)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='workspace_config'").fetchone():
            excluded.update(str(row['scope']) for row in db.execute("SELECT scope,document FROM workspace_config WHERE kind='group' AND scope<0") if not json.loads(row['document'])['active'])
        return sorted(excluded)


def setting(name,path=None):
    field=FIELDS[name];path=configuration_path(path or database())[0]
    if name=='activities' and Path(path).is_file():
        with reading(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='settings'").fetchone():
                legacy=db.execute("SELECT value FROM settings WHERE key='activities_json'").fetchone()
                if legacy and legacy[0]:
                    from azella.random_tools import load_activities
                    return '\n'.join(v for pair in load_activities(legacy[0]) for v in pair)
    if field.get('storage') and Path(path).is_file():
        with reading(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='settings'").fetchone():
                row=db.execute('SELECT value FROM settings WHERE key=?',(field['storage'],)).fetchone()
                if row is None and name=='bot_ai_external_enabled':row=db.execute("SELECT value FROM settings WHERE key='ai_paid_enabled'").fetchone()
                if row:
                    try:return row[0]=='true' if field['type']=='bool' else int(row[0])
                    except ValueError:pass
    return configuration(path)['settings'].get(name,field['default'])


def validate_changes(scope,data):
    if type(scope) is not int or not -(2**63)<=scope<=0:raise ValueError('Область: 0 для всех или отрицательный ID группы')
    if not isinstance(data,dict):raise ValueError('Нужен объект настроек')
    switches=data.get('enabled',{}); settings=data.get('settings',{})
    if not isinstance(switches,dict) or set(switches)-MODULES.keys() or any(type(v) is not bool and not(scope<0 and v is None) for v in switches.values()):raise ValueError('Неверные переключатели')
    if not isinstance(settings,dict) or set(settings)-FIELDS.keys() or (scope and settings):raise ValueError('Неизвестные параметры или параметры группы')
    for key,value in settings.items():
        field=FIELDS[key]
        if field['type']=='bool' and type(value) is not bool:raise ValueError('Нужен переключатель: '+key)
        if field['type']=='int' and (type(value) is not int or not field['min']<=value<=field['max']):raise ValueError('Параметр вне диапазона: '+key)
        if field['type']=='timezone':
            from zoneinfo import ZoneInfo,ZoneInfoNotFoundError
            try:ZoneInfo(value)
            except (ZoneInfoNotFoundError,TypeError,ValueError):raise ValueError('Неизвестный часовой пояс') from None
        if field['type']=='activities' and not isinstance(value,str):raise ValueError('Нужен текст занятий')
        if field['type']=='activities' and value:
            from azella.random_tools import validate_activities
            if not isinstance(value,str):raise ValueError('Нужны 12 строк')
            rows=value.splitlines()
            validate_activities([rows[i:i+2] for i in range(0,len(rows),2)])
    return switches,settings


def _write(db,path,scope,data,actor):
    switches,settings=validate_changes(scope,data)
    for statement in SCHEMA.split(';'):
        if statement.strip():db.execute(statement)
    current=_load(db,scope)
    from azella.workspace_config import version
    before=dict(enabled=dict(current['enabled']),settings={k:setting(k,path) for k in FIELDS} if not scope else {})
    version(db,'modules',scope,'main',current['revision'],before,actor)
    if type(data.get('revision')) is not int or current['revision']!=data['revision']:raise ValueError('Настройки изменились. Обнови страницу.')
    for key,value in switches.items():
        if value is None:current['enabled'].pop(key,None)
        else:current['enabled'][key]=value
    current['settings'].update(settings)
    if 'activities' in settings:
        db.execute('CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
        db.execute("INSERT INTO settings VALUES('activities_json','') ON CONFLICT(key) DO UPDATE SET value=''")
    for key,value in settings.items():
        if FIELDS[key].get('storage'):
            db.execute('CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
            encoded=('true' if value else 'false') if FIELDS[key]['type']=='bool' else str(value)
            db.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(FIELDS[key]['storage'],encoded))
    revision=current.pop('revision')+1
    db.execute('INSERT INTO module_config VALUES(?,?,?) ON CONFLICT(scope) DO UPDATE SET revision=excluded.revision,document=excluded.document',(scope,revision,json.dumps(current,ensure_ascii=False)))
    db.execute('INSERT INTO module_audit(scope,actor,created_at,details) VALUES(?,?,?,?)',(scope,str(actor),datetime.now(timezone.utc).isoformat(),json.dumps({'enabled':switches,'settings':settings},ensure_ascii=False)))
    version(db,'modules',scope,'main',revision,dict(enabled=current['enabled'],settings=dict(before['settings'],**settings) if not scope else {}),actor)
    return revision


def update(path,scope,data,actor):
    validate_changes(scope,data)
    with transaction(path) as db:return _write(db,path,scope,data,actor)


def fingerprint(path,scope=0):
    value=[configuration(path),configuration(path,scope) if scope else None,{key:setting(key,path) for key in FIELDS}]
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def preview(path,scope,data,actor):
    switches,settings=validate_changes(scope,data)
    with transaction(path) as db:
        for statement in SCHEMA.split(';'):
            if statement.strip():db.execute(statement)
        current=_load(db,scope)
        if type(data.get('revision')) is not int or data['revision']!=current['revision']:raise ValueError('Настройки изменились. Обнови страницу.')
        stamp=fingerprint(path,scope)
        if data.get('fingerprint') and data['fingerprint']!=stamp:raise ValueError('Настройки бота или группы уже изменились. Обнови страницу.')
        changes=[]
        for key,value in switches.items():
            before=current['enabled'].get(key,None if scope else MODULES[key][2])
            if before!=value:changes.append(dict(field='module:'+key,label=MODULES[key][0],before=before,after=value))
        for key,value in settings.items():
            before=setting(key,path)
            if before!=value:changes.append(dict(field='setting:'+key,label=FIELDS[key]['label'],before=before,after=value))
        if not changes:raise ValueError('Нет изменений для сохранения')
        token=secrets.token_urlsafe(24)
        db.execute('DELETE FROM module_previews WHERE expires<?',(time.time(),))
        db.execute('INSERT INTO module_previews VALUES(?,?,?,?,?,?,0)',(hashlib.sha256(token.encode()).hexdigest(),str(actor),scope,json.dumps(data,ensure_ascii=False),stamp,time.time()+300))
    return dict(token=token,changes=changes,expires_seconds=300,scope=scope)


def apply_preview(path,scope,token,actor):
    if not isinstance(token,str) or not 20<=len(token)<=100:raise ValueError('Нужен действующий предпросмотр')
    key=hashlib.sha256(token.encode()).hexdigest()
    with transaction(path) as db:
        row=db.execute('SELECT * FROM module_previews WHERE token=? AND actor=? AND scope=? AND used=0 AND expires>?',(key,str(actor),scope,time.time())).fetchone()
        if not row:raise ValueError('Предпросмотр истёк или уже использован')
        if fingerprint(path,scope)!=row['fingerprint']:raise ValueError('После предпросмотра настройки изменились. Проверь их заново.')
        revision=_write(db,path,scope,json.loads(row['document']),actor)
        db.execute('UPDATE module_previews SET used=1 WHERE token=?',(key,))
        return revision


def snapshot(path=None,scope=0):
    path=path or database();cfg=configuration(path,scope);global_cfg=configuration(path);rows=[]
    effective_states=states(path,scope);values={key:setting(key,path) for key in FIELDS}
    for key,(title,description,default,envs) in MODULES.items():
        inherited=global_cfg['enabled'].get(key,default)
        override=cfg['enabled'].get(key) if scope else None
        requested=cfg['enabled'].get(key,True) if scope else inherited
        conditions=[]
        if scope and not inherited:conditions.append('Отключён глобально')
        for parent in DEPENDENCIES.get(key,()):
            if not effective_states[parent]:conditions.append('Нужно включить: '+MODULES[parent][0])
        for env in envs:
            if os.getenv(env,'false' if env=='STUDIO_PUBLISHING_ENABLED' else 'true').lower()!='true':conditions.append('Запуск ограничен '+env)
        if key=='ai':
            if not values['bot_ai_enabled']:conditions.append('Ответы AI не разрешены в параметрах')
            provider=os.getenv('AI_PROVIDER','none').lower()
            if provider not in ('gemini','ollama','legacy'):conditions.append('Не выбран AI_PROVIDER')
            if provider=='gemini' and not(os.getenv('GEMINI_API_KEY') and os.getenv('GEMINI_MODEL')):conditions.append('Нужны GEMINI_API_KEY и GEMINI_MODEL')
            if provider!='ollama' and (not values['bot_ai_external_enabled'] or values['bot_ai_budget']<=0 or values['bot_ai_input_price']<=0 or values['bot_ai_output_price']<=0):conditions.append('Нужны разрешение внешнего AI, бюджет и цены токенов')
        if key=='stickers' and not values['bot_stickers_enabled']:conditions.append('Sticker Manager не разрешён в параметрах')
        if key in ('photos','voice') and not(os.getenv('GEMINI_API_KEY') and os.getenv('GEMINI_MODEL') and os.getenv('AI_PROVIDER','').lower()=='gemini'):conditions.append('Нужен настроенный Gemini')
        effective=effective_states[key]
        status='off' if not requested else 'blocked' if not effective else 'setup' if conditions else 'unverified'
        fields=[name for name in FIELDS if FIELD_MODULES.get(name,'ai' if name.startswith('bot_ai_') else '')==key]
        rows.append(dict(id=key,title=title,description=description,enabled=requested,effective=effective,runtime_allowed=not conditions,available=True,status=status,conditions=conditions,dependencies=list(DEPENDENCIES.get(key,())),fields=fields,override=override,inherited=inherited,group_configurable=key in GROUP_MODULES))
    history=[]
    if Path(path).is_file():
        with reading(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='module_audit'").fetchone():history=[dict(r) for r in db.execute('SELECT * FROM module_audit WHERE scope=? ORDER BY id DESC LIMIT 50',(scope,))]
    return dict(scope=scope,revision=cfg['revision'],modules=rows,settings=values,fields=FIELDS,history=history,connected=Path(path).is_file(),fingerprint=fingerprint(path,scope))


def api_module(path):
    if path in ('/api/automation/views','/api/automation/typed-proposal'):return 'library'
    if path in ('/api/automation/preferences','/api/automation/recommendations','/api/automation/alerts'):return 'personal'
    if path in ('/api/automation/scoped-primary','/api/automation/media-info'):return 'media'
    if path.startswith('/api/automation'):return 'media' if path.endswith('/images') else 'library' if path.endswith('/assistant') else 'enrichment'
    if path.startswith('/api/library2'):return 'collections' if '/collections' in path else 'library'
    if path.startswith('/api/content/items/') and path.endswith('/media'):return 'media'
    if path.startswith('/api/catalog-publishing'):return 'publishing'
    if path in ('/api/taxonomy','/api/tags','/api/genres','/api/dashboard'):return 'library'
    if path.startswith('/api/personal-library/') and (path.endswith('/images') or '/images/' in path or '/media/' in path or '/storage' in path):return 'media'
    if path.startswith('/api/storage'):return 'media'
    if path.startswith('/api/stickers'):return 'stickers'
    if path.startswith(('/api/transfers','/api/library-quality','/api/recycle/groups')):return 'library'
    prefixes=[('/api/personal-library/import','imports'),('/api/personal-library','library'),('/api/recycle','library'),('/api/content/enrichment','enrichment'),('/api/content/media','media'),('/api/content','library'),('/api/import','imports'),('/api/sources','sources'),('/api/collections','collections'),('/api/organizer','organizer'),('/api/ai','ai'),('/api/media','media'),('/api/posts','publishing'),('/api/series','publishing'),('/api/legacy-schedules','publishing'),('/api/enrich','enrichment'),('/api/metadata','enrichment'),('/api/covers','covers'),('/api/quality','quality'),('/api/sync','sync'),('/api/me','personal'),('/api/items','library'),('/api/export','library')]
    return next((module for prefix,module in prefixes if path==prefix or path.startswith(prefix+'/') or (prefix=='/api/enrich' and path=='/api/enrich-draft')),None)


def bot_module(command):
    mapping={'publish':'publishing','mylibrary':'library','reminders':'reminders','voice':'voice','search':'library','s':'library','random':'random','do':'random','yesno':'random','dice':'random','decide':'random','ideas':'random','favorites':'personal','history':'personal','lists':'personal','mylist':'personal','recipes':'recipes','ingredients':'recipes','ask':'ai','photo':'photos','studio_collections':'collections','shopping':'personal','recipe':'recipes','kitchen':'recipes','mealplan':'recipes','substitute':'recipes','recipe_import':'imports','recommend':'library','document_answer':'ai','studio_add':'imports','note':'organizer','task':'organizer','hub':'organizer','find':'organizer','capture':'organizer','choose':'random','remind':'reminders'}
    return 'stickers' if command.startswith('stickers') else 'cleanup' if command in ('clean','cleanup_now','cleanup_manual') else 'documents' if command.startswith('document') and command!='document_answer' else mapping.get(command)


def callback_module(value):
    if value.startswith('catalogpub:'):return 'publishing'
    if value.startswith(('chance:','random:')):return 'random'
    if value.startswith(('fav:','done:','skip:')):return 'personal'
    if value.startswith('ui:'):return 'personal' if value.rsplit(':',1)[-1] in ('fav','done','shop') else 'library'
    if value.startswith('x:'):
        p=value.split(':')
        return {'ai':'ai','quick':'library','shopping':'personal','pantry':'recipes','recipe':'recipes'}.get(p[1]) or ({'recipes':'recipes','kitchen':'recipes','shopping':'personal'}.get(p[2]) if len(p)>2 and p[1]=='menu' else None)
    if value.startswith(('sm:','st:','stk:','stickers:')):return 'stickers'
    if value.startswith(('rc2','recipe:','kitchen:')):return 'recipes'
    if value.startswith('docs:'):return 'documents'
    if value.startswith(('cleanup:','cleanup_')):return 'cleanup'
    if value.startswith('voice:'):return 'voice'
    if value.startswith('image:'):return 'photos'
    if value.startswith('rag:'):return 'ai'
    if value.startswith('hub:'):return 'organizer'
    if value.startswith('v1:'):
        action=value.split(':')[1]
        return {'watch':'library','read':'library','places':'library','search':'library','cook':'recipes','mine':'personal','activity':'random','decision':'random','random':'random'}.get(action)
    return None
