"""Control center: honest observed status, bounded explicit probes, no secret diagnostics."""
import asyncio
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import re
import httpx
from azella import modules
from azella_core.catalog_storage import reading


def overview(repo,path):
    from azella.studio.operations import health_report
    report=health_report(repo)
    state={r['key']:r for r in report['state']}
    queue=repo.query('SELECT status,count(*) AS count,min(created_at) AS oldest FROM studio_posts GROUP BY status')
    late=repo.query("SELECT count(*) AS count FROM studio_posts WHERE (status='scheduled' AND scheduled_at<now()-interval '2 minutes') OR (status='sending' AND COALESCE(scheduled_at,created_at)<now()-interval '10 minutes')")[0]['count']
    backup=state.get('backup');now=datetime.now(timezone.utc)
    latest=repo.query('SELECT id,kind,created_at,completed_at,result FROM studio_diagnostics ORDER BY id DESC LIMIT 30')
    for row in latest:
        if row['result'].get('status')=='running' and (now-row['created_at']).total_seconds()>90:row['result']=dict(status='unverified',message='Предыдущая проверка не завершена. Автоматического повторного запроса не было.')
    errors=repo.query("SELECT id,action,created_at FROM studio_audit WHERE action ~ '(error|failed|uncertain)' ORDER BY id DESC LIMIT 20")
    return dict(checked_at=now.isoformat(),module_count=sum(modules.states(path).values()),workers=report['workers'],alerts=report['alerts'],queue=queue,late=int(late),conflicts=int(report['conflicts']),disk_free=report['disk_free'],disk_total=report['disk_total'],backup=dict(status=backup['value'].get('status'),verified=backup['value'].get('verified') is True,created_at=backup['updated_at'],name=backup['value'].get('name')) if backup else None,offsite_verified=False,restore_verified=False,diagnostics=latest,errors=errors,sqlite_connected=Path(path).is_file())


def reserve(repo,actor,kind,key):
    if kind not in ('telegram','gemini','sync','gemini_generate'):raise ValueError('Неизвестная проверка')
    if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,100}',key):raise ValueError('Нужен уникальный ключ проверки')
    with repo.connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(1891700162)')
        user=db.execute('SELECT role FROM studio_users WHERE id=%s AND enabled',(actor,)).fetchone()
        if not user or user['role']!='admin':raise ValueError('Нужны права общего администратора')
        prior=db.execute('SELECT id,result FROM studio_diagnostics WHERE user_id=%s AND request_key=%s',(actor,key)).fetchone()
        if prior:return prior,False
        if db.execute("SELECT 1 FROM studio_diagnostics WHERE user_id=%s AND kind=%s AND created_at>now()-interval '60 seconds'",(actor,kind)).fetchone():raise ValueError('Подожди минуту перед повторной проверкой')
        count=db.execute("SELECT count(*) AS n FROM studio_diagnostics WHERE user_id=%s AND kind=%s AND created_at>=(date_trunc('day',now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')",(actor,kind)).fetchone()['n']
        if count>=(5 if kind=='gemini_generate' else 30):raise ValueError('Достигнут суточный лимит проверок')
        ident=db.execute('INSERT INTO studio_diagnostics(user_id,kind,request_key) VALUES(%s,%s,%s) RETURNING id',(actor,kind,key)).fetchone()['id']
        repo.audit(db,actor,'diagnostic_started',{'id':ident,'kind':kind})
        return {'id':ident},True


def sync_probe(repo,path):
    # No migration, synchronization or side effects on catalog rows.
    repo.query('SELECT 1')
    if not Path(path).is_file():return dict(status='setup',message='Подключи существующую базу Telegram через DATABASE_PATH')
    try:
        with reading(path) as db:
            if db.execute('PRAGMA quick_check').fetchone()[0]!='ok':return dict(status='error',message='Проверка целостности SQLite не пройдена')
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='items'").fetchone():return dict(status='setup',message='В SQLite нет каталога items')
            count=db.execute('SELECT count(*) FROM items').fetchone()[0]
    except Exception:return dict(status='error',message='Не удалось прочитать SQLite. Проверь путь и права процесса.')
    heartbeat=repo.query("SELECT updated_at,value FROM studio_operational_state WHERE key='worker_sync'")
    age=(datetime.now(timezone.utc)-heartbeat[0]['updated_at']).total_seconds() if heartbeat else None
    conflicts=repo.query('SELECT count(*) AS count FROM studio_sync_conflicts')[0]['count']
    status='blocked' if not modules.enabled('sync',path) else 'setup' if os.getenv('STUDIO_SYNC_ENABLED','true')!='true' else 'error' if conflicts else 'ok' if age is not None and age<=180 else 'unverified'
    return dict(status=status,message='Проверено чтение обеих баз и свежесть сигнала синхронизации. Каталог не изменялся.',sqlite_items=count,heartbeat_age_seconds=int(age) if age is not None else None,conflicts=int(conflicts))


def _http_error(code):
    return dict(status='error',message={401:'Ключ или токен отклонён. Обнови его на сервере.',403:'Нет доступа. Проверь права и доступность модели.',404:'Модель или ресурс не найден. Проверь настройки.',429:'Лимит провайдера. Подожди и проверь квоты.'}.get(code,'Сервис не подтвердил запрос. Проверь подключение и повтори позже.'),http_status=code)


async def network_probe(kind,client):
    if kind=='telegram':
        token=os.getenv('BOT_TOKEN','')
        if not token or token.startswith('PUT_'):return dict(status='setup',message='На сервере не задан BOT_TOKEN')
        result=await client.get('https://api.telegram.org/bot'+token+'/getMe')
        if result.status_code!=200:return _http_error(result.status_code)
        data=result.json()
        if data.get('ok') is not True or type(data.get('result',{}).get('id')) is not int:return dict(status='error',message='Telegram не подтвердил бота')
        return dict(status='ok',message='Telegram подтвердил токен. Отправка сообщений и права в группе отдельно не проверялись.',username=str(data['result'].get('username',''))[:64])
    key=os.getenv('GEMINI_API_KEY','');model=os.getenv('GEMINI_MODEL','').removeprefix('models/')
    if not key or not re.fullmatch(r'[A-Za-z0-9_.-]{1,120}',model):return dict(status='setup',message='Укажи GEMINI_API_KEY и корректный GEMINI_MODEL на сервере')
    result=await client.get('https://generativelanguage.googleapis.com/v1beta/models/'+model,headers={'x-goog-api-key':key})
    if result.status_code!=200:return _http_error(result.status_code)
    if not isinstance(result.json().get('name'),str):return dict(status='error',message='Модель не подтверждена')
    return dict(status='ok',message='Доступ к модели подтверждён запросом метаданных. Генерация, голосовые и списание за генерацию не проверялись.')


async def execute_probe(repo,path,actor,data,client=None):
    if not isinstance(data,dict):raise ValueError('Нужны параметры проверки')
    kind=data.get('kind');key=data.get('request_key')
    if kind=='gemini_generate' and data.get('consent') is not True:raise ValueError('Подтверди платный пробный запрос')
    row,fresh=await asyncio.to_thread(reserve,repo,actor,kind,key)
    if not fresh:return dict(id=row['id'],**row['result'],replayed=True)
    try:
        if kind=='sync':result=await asyncio.to_thread(sync_probe,repo,path)
        elif kind=='gemini_generate':
            if os.getenv('AI_PROVIDER','').lower()!='gemini' or not Path(path).is_file():result=dict(status='setup',message='Нужны Gemini и существующая SQLite-база с AI-лимитами')
            else:
                from azella.storage import Storage
                from azella.ai_runtime import call_ai
                from azella_core.ai_providers import configured_provider
                from azella_core.personality import Style
                owner=os.getenv('OWNER_ID','')
                if not owner.isascii() or not owner.isdecimal() or int(owner)<=0:raise ValueError('owner_missing')
                store=Storage(path);await store.connect()
                try:
                    _,provider=configured_provider()
                    answer=await call_ai(store,int(owner),'diagnostic:'+str(row['id']),'Ответь одним словом: готово.',provider=provider,style=Style(sarcasm=False,flirt=False))
                finally:await store.close()
                result=dict(status='ok' if not answer.blocked else 'blocked',message='Пробный ответ получен; использованы общие AI-квоты владельца и бюджет.' if not answer.blocked else 'AI-запрос заблокирован. Проверь модуль, разрешения, бюджет, цены и лимиты.')
        elif client is not None:result=await network_probe(kind,client)
        else:
            async with httpx.AsyncClient(timeout=8,trust_env=False,follow_redirects=False) as local:result=await network_probe(kind,local)
    except asyncio.CancelledError:raise
    except Exception:result=dict(status='error',message='Проверка не завершена. Проверь настройки, доступ к сервису и повтори позже.')
    with repo.connection() as db:
        db.execute('UPDATE studio_diagnostics SET result=%s::jsonb,completed_at=now() WHERE id=%s',(json.dumps(result,ensure_ascii=False),row['id']))
        repo.audit(db,actor,'diagnostic_finished',{'id':row['id'],'kind':kind,'status':result['status']})
    return dict(id=row['id'],**result)


def matches(repo,ident,actor):
    from azella.studio.duplicates import candidates
    item=repo.item(int(ident))
    if not item:raise ValueError('Карточка не найдена')
    rows=repo.query('SELECT id,kind,title,attributes,description,revision FROM studio_items WHERE kind=%s AND NOT archived',(item['kind'],))
    reasons={'same_title_year':'Совпадают название и год. Это подсказка для проверки, а не основание удалять запись.','same_title_author':'Совпадают название и автор. Проверь издание, перевод и том.','title_variant_same_author':'Совпадает автор, а одно название расширяет другое. Это могут быть разные тома или издания.'}
    found=[]
    for hit in candidates(item,rows):
        other=next(r for r in rows if r['id']==hit['id']);first,second=sorted([item,other],key=lambda r:r['id'])
        reviewed=repo.query("SELECT decision FROM studio_duplicate_decisions WHERE user_id=%s AND first_id=%s AND second_id=%s AND first_revision=%s AND second_revision=%s",(actor,first['id'],second['id'],first['revision'],second['revision']))
        found.append(dict(hit,explanation=reasons[hit['reason']],revision=other['revision'],attributes=other['attributes'],reviewed=bool(reviewed)))
    return dict(item=item,candidates=found)


def keep_both(repo,actor,data):
    first,second=sorted([int(data['first']),int(data['second'])])
    if first==second:raise ValueError('Нужны две разные карточки')
    versions={int(data['first']):data['first_revision'],int(data['second']):data['second_revision']}
    with repo.connection() as db:
        rows=db.execute('SELECT id,revision FROM studio_items WHERE id IN (%s,%s) ORDER BY id FOR UPDATE',(first,second)).fetchall()
        if len(rows)!=2 or any(r['revision']!=versions[r['id']] for r in rows):raise ValueError('Карточки изменились. Сравни их заново.')
        db.execute("INSERT INTO studio_duplicate_decisions(user_id,first_id,second_id,first_revision,second_revision,decision) VALUES(%s,%s,%s,%s,%s,'keep_both') ON CONFLICT(user_id,first_id,second_id) DO UPDATE SET first_revision=excluded.first_revision,second_revision=excluded.second_revision,created_at=now()",(actor,first,second,versions[first],versions[second]))
        repo.audit(db,actor,'duplicates_kept',{'first':first,'second':second})
    return dict(ok=True)
