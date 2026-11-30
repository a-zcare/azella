"""Workspace setup, explicit metadata probes, configuration and local operations."""
import asyncio
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import re
import time
import httpx
from aiohttp import web
from azella import workspace_config as config,modules,workspace_rules as rules
from azella.group_workspaces import groups,database
from azella_core.catalog_storage import reading,transaction


def primary():return int(os.getenv('TARGET_CHAT_ID','0') or 0)


def check(user,scope=0,kind='group'):
    if not config.permitted(user,kind,config.scope_id(scope)):raise web.HTTPForbidden()


def group_database(root,scope):
    if scope and not any(r['scope']==scope for r in groups(root,primary())):raise ValueError('Сначала зарегистрируй группу в мастере')
    return database(root,scope,primary())


def state(root,user,scope):
    check(user,scope)
    allowed=None if user['role']=='admin' else set(user.get('group_scopes',[]))
    registrations=[r for r in groups(root,primary()) if allowed is None or r['scope'] in allowed]
    last_id=0;source=database(root,scope,primary())
    if Path(source).is_file():
        with reading(source) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='items'").fetchone():last_id=db.execute('SELECT COALESCE(max(id),0) FROM items').fetchone()[0]
    return dict(catalog_last_id=last_id,scope=scope,groups=registrations,records=[r for r in config.records(root,scopes={scope})],
                presets=config.PRESETS,actions={key:row[0] for key,row in config.ACTIONS.items()},
                setup=dict(database=Path(root).is_file(),bot_token=bool(os.getenv('BOT_TOKEN')),owner=bool(os.getenv('OWNER_ID','').isdigit() and int(os.getenv('OWNER_ID','0'))>0),telegram_linked=bool(user.get('telegram_id')),group_selected=bool(scope),
                           group_database=Path(database(root,scope,primary())).is_file() if scope else True,topic_verification='ID тем задаются вручную; проверка Telegram не подтверждает их правильность'),
                sending_enabled=os.getenv('WORKSPACE_RULES_SEND_ENABLED','false').lower()=='true')


def issues(root,scope,repo=None):
    problems=[]
    if not Path(root).is_file():return [dict(code='database',severity='error',title='Не подключена база Telegram',next='Проверь DATABASE_PATH на сервере',page='admin')]
    if scope:
        registration=next((g for g in groups(root,primary()) if g['scope']==scope),None)
        if not registration:problems.append(dict(code='registration',severity='error',title='Группа ещё не подключена',next='Зарегистрируй группу в мастере настройки',page='setup'))
        elif not registration['document']['active']:problems.append(dict(code='paused',severity='info',title='Группа приостановлена',next='Включи группу в мастере, когда она будет готова',page='setup'))
        elif not Path(database(root,scope,primary())).is_file():problems.append(dict(code='group_start',severity='warning',title='Обработчик ещё не создал базу группы',next='Запусти новую версию бота и дождись прохода планировщика',page='setup'))
    if repo is not None and not scope:
        from azella.studio.control import overview
        report=overview(repo,root)
        for worker in report['workers']:
            if worker.get('stale') and worker.get('enabled'):problems.append(dict(code='worker_'+worker['name'],severity='error',title='Нет свежего сигнала: '+worker['name'],next='Проверь процесс и журнал сервера; затем обнови состояние',page='operations'))
        if report['late']:problems.append(dict(code='late',severity='warning',title='Есть просроченные публикации',next='Открой очередь и проверь состояние каждой отправки',page='planner'))
        if report['conflicts']:problems.append(dict(code='conflicts',severity='warning',title='Конфликты синхронизации',next='Сравни версии перед выбором изменений',page='operations'))
        if not report['backup'] or not report['backup']['verified']:problems.append(dict(code='backup',severity='error',title='Нет подтверждённой резервной копии',next='Создай копию и выполни пробное восстановление в новые пути',page='operations'))
        if report['disk_free']<1024**3:problems.append(dict(code='disk',severity='warning',title='Меньше 1 ГБ свободного места',next='Проверь размер медиа, журналов и старых копий',page='operations'))
    with transaction(root) as db:
        config.initialize(db)
        counts=dict(db.execute("SELECT status,count(*) FROM workspace_jobs WHERE scope=? GROUP BY status",(scope,)))
        if sum(counts.get(s,0) for s in ('draft','approved','attempted','uncertain'))>=200:problems.append(dict(code='queue_limit',severity='warning',title='Достигнут лимит 200 активных заданий',next='Разбери черновики и неподтверждённые отправки. Новые задания пока не готовятся.',page='rules'))
        if counts.get('attempted',0)+counts.get('uncertain',0):problems.append(dict(code='uncertain',severity='error',title='Есть отправки без подтверждения',next='Сверь историю Telegram и отметь результат вручную. Автоматического повтора нет.',page='rules'))
        if counts.get('approved',0) and os.getenv('WORKSPACE_RULES_SEND_ENABLED','false')!='true':problems.append(dict(code='send_gate',severity='warning',title='Отправка автоматизаций выключена на сервере',next='После проверки установки задай WORKSPACE_RULES_SEND_ENABLED=true и перезапусти бота',page='rules'))
        snoozed=dict(db.execute('SELECT code,until FROM workspace_issue_state WHERE scope=?',(scope,)))
        now=time.time();latest=db.execute('SELECT created FROM workspace_health WHERE scope=? ORDER BY id DESC LIMIT 1',(scope,)).fetchone()
        if not latest or latest['created']<now-60:
            db.execute('INSERT INTO workspace_health(scope,created,document) VALUES(?,?,?)',(scope,now,config.encode(problems)))
            db.execute('DELETE FROM workspace_health WHERE created<?',(now-7*86400,))
        history=[dict(r,document=json.loads(r['document'])) for r in db.execute('SELECT created,document FROM workspace_health WHERE scope=? ORDER BY id DESC LIMIT 100',(scope,))]
    return dict(problems=[dict(p,muted_until=snoozed.get(p['code'],0)) for p in problems],history=history)


async def probe(root,scope,client=None):
    token=os.getenv('BOT_TOKEN','')
    if not token:return dict(status='setup',message='На сервере не задан токен бота')
    with transaction(root) as db:
        config.initialize(db)
        db.execute('CREATE TABLE IF NOT EXISTS workspace_probes(scope INTEGER PRIMARY KEY,created REAL NOT NULL,result TEXT NOT NULL)')
        row=db.execute('SELECT * FROM workspace_probes WHERE scope=?',(scope,)).fetchone()
        if row and row['created']>time.time()-60:return dict(json.loads(row['result']),cached=True)
        db.execute("INSERT INTO workspace_probes VALUES(?,?,?) ON CONFLICT(scope) DO UPDATE SET created=excluded.created,result=excluded.result",(scope,time.time(),config.encode(dict(status='running',message='Проверка уже запрошена'))))
    async def perform(http):
        me=await http.get('https://api.telegram.org/bot'+token+'/getMe')
        if me.status_code!=200 or not me.json().get('ok'):return dict(status='error',message='Telegram не подтвердил токен. Проверь настройки сервера.')
        if not scope:return dict(status='ok',message='Токен подтверждён. Для проверки группы выбери её ID.')
        member=await http.get('https://api.telegram.org/bot'+token+'/getChatMember',params={'chat_id':scope,'user_id':me.json()['result']['id']})
        if member.status_code!=200 or not member.json().get('ok'):return dict(status='error',message='Бот не получил сведения о группе. Добавь его и проверь права.')
        details=member.json()['result'];status=details.get('status')
        return dict(status='ok' if status in ('administrator','creator') else 'setup',message='Проверены членство и заявленные права бота. Сообщения не отправлялись; ID тем не проверялись.',member_status=status,can_delete=bool(details.get('can_delete_messages') or status=='creator'),can_manage_topics=bool(details.get('can_manage_topics') or status=='creator'))
    try:
        if client is not None:result=await perform(client)
        else:
            async with httpx.AsyncClient(timeout=8,trust_env=False,follow_redirects=False) as http:result=await perform(http)
    except asyncio.CancelledError:raise
    except Exception:result=dict(status='error',message='Проверка не завершена. Проверь сеть и настройки сервера.')
    with transaction(root) as db:db.execute('UPDATE workspace_probes SET result=? WHERE scope=?',(config.encode(result),scope))
    return result


def catalog_change(path,user,scope,data):
    import hashlib
    from azella_core.catalog import normalize,encoded
    from azella_core.core import CARD_SCHEMAS
    if not isinstance(data,dict) or len(config.encode(data))>32000:raise ValueError('Карточка до 32000 символов')
    operation=data.get('operation','create')
    if operation not in ('create','edit','archive','restore'):raise ValueError('Неизвестное действие карточки')
    raw=data.get('payload',{})
    if not isinstance(raw,dict):raise ValueError('Нужны поля карточки')
    public={key for fields in CARD_SCHEMAS.values() for key,_ in fields}|{'title','ingredients','servings','preparation_minutes','tags','map_url','tips'}
    if set(raw)-public:raise ValueError('Неизвестные или служебные поля карточки')
    with transaction(path) as db:
        before=None
        if operation!='create':
            before=db.execute('SELECT * FROM items WHERE id=?',(int(data['id']),)).fetchone()
            if not before or hashlib.sha256(before['payload'].encode()).hexdigest()!=data.get('fingerprint'):raise ValueError('Карточка изменилась. Открой её заново.')
            category=before['category'];base=json.loads(before['payload'])
            if base.get('_studio_group_trashed_at'):raise ValueError('Восстанови карточку из корзины перед редактированием')
            db.execute('INSERT INTO catalog_versions(item_id,category,title,payload,reason,actor_id) VALUES(?,?,?,?,?,?)',(before['id'],category,before['title'],before['payload'],'studio_group_'+operation,user['id']))
        else:category=data.get('category');base={}
        if operation in ('archive','restore'):payload=dict(base,_studio_archived=operation=='archive')
        else:
            payload=normalize(category,dict(base,**raw))
            if len(payload['title'])>300:raise ValueError('Название до 300 символов')
            if category in ('movie','series') and not(re.fullmatch(r'\d{4}',str(payload.get('year',''))) and 1800<=int(payload['year'])<=2200):raise ValueError('Укажи год: 1800–2200')
            if category=='book' and not payload.get('author'):raise ValueError('Укажи автора')
        if before:
            ident=before['id'];db.execute('UPDATE items SET title=?,payload=? WHERE id=?',(payload['title'],encoded(payload),ident))
        else:ident=db.execute('INSERT INTO items(category,title,payload) VALUES(?,?,?)',(category,payload['title'],encoded(payload))).lastrowid
        db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)',('studio_group_'+operation,user['id'],config.encode(dict(item_id=ident,scope=scope))))
    return dict(id=ident)


def install(app,repo,response):
    async def call(fn,*args):return await asyncio.to_thread(fn,*args)
    def context(request):
        user=request['user'];scope=config.scope_id(int(request.query.get('scope','0')));check(user,scope)
        root=modules.database()
        if not Path(root).is_file():raise ValueError('Подключи существующую базу через DATABASE_PATH')
        return root,user,scope

    async def get_state(request):return response(await call(state,*context(request)))
    async def preview(request):
        root,user,scope=context(request);data=await request.json()
        if 'preset' in data:operations=config.preset(root,data['preset'],scope)
        elif 'import' in data:operations=config.import_operations(root,data['import'])
        elif 'restore_version' in data:
            versions=config.history(root,user);version=next((r for r in versions if r['id']==data['restore_version']),None)
            if not version or version['kind'] not in ('group','menu','rule','modules','commands') or not version['document']:raise ValueError('Нет восстанавливаемой версии')
            document=version['document']
            if version['kind']=='modules':document=dict(document,enabled={k:document.get('enabled',{}).get(k,None if version['scope'] else v[2]) for k,v in modules.MODULES.items() if not version['scope'] or k in modules.GROUP_MODULES})
            operations=[dict(kind=version['kind'],scope=version['scope'],ident=version['ident'],revision=config.current(root,version['kind'],version['scope'],version['ident'])['revision'],document=document)]
        else:operations=data.get('operations')
        if scope<0 and (not isinstance(operations,list) or any(op.get('scope')!=scope for op in operations if isinstance(op,dict))):raise web.HTTPForbidden()
        try:return response(await call(config.preview,root,user,operations))
        except PermissionError:raise web.HTTPForbidden() from None
    async def apply(request):
        root,user,scope=context(request)
        token=(await request.json()).get('token')
        if scope<0:
            import hashlib
            if not isinstance(token,str):raise ValueError('Нужен предпросмотр')
            with transaction(root) as db:
                config.initialize(db)
                saved=db.execute('SELECT operations FROM workspace_previews WHERE token=? AND actor=? AND used=0 AND expires>?',(hashlib.sha256(token.encode()).hexdigest(),str(user['id']),time.time())).fetchone()
                if not saved:raise ValueError('Предпросмотр недоступен')
                if any(op.get('scope')!=scope for op in json.loads(saved['operations'])):raise web.HTTPForbidden()
        try:return response(await call(config.apply,root,user,token))
        except PermissionError:raise web.HTTPForbidden() from None
    async def versions(request):
        root,user,scope=context(request);return response(await call(config.history,root,user))
    async def export(request):
        root,user,scope=context(request);return response(await call(config.export,root,user))
    async def health(request):
        root,user,scope=context(request);return response(await call(issues,root,scope,repo if user['role']=='admin' and not scope else None))
    async def mute(request):
        root,user,scope=context(request);data=await request.json();code=data.get('code');minutes=data.get('minutes',60)
        if not isinstance(code,str) or not re.fullmatch(r'[a-z0-9_:-]{1,60}',code) or type(minutes) is not int or not 0<=minutes<=10080:raise ValueError('Некорректный срок уведомления')
        with transaction(root) as db:
            config.initialize(db);db.execute('INSERT INTO workspace_issue_state VALUES(?,?,?,?) ON CONFLICT(scope,code) DO UPDATE SET until=excluded.until,actor=excluded.actor',(scope,code,time.time()+minutes*60,str(user['id'])))
        return response(dict(ok=True))
    async def telegram_probe(request):
        root,user,scope=context(request)
        if scope:group_database(root,scope)
        return response(await probe(root,scope))
    async def jobs(request):
        root,user,scope=context(request);return response([r for r in await call(rules.jobs,root,user) if r['scope']==scope])
    async def job(request):
        root,user,scope=context(request);data=await request.json()
        try:return response(await call(rules.transition,root,user,int(request.match_info['id']),data.get('action')))
        except PermissionError:raise web.HTTPForbidden() from None
    async def catalog(request):
        root,user,scope=context(request)
        if not await call(modules.enabled,'library',root,scope):raise web.HTTPForbidden()
        path=group_database(root,scope)
        if not scope:raise ValueError('Выбери группу для отдельного каталога')
        if not Path(path).is_file():raise ValueError('База группы появится после запуска новой версии бота')
        if request.method=='POST':
            data=await request.json()
            if data.get('category')=='recipe' and not modules.enabled('recipes',root,scope):raise web.HTTPForbidden()
            return response(await call(catalog_change,path,user,scope,data))
        from azella_core.search import SearchIndex
        import hashlib
        with reading(path) as db:rows=[dict(r,fingerprint=hashlib.sha256(r['payload'].encode()).hexdigest()) for r in db.execute('SELECT id,category,title,payload,created_at FROM items')]
        rows=[r for r in rows if not json.loads(r['payload']).get('_studio_group_trashed_at')]
        indexed=rows
        if request.query.get('include_archived')=='true':indexed=[dict(r,payload=json.dumps(dict(json.loads(r['payload']),_studio_archived=False))) for r in rows]
        found=await call(SearchIndex(indexed).find,request.query.get('q','')[:256])
        originals={r['id']:r for r in rows}
        return response([originals[r['id']] for r in found])
    for route,fn in [('state',get_state),('versions',versions),('export',export),('health',health),('jobs',jobs)]:app.router.add_get('/api/universal/'+route,fn)
    for route,fn in [('preview',preview),('apply',apply),('mute',mute),('probe',telegram_probe)]:app.router.add_post('/api/universal/'+route,fn)
    app.router.add_post(r'/api/universal/jobs/{id:\d+}',job)
    app.router.add_get('/api/universal/catalog',catalog);app.router.add_post('/api/universal/catalog',catalog)
