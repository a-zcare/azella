"""Personal organizer shared by Telegram and Studio. Explicit saves, scoped ACL, no scraping."""
import json
import secrets
import time
from datetime import datetime,timezone,timedelta
from zoneinfo import ZoneInfo
from azella_core.catalog_storage import reading,transaction
from azella import modules

SCHEMA='''CREATE TABLE IF NOT EXISTS hub_profiles(user_id INTEGER PRIMARY KEY,timezone TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hub_lists(id INTEGER PRIMARY KEY,owner INTEGER NOT NULL,name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hub_members(list_id INTEGER REFERENCES hub_lists(id) ON DELETE CASCADE,user_id INTEGER NOT NULL,PRIMARY KEY(list_id,user_id));
CREATE TABLE IF NOT EXISTS hub_entries(id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL,list_id INTEGER REFERENCES hub_lists(id),kind TEXT NOT NULL,title TEXT NOT NULL,body TEXT NOT NULL DEFAULT '',photo TEXT,tags TEXT NOT NULL DEFAULT '',done INTEGER NOT NULL DEFAULT 0,deleted INTEGER NOT NULL DEFAULT 0,revision INTEGER NOT NULL DEFAULT 1,due REAL,duration INTEGER NOT NULL DEFAULT 30,repeat_days INTEGER NOT NULL DEFAULT 0,delivery TEXT NOT NULL DEFAULT 'pending',created REAL NOT NULL,source_key TEXT,UNIQUE(user_id,source_key));
CREATE INDEX IF NOT EXISTS hub_due ON hub_entries(delivery,due);
CREATE INDEX IF NOT EXISTS hub_owner ON hub_entries(user_id,id DESC);
CREATE INDEX IF NOT EXISTS hub_list ON hub_entries(list_id,id DESC);
CREATE INDEX IF NOT EXISTS hub_member_user ON hub_members(user_id,list_id);
CREATE INDEX IF NOT EXISTS hub_list_owner ON hub_lists(owner,id DESC);
CREATE TABLE IF NOT EXISTS hub_votes(entry_id INTEGER REFERENCES hub_entries(id) ON DELETE CASCADE,user_id INTEGER NOT NULL,value INTEGER NOT NULL,PRIMARY KEY(entry_id,user_id));
CREATE TABLE IF NOT EXISTS hub_history(id INTEGER PRIMARY KEY,entry_id INTEGER NOT NULL,user_id INTEGER NOT NULL,created REAL NOT NULL,operation TEXT NOT NULL,snapshot TEXT NOT NULL);
'''


def initialize(path):
    with transaction(path) as db:
        for statement in SCHEMA.split(';'):
            if statement.strip():db.execute(statement)
        columns={r['name'] for r in db.execute('PRAGMA table_info(hub_entries)')}
        if 'reviewed' not in columns:
            db.execute('ALTER TABLE hub_entries ADD COLUMN reviewed INTEGER NOT NULL DEFAULT 1')
            db.execute("UPDATE hub_entries SET reviewed=0 WHERE kind='capture' AND deleted=0 AND done=0")
        if 'position' not in columns:db.execute('ALTER TABLE hub_entries ADD COLUMN position INTEGER NOT NULL DEFAULT 0')
        if 'revision' not in {r['name'] for r in db.execute('PRAGMA table_info(hub_lists)')}:db.execute('ALTER TABLE hub_lists ADD COLUMN revision INTEGER NOT NULL DEFAULT 1')


def clean(value,limit):
    if not isinstance(value,str) or not value.strip() or len(value)>limit or '\x00' in value:raise ValueError('Проверь текст и длину поля')
    return value.strip()


def positive(value):
    if type(value) is not int or value<=0 or value>2**63-1:raise ValueError('Нужен положительный Telegram ID')
    return value


def due_time(value,zone,now=None):
    if not value:return None
    now=now or datetime.now(timezone.utc)
    try:
        parsed=datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            z=ZoneInfo(zone);a=parsed.replace(tzinfo=z,fold=0);b=parsed.replace(tzinfo=z,fold=1)
            if a.astimezone(timezone.utc).astimezone(z).replace(tzinfo=None)!=parsed or a.utcoffset()!=b.utcoffset():raise ValueError('Неоднозначное или отсутствующее время. Укажи UTC-смещение.')
            parsed=a
        result=parsed.astimezone(timezone.utc)
    except (TypeError,ValueError):raise ValueError('Дата: ГГГГ-ММ-ДД ЧЧ:ММ; при переводе часов укажи UTC-смещение') from None
    if not now<result<=now+timedelta(days=366):raise ValueError('Выбери будущее время в пределах года')
    return result.timestamp()


def _access(db,user,row,owner=False):
    return row and (row['user_id']==user or (not owner and row['list_id'] and db.execute('SELECT 1 FROM hub_lists l WHERE l.id=? AND (l.owner=? OR EXISTS(SELECT 1 FROM hub_members m WHERE m.list_id=l.id AND m.user_id=?))',(row['list_id'],user,user)).fetchone()))


def _list(db,user,ident,owner=False):
    row=db.execute('SELECT * FROM hub_lists WHERE id=?',(int(ident),)).fetchone()
    if not row or (row['owner']!=user and (owner or not db.execute('SELECT 1 FROM hub_members WHERE list_id=? AND user_id=?',(row['id'],user)).fetchone())):raise ValueError('Список недоступен')
    return row


def view(path,user,q='',offset=0,state='all',list_id=None,member=None):
    positive(user);initialize(path);offset=max(0,int(offset));q=q.strip().casefold()[:200]
    if state not in ('all','active','done','trash','inbox','upcoming'):raise ValueError('Неизвестный фильтр')
    with reading(path) as db:
        p=db.execute('SELECT timezone FROM hub_profiles WHERE user_id=?',(user,)).fetchone()
        lists=[dict(r) for r in db.execute('SELECT l.* FROM hub_lists l WHERE owner=? OR EXISTS(SELECT 1 FROM hub_members m WHERE m.list_id=l.id AND m.user_id=?) ORDER BY id DESC',(user,user))]
        # Search is restricted by SQL before any text filtering; private content never leaks.
        db.create_function('fold',1,lambda value:str(value or '').casefold())
        condition={'all':'1','active':'e.deleted=0 AND e.done=0','done':'e.deleted=0 AND e.done=1','trash':'e.deleted=1','inbox':'e.deleted=0 AND e.reviewed=0 AND e.user_id='+str(user),'upcoming':"e.deleted=0 AND e.done=0 AND e.due IS NOT NULL AND e.delivery IN ('pending','attempted') AND e.user_id="+str(user)}[state]
        extra=[];params=[user,user,user,q]
        if list_id is not None:
            _list(db,user,list_id);extra.append('e.list_id=?');params.append(int(list_id))
        if member is not None:extra.append('e.user_id=?');params.append(positive(member))
        if extra:condition+=' AND '+' AND '.join(extra)
        ordering='e.due ASC,e.id' if state=='upcoming' else 'e.position ASC,e.id DESC'
        counts={r['state']:r['n'] for r in db.execute("SELECT 'inbox' AS state,count(*) AS n FROM hub_entries WHERE user_id=? AND deleted=0 AND reviewed=0 UNION ALL SELECT 'upcoming',count(*) FROM hub_entries WHERE user_id=? AND deleted=0 AND done=0 AND due IS NOT NULL AND delivery IN ('pending','attempted')",(user,user))}
        rows=[dict(r) for r in db.execute("""SELECT e.*,(SELECT COALESCE(sum(value),0) FROM hub_votes v WHERE v.entry_id=e.id) AS votes FROM hub_entries e WHERE (e.user_id=? OR e.list_id IN(SELECT id FROM hub_lists WHERE owner=? UNION SELECT list_id FROM hub_members WHERE user_id=?)) AND instr(fold(e.title||' '||e.body||' '||e.tags),?)>0 AND """+condition+" ORDER BY "+ordering+" LIMIT 51 OFFSET ?",(*params,offset))]
        members=[dict(r) for r in db.execute('SELECT m.* FROM hub_members m WHERE m.list_id IN(SELECT id FROM hub_lists WHERE owner=? UNION SELECT list_id FROM hub_members WHERE user_id=?)',(user,user))]
    return dict(rows=rows[:50],has_more=len(rows)>50,offset=offset,lists=lists,members=members,counts=counts,timezone=p[0] if p else modules.setting('timezone',path))


def entry(path,user,ident):
    positive(user);initialize(path)
    with reading(path) as db:
        row=db.execute('SELECT * FROM hub_entries WHERE id=?',(int(ident),)).fetchone()
        if not _access(db,user,row):raise ValueError('Запись недоступна')
        return dict(row)


def action(path,user,data):
    positive(user);initialize(path)
    if not isinstance(data,dict):raise ValueError('Нужна операция')
    op=data.get('operation');now=time.time()
    with transaction(path) as db:
        if op=='export':
            return dict(entries=[dict(r) for r in db.execute('SELECT * FROM hub_entries WHERE user_id=?',(user,))],lists=[dict(r) for r in db.execute('SELECT * FROM hub_lists WHERE owner=?',(user,))])
        if op=='erase':
            if data.get('confirm')!='DELETE':raise ValueError('Для удаления введи DELETE')
            db.execute('DELETE FROM hub_votes WHERE user_id=?',(user,))
            db.execute('DELETE FROM hub_history WHERE user_id=? OR entry_id IN(SELECT id FROM hub_entries WHERE user_id=?)',(user,user))
            db.execute('DELETE FROM hub_entries WHERE user_id=?',(user,))
            db.execute('UPDATE hub_entries SET list_id=NULL WHERE list_id IN(SELECT id FROM hub_lists WHERE owner=?)',(user,))
            db.execute('DELETE FROM hub_members WHERE user_id=? OR list_id IN(SELECT id FROM hub_lists WHERE owner=?)',(user,user))
            db.execute('DELETE FROM hub_lists WHERE owner=?',(user,))
            db.execute('DELETE FROM hub_profiles WHERE user_id=?',(user,))
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='hub_previews'").fetchone():db.execute('DELETE FROM hub_previews WHERE user_id=?',(user,))
            return {'ok':True}
        if op=='timezone':
            value=clean(data['timezone'],80);ZoneInfo(value)
            db.execute('INSERT INTO hub_profiles VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET timezone=excluded.timezone',(user,value));return {'ok':True}
        if op=='list':
            if db.execute('SELECT count(*) FROM hub_lists WHERE owner=?',(user,)).fetchone()[0]>=100:raise ValueError('Достигнут лимит списков')
            ident=db.execute('INSERT INTO hub_lists(owner,name) VALUES(?,?)',(user,clean(data['name'],100))).lastrowid
            return {'id':ident}
        if op=='rename_list':
            row=_list(db,user,data['list_id'],True)
            if data.get('revision')!=row['revision']:raise ValueError('Список изменился. Обнови страницу.')
            db.execute('UPDATE hub_lists SET name=?,revision=revision+1 WHERE id=?',(clean(data['name'],100),row['id']));return {'ok':True}
        if op=='order':
            row=_list(db,user,data['list_id'],True)
            if data.get('revision')!=row['revision']:raise ValueError('Список изменился. Обнови страницу.')
            requested=data['ordered_ids']
            if not isinstance(requested,list) or not requested or len(requested)>500 or any(type(v) is not int for v in requested) or len(set(requested))!=len(requested):raise ValueError('Неверный порядок записей')
            ids=[r[0] for r in db.execute('SELECT id FROM hub_entries WHERE list_id=? AND deleted=0 ORDER BY position,id DESC LIMIT 501',(row['id'],))]
            if len(ids)>500:raise ValueError('Для ручной сортировки раздели список на части до 500 записей')
            if not set(requested)<=set(ids):raise ValueError('Записи не принадлежат списку')
            values=iter(requested);ids=[next(values) if ident in requested else ident for ident in ids]
            for number,ident in enumerate(ids):db.execute('UPDATE hub_entries SET position=?,revision=revision+1 WHERE id=?',(number,ident))
            db.execute('UPDATE hub_lists SET revision=revision+1 WHERE id=?',(row['id'],));return {'ok':True}
        if op in ('share','unshare'):
            row=_list(db,user,data['list_id'],True);member=positive(data['member'])
            if 'revision' in data and data['revision']!=row['revision']:raise ValueError('Список изменился. Обнови страницу.')
            if op=='share':
                if db.execute('SELECT count(*) FROM hub_members WHERE list_id=?',(row['id'],)).fetchone()[0]>=100:raise ValueError('Не больше 100 участников')
                db.execute('INSERT OR IGNORE INTO hub_members VALUES(?,?)',(row['id'],member))
            else:db.execute('DELETE FROM hub_members WHERE list_id=? AND user_id=?',(row['id'],member))
            db.execute('UPDATE hub_lists SET revision=revision+1 WHERE id=?',(row['id'],))
            return {'ok':True}
        if op=='create':
            kind=data.get('kind','note')
            if kind not in ('note','task','capture','activity'):raise ValueError('Неизвестный тип')
            key=data.get('source_key')
            if key is not None:key=clean(key,100)
            if key:
                previous=db.execute('SELECT id FROM hub_entries WHERE user_id=? AND source_key=?',(user,key)).fetchone()
                if previous:return {'id':previous[0],'replayed':True}
            if db.execute('SELECT count(*) FROM hub_entries WHERE user_id=?',(user,)).fetchone()[0]>=modules.setting('task_limit',path):raise ValueError('Достигнут лимит личных записей')
            list_id=data.get('list_id')
            if list_id:_list(db,user,list_id)
            profile=db.execute('SELECT timezone FROM hub_profiles WHERE user_id=?',(user,)).fetchone()
            zone=profile[0] if profile else modules.setting('timezone',path)
            due=due_time(data.get('due'),zone)
            repeat=data.get('repeat_days',0)
            if type(repeat) is not int or not 0<=repeat<=365:raise ValueError('Повтор: 0–365 дней')
            if repeat and due is None:raise ValueError('Для повтора нужна дата')
            if due is not None and not modules.enabled('reminders',path):raise ValueError('Напоминания выключены')
            body=data.get('body','');tags=data.get('tags','')
            if not isinstance(body,str) or len(body)>8000 or not isinstance(tags,str) or len(tags)>500:raise ValueError('Слишком длинный текст или теги')
            duration=data.get('duration',30)
            if type(duration) is not int or not 1<=duration<=1440:raise ValueError('Длительность: 1–1440 минут')
            photo=data.get('photo')
            if photo is not None and (not isinstance(photo,str) or len(photo)>500):raise ValueError('Неверное вложение')
            ident=db.execute('INSERT INTO hub_entries(user_id,list_id,kind,title,body,photo,tags,due,duration,repeat_days,created,source_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(user,list_id or None,kind,clean(data['title'],300),body,photo,tags,due,duration,repeat,now,key)).lastrowid
            reviewed=data.get('reviewed',not(kind=='capture' or (key or '').startswith('capture:')))
            if type(reviewed) is not bool:raise ValueError('Некорректная отметка разбора')
            position=db.execute('SELECT COALESCE(min(position),0)-1 FROM hub_entries WHERE list_id=?',(list_id,)).fetchone()[0] if list_id else db.execute('SELECT COALESCE(min(position),0)-1 FROM hub_entries WHERE list_id IS NULL AND user_id=?',(user,)).fetchone()[0]
            db.execute('UPDATE hub_entries SET reviewed=?,position=? WHERE id=?',(int(reviewed),position,ident))
            if list_id:db.execute('UPDATE hub_lists SET revision=revision+1 WHERE id=?',(list_id,))
            return {'id':ident}
        row=db.execute('SELECT * FROM hub_entries WHERE id=?',(int(data['id']),)).fetchone()
        if not _access(db,user,row):raise ValueError('Запись недоступна')
        if op=='vote':
            if row['deleted']:raise ValueError('Запись в корзине')
            value=data['value']
            if type(value) is not int or value not in (-1,0,1):raise ValueError('Голос: -1, 0, 1')
            db.execute('INSERT INTO hub_votes VALUES(?,?,?) ON CONFLICT(entry_id,user_id) DO UPDATE SET value=excluded.value',(row['id'],user,value));return {'ok':True}
        # Only author edits/deletes personal text, even in a shared list.
        if not _access(db,user,row,True):raise ValueError('Изменять запись может её автор')
        if type(data.get('revision')) is not int or data['revision']!=row['revision']:raise ValueError('Запись изменилась. Обнови список.')
        db.execute('INSERT INTO hub_history(entry_id,user_id,created,operation,snapshot) VALUES(?,?,?,?,?)',(row['id'],user,now,op,json.dumps(dict(row),ensure_ascii=False)))
        db.execute('DELETE FROM hub_history WHERE entry_id=? AND id NOT IN(SELECT id FROM hub_history WHERE entry_id=? ORDER BY id DESC LIMIT 100)',(row['id'],row['id']))
        if op in ('done','reopen','delete','restore'):
            column='done' if op in ('done','reopen') else 'deleted';value=0 if op in ('restore','reopen') else 1
            db.execute(f'UPDATE hub_entries SET {column}=?,revision=revision+1 WHERE id=?',(value,row['id']))
        elif op=='undo':
            previous=db.execute('SELECT id,operation,snapshot FROM hub_history WHERE entry_id=? ORDER BY id DESC LIMIT 1 OFFSET 1',(row['id'],)).fetchone()
            if not previous:raise ValueError('Нет предыдущего изменения')
            if previous['operation'] in ('snooze','schedule','cancel_reminder','move','review'):raise ValueError('Для времени задай новый перенос. Уже отправленные напоминания не отменяются.')
            value=json.loads(previous['snapshot'])
            # Undo content/state only: restoring an old due/delivery would resend a completed occurrence.
            db.execute("UPDATE hub_entries SET title=?,body=?,tags=?,done=?,deleted=?,revision=revision+1 WHERE id=?",(value['title'],value['body'],value['tags'],value['done'],value['deleted'],row['id']))
        elif op=='review':
            value=data.get('reviewed',True)
            if type(value) is not bool:raise ValueError('Нужна отметка разбора')
            db.execute('UPDATE hub_entries SET reviewed=?,revision=revision+1 WHERE id=?',(int(value),row['id']))
        elif op=='move':
            target=data.get('list_id')
            if target is not None:_list(db,user,target)
            position=db.execute('SELECT COALESCE(min(position),0)-1 FROM hub_entries WHERE list_id IS ?',(target,)).fetchone()[0]
            db.execute('UPDATE hub_entries SET list_id=?,position=?,revision=revision+1 WHERE id=?',(target,position,row['id']))
            for lid in set([target,row['list_id']])-{None}:db.execute('UPDATE hub_lists SET revision=revision+1 WHERE id=?',(lid,))
        elif op in ('schedule','cancel_reminder'):
            if op=='cancel_reminder':due=None;repeat=0
            else:
                if not modules.enabled('reminders',path):raise ValueError('Напоминания выключены')
                profile=db.execute('SELECT timezone FROM hub_profiles WHERE user_id=?',(user,)).fetchone()
                due=due_time(data.get('due'),profile[0] if profile else modules.setting('timezone',path))
                if due is None:raise ValueError('Укажи будущее время')
                repeat=data.get('repeat_days',0)
                if type(repeat) is not int or not 0<=repeat<=365:raise ValueError('Повтор: 0–365 дней')
            db.execute("UPDATE hub_entries SET due=?,repeat_days=?,delivery=?,revision=revision+1 WHERE id=?",(due,repeat,'pending' if due is not None else 'cancelled',row['id']))
        elif op=='edit':
            title=clean(data['title'],300);body=data.get('body','');tags=data.get('tags','')
            if not isinstance(body,str) or len(body)>8000 or not isinstance(tags,str) or len(tags)>500:raise ValueError('Слишком длинный текст')
            duration=data.get('duration',row['duration'])
            if type(duration) is not int or not 1<=duration<=1440:raise ValueError('Длительность: 1–1440 минут')
            db.execute('UPDATE hub_entries SET title=?,body=?,tags=?,duration=?,revision=revision+1 WHERE id=?',(title,body,tags,duration,row['id']))
        elif op=='snooze':
            minutes=data['minutes']
            if type(minutes) is not int or not 1<=minutes<=525600:raise ValueError('Перенос: 1–525600 минут')
            if not modules.enabled('reminders',path):raise ValueError('Напоминания выключены')
            db.execute("UPDATE hub_entries SET due=?,done=0,delivery='pending',revision=revision+1 WHERE id=?",(now+minutes*60,row['id']))
        else:raise ValueError('Неизвестная операция')
    return {'ok':True}


def claim(path,now=None):
    initialize(path);now=time.time() if now is None else now
    with transaction(path) as db:
        row=db.execute("SELECT * FROM hub_entries WHERE due<=? AND deleted=0 AND done=0 AND delivery='pending' ORDER BY due LIMIT 1",(now,)).fetchone()
        if not row:return None
        db.execute("UPDATE hub_entries SET delivery='attempted',revision=revision+1 WHERE id=?",(row['id'],))
        return dict(row)


def delivered(path,ident):
    with transaction(path) as db:
        row=db.execute('SELECT * FROM hub_entries WHERE id=?',(ident,)).fetchone()
        if not row or row['delivery']!='attempted':return
        if row['repeat_days'] and not row['deleted'] and not row['done']:
            step=row['repeat_days']*86400;due=row['due']
            due+=max(1,int((time.time()-due)//step)+1)*step
            db.execute("UPDATE hub_entries SET due=?,delivery='pending',revision=revision+1 WHERE id=?",(due,ident))
        else:db.execute("UPDATE hub_entries SET delivery='sent',revision=revision+1 WHERE id=?",(ident,))


async def reminders(path,bot):
    import asyncio
    if not modules.enabled('organizer',path) or not modules.enabled('reminders',path):return
    for _ in range(modules.setting('reminder_batch',path)):
        row=await asyncio.to_thread(claim,path)
        if not row:return
        try:
            from azella.platform_access import background_allowed
            root_path,scope=modules.configuration_path(path)
            allowed=await asyncio.to_thread(background_allowed,root_path,'remind',user_id=row['user_id'],group_id=scope if scope<0 else None)
            if not allowed or not modules.enabled('organizer',path) or not modules.enabled('reminders',path):
                with transaction(path) as db:db.execute("UPDATE hub_entries SET delivery='cancelled',revision=revision+1 WHERE id=? AND delivery='attempted'",(row['id'],))
                continue
            await bot.send_message(row['user_id'],'⏰ '+row['title']+'\n\n/hub — выполнить, перенести или отменить',parse_mode=None)
        except asyncio.CancelledError:raise
        except Exception:continue # Ambiguous sends remain attempted; no duplicate automatic resend.
        await asyncio.to_thread(delivered,path,row['id'])


ACTIVITIES=[('Отдохнуть дома',20,'дома отдых бесплатно'),('Погулять',30,'улица отдых бесплатно'),('Приготовить что-нибудь',45,'дома еда'),('Почитать',20,'дома учёба бесплатно'),('Посмотреть фильм',120,'дома отдых'),('Разобрать одну полку',15,'дома дела бесплатно'),('Позаниматься',30,'дома учёба бесплатно'),('Сыграть в настольную игру',40,'дома вдвоём отдых'),('Выпить чай и поболтать',20,'дома вдвоём отдых'),('Сделать фотографии на прогулке',40,'улица отдых бесплатно')]
def choose(minutes=120,filters='',path=None,user=None):
    tokens=set(filters.casefold().split())
    if path and user:
        initialize(path)
        with reading(path) as db:
            own=[dict(r) for r in db.execute("SELECT title,tags,duration FROM hub_entries WHERE user_id=? AND kind='activity' AND deleted=0 AND done=0",(user,))]
        if own:
            choices=[r['title'] for r in own if r['duration']<=minutes and tokens<=set(r['tags'].casefold().split())]
            return secrets.choice(choices) if choices else 'В твоём списке нет подходящего занятия. Измени время или условия.'
    candidates=[title for title,duration,tags in ACTIVITIES if duration<=minutes and tokens<=set(tags.split())]
    return secrets.choice(candidates) if candidates else 'Нет подходящего варианта. Увеличь время или убери одно условие.'
