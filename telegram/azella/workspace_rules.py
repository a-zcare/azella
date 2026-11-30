"""Rules create reviewable drafts; uncertain external sends are never replayed."""
import asyncio
from datetime import datetime,timezone,timedelta
import json
import os
import time
from pathlib import Path
from zoneinfo import ZoneInfo
from azella import workspace_config as config,modules
from azella_core.catalog_storage import reading,transaction


def slot(document,now):
    """At most one occurrence per local calendar slot, including the DST fold.

    Startup does not replay old days. A same-day scheduled draft may catch up.
    Nonexistent local times are skipped rather than shifted silently.
    """
    local=now.astimezone(ZoneInfo(document['timezone']))
    if local.weekday() not in document['weekdays']:return None
    hour,minute=map(int,document['at'].split(':'))
    candidate=local.replace(hour=hour,minute=minute,second=0,microsecond=0,fold=0)
    if candidate.astimezone(timezone.utc).astimezone(local.tzinfo).replace(fold=0)!=candidate:return None
    return candidate.strftime('%Y-%m-%dT%H:%M') if now>=candidate.astimezone(timezone.utc) else None


def build_drafts(root,primary=0,now=None):
    from azella.group_workspaces import database,allowed
    from azella_core.core import card
    now=now or datetime.now(timezone.utc);created=[]
    for rule in config.records(root,'rule'):
        document=rule['document'];scope=rule['scope']
        if not document['enabled'] or scope and not allowed(root,scope,primary) or not modules.enabled('publishing',root,scope):continue
        source=database(root,scope,primary)
        if not Path(source).is_file():continue
        occurrence=slot(document,now) if document['trigger']=='schedule' else None
        if document['trigger']=='schedule' and occurrence is None:continue
        cursor=document['after_id']
        if document['trigger']=='new_item':
            with transaction(root) as control:
                config.initialize(control)
                progress=control.execute('SELECT last_item FROM workspace_rule_cursors WHERE scope=? AND rule=? AND revision=?',(scope,rule['ident'],rule['revision'])).fetchone()
                previous=control.execute("SELECT slot FROM workspace_jobs WHERE scope=? AND rule=? AND rule_revision=? AND slot LIKE 'item:%' ORDER BY id DESC LIMIT 1",(scope,rule['ident'],rule['revision'])).fetchone()
                if progress:cursor=max(cursor,progress['last_item'])
                elif previous:cursor=max(cursor,int(previous['slot'].split(':')[1]))
        with reading(source) as db:
            # A deterministic choice makes repeated scheduler processes agree.
            if document['trigger']=='new_item':rows=db.execute("SELECT * FROM items WHERE category=? AND id>? AND CASE WHEN json_valid(payload) THEN COALESCE(json_extract(payload,'$._studio_archived'),0)=0 ELSE 1 END ORDER BY id LIMIT 20",(document['category'],cursor)).fetchall()
            else:rows=db.execute("SELECT * FROM items WHERE category=? AND CASE WHEN json_valid(payload) THEN COALESCE(json_extract(payload,'$._studio_archived'),0)=0 ELSE 1 END ORDER BY id DESC LIMIT 1",(document['category'],)).fetchall()
        with transaction(root) as db:
            config.initialize(db)
            fresh=db.execute("SELECT revision,document FROM workspace_config WHERE kind='rule' AND scope=? AND ident=?",(scope,rule['ident'])).fetchone()
            if not fresh or fresh['revision']!=rule['revision'] or not json.loads(fresh['document'])['enabled']:continue
            waiting=db.execute("SELECT count(*) FROM workspace_jobs WHERE scope=? AND status IN ('draft','approved','attempted','uncertain')",(scope,)).fetchone()[0]
            for row in rows:
                if waiting>=200:break
                key=occurrence or 'item:'+str(row['id'])
                if document['trigger']=='new_item':db.execute('INSERT INTO workspace_rule_cursors VALUES(?,?,?,?) ON CONFLICT(scope,rule,revision) DO UPDATE SET last_item=max(last_item,excluded.last_item)',(scope,rule['ident'],rule['revision'],row['id']))
                try:body=card(row['category'],json.loads(row['payload']))
                except (ValueError,KeyError,TypeError):
                    db.execute("INSERT OR IGNORE INTO workspace_jobs(scope,rule,rule_revision,slot,body,topic,status,created) VALUES(?,?,?,?,?,?,'failed',?)",(scope,rule['ident'],rule['revision'],key,'Не удалось отобразить карточку #'+str(row['id']),document['topic'],now.timestamp()))
                    continue
                # Rendering is plain text here. Telegram parse_mode remains disabled.
                import re,html
                body=html.unescape(re.sub(r'<[^>]*>','',body))
                cursor=db.execute("INSERT OR IGNORE INTO workspace_jobs(scope,rule,rule_revision,slot,body,topic,status,created,item_id) VALUES(?,?,?,?,?,?,'draft',?,?)",(scope,rule['ident'],rule['revision'],key,body[:4000],document['topic'],now.timestamp(),row['id']))
                if cursor.rowcount:created.append(cursor.lastrowid);waiting+=1
    return created


def jobs(root,user):
    with transaction(root) as db:
        config.initialize(db)
        rows=[dict(r) for r in db.execute('SELECT * FROM workspace_jobs ORDER BY id DESC LIMIT 500')]
    return [r for r in rows if config.permitted(user,'rule',r['scope'])][:100]


def transition(root,user,ident,action):
    if action not in ('approve','cancel','mark_sent','mark_failed'):raise ValueError('Неизвестное действие')
    with transaction(root) as db:
        config.initialize(db);row=db.execute('SELECT * FROM workspace_jobs WHERE id=?',(ident,)).fetchone()
        if not row or not config.permitted(user,'rule',row['scope']):raise PermissionError('Нет доступа к заданию')
        rule=db.execute("SELECT revision,document FROM workspace_config WHERE kind='rule' AND scope=? AND ident=?",(row['scope'],row['rule'])).fetchone()
        if action=='approve':
            if row['status'] not in ('draft','expired') or not row['scope'] or not rule or rule['revision']!=row['rule_revision'] or not json.loads(rule['document'])['enabled']:raise ValueError('Правило изменено, выключено или не выбрана группа')
            if not row['item_id']:raise ValueError('Старое задание не содержит идентификатор карточки. Создай новый черновик.')
            from azella.platform_access import enabled
            if enabled() and not user.get('telegram_id'):raise PermissionError('Привяжи Telegram перед одобрением публикации')
            status='approved'
        elif action=='cancel':
            if row['status'] not in ('draft','approved','expired'):raise ValueError('Отправка уже началась. Проверь результат вручную.')
            status='cancelled'
        else:
            if row['status'] not in ('attempted','uncertain'):raise ValueError('Ручная сверка нужна только для начатой отправки')
            status='sent' if action=='mark_sent' else 'failed'
        db.execute('UPDATE workspace_jobs SET status=?,approved_at=?,approved_by_telegram=? WHERE id=?',(status,time.time() if action=='approve' else row['approved_at'],user.get('telegram_id') if action=='approve' else row['approved_by_telegram'],ident))
        config.version(db,'job',row['scope'],str(ident),0,dict(action=action,status=status),user['id'])
    return dict(ok=True)


async def deliver(root,bot,primary=0):
    from azella.group_workspaces import allowed
    # Environment is a deployment-level safeguard; UI approval is still required.
    if os.getenv('WORKSPACE_RULES_SEND_ENABLED','false').lower()!='true':return
    with transaction(root) as db:
        config.initialize(db)
        db.execute("UPDATE workspace_jobs SET status='expired' WHERE status='approved' AND COALESCE(approved_at,0)<?",(time.time()-86400,))
        pending=[dict(r) for r in db.execute("SELECT * FROM workspace_jobs WHERE status='approved' ORDER BY id LIMIT 10")]
    for job in pending:
        scope=job['scope']
        if not allowed(root,scope,primary) or not modules.enabled('publishing',root,scope):continue
        from azella.platform_access import background_allowed
        if not background_allowed(root,'publishing',job.get('approved_by_telegram'),scope):continue
        with transaction(root) as db:
            row=db.execute("SELECT revision,document FROM workspace_config WHERE kind='rule' AND scope=? AND ident=?",(scope,job['rule'])).fetchone()
            if not row or row['revision']!=job['rule_revision'] or not json.loads(row['document'])['enabled']:continue
            from azella.group_workspaces import database
            source=database(root,scope,primary)
            if job.get('item_id'):
                with reading(source) as catalog:
                    item=catalog.execute('SELECT payload FROM items WHERE id=?',(job['item_id'],)).fetchone()
                if not item or json.loads(item['payload']).get('_studio_archived') or json.loads(item['payload']).get('_studio_group_trashed_at'):
                    db.execute("UPDATE workspace_jobs SET status='cancelled' WHERE id=? AND status='approved'",(job['id'],));continue
            if not background_allowed(root,'publishing',job.get('approved_by_telegram'),scope):continue
            if not db.execute("UPDATE workspace_jobs SET status='attempted' WHERE id=? AND status='approved'",(job['id'],)).rowcount:continue
        status='uncertain';remote=None
        try:
            result=await bot.send_message(scope,job['body'],message_thread_id=job['topic'],parse_mode=None)
            remote=result.message_id;status='sent'
        except asyncio.CancelledError:raise
        except Exception:pass
        finally:
            with transaction(root) as db:db.execute('UPDATE workspace_jobs SET status=?,remote_id=?,error=? WHERE id=?',(status,remote,'Проверь историю Telegram перед любыми дальнейшими действиями' if status=='uncertain' else None,job['id']))


async def tick(root,bot,primary=0):
    with transaction(root) as db:
        config.initialize(db)
        db.execute("UPDATE workspace_jobs SET status='expired' WHERE status='draft' AND created<?",(time.time()-30*86400,))
        db.execute("DELETE FROM workspace_jobs WHERE status IN ('sent','failed','cancelled','expired') AND created<?",(time.time()-90*86400,))
    await asyncio.to_thread(build_drafts,root,primary)
    await deliver(root,bot,primary)
