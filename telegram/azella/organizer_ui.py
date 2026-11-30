"""Explicit private organizer commands; no unsolicited capture or group disclosure."""
import asyncio
from datetime import datetime,timedelta,timezone
from aiogram import BaseMiddleware,F
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton as Button,InlineKeyboardMarkup as Markup,CallbackQuery
from azella import modules,organizer
from azella.cleanup import classified


class ModuleMiddleware(BaseMiddleware):
    def __init__(self,path):self.path=path
    async def __call__(self,handler,event,data):
        callback=isinstance(event,CallbackQuery);message=event.message if callback else event
        if not message:return await handler(event,data)
        value=(event.data or '') if callback else (message.text or '').split(' ',1)[0].split('@')[0].lstrip('/')
        module=modules.callback_module(value) if callback else modules.bot_module(value)
        path=self.path() if callable(self.path) else self.path
        # Native sticker uploads also respect the module's live switch.
        if not callback and getattr(message,'sticker',None):module='stickers'
        if not callback and getattr(message,'photo',None):module='photos'
        if not callback and getattr(message,'voice',None):module='voice'
        if module and not await asyncio.to_thread(modules.enabled,module,path,message.chat.id):
            if callback:return await event.answer('Этот модуль выключен администратором',show_alert=True)
            return await classified(message.answer('Этот модуль выключен администратором',parse_mode=None),'protected')
        result=await handler(event,data)
        if not callback and value:
            try:
                from azella.usage_metrics import record
                await asyncio.to_thread(record,path,value,message.from_user.id,message.chat.id)
            except Exception:
                import logging
                logging.getLogger('azella.metrics').warning('counter_write_failed')
        return result


class CommandAccessMiddleware(BaseMiddleware):
    def __init__(self,app):self.app=app
    async def __call__(self,handler,event,data):
        from azella import bot_commands
        callback=isinstance(event,CallbackQuery);message=event.message if callback else event
        actor=getattr(event,'from_user',None)
        if not message or not actor:return await handler(event,data)
        if callback:name=bot_commands.callback_command(event.data or '')
        else:
            raw=message.text or ''
            name=raw.split()[0][1:].split('@')[0] if raw.startswith('/') else None
        if not name or actor.id==self.app.OWNER_ID:return await handler(event,data)
        path=self.app.store.path;scope=message.chat.id
        user_allowed=await asyncio.to_thread(bot_commands.allowed,path,name,scope=scope)
        admin_allowed=await asyncio.to_thread(bot_commands.allowed,path,name,scope=scope,admin=True)
        if user_allowed and admin_allowed:return await handler(event,data)
        admin=await self.app.is_admin(actor.id,event.bot,scope)
        if not admin and (name.startswith('cleanup') or name=='clean') and actor.id in getattr(self.app,'CLEANUP_ADMINS',set()):admin=True
        if not admin and name in ('review','editrequest') and hasattr(self.app,'is_moderator'):admin=await self.app.is_moderator(actor.id,event.bot,scope)
        if admin_allowed if admin else user_allowed:return await handler(event,data)
        if callback:return await event.answer('Эта команда недоступна для твоей роли',show_alert=True)
        audience=bot_commands.CATALOG.get(name,{}).get('audience')
        if audience=='owner' or(not admin and audience=='admins'):return None
        return await classified(message.answer('Эта команда недоступна для твоей роли. /help — помощь.',parse_mode=None),'protected')


def buttons(rows):return Markup(inline_keyboard=[[Button(text=t,callback_data=v) for t,v in row] for row in rows])


async def show(app,message,user,offset=0,state='all'):
    data=await asyncio.to_thread(organizer.view,app.store.path,user,'',offset,state)
    rows=[r for r in data['rows'] if not r['deleted']]
    text={'inbox':'📥 Входящие','upcoming':'⏰ Ближайшие напоминания'}.get(state,'🗂 Моё пространство')+'\n\n'+('\n'.join(f"#{r['id']} {'✓' if r['done'] else '○'} {r['title']}" for r in rows) or 'Пока пусто.')
    text+='\n\n/note текст — заметка\n/task текст — задача\n/remind 30 текст — напомнить через 30 минут\n/capture — сохранить сообщение ответом\n/find запрос — поиск по каталогу и личным записям\n/choose 30 дома отдых — выбрать занятие\n/hub ID — открыть запись\n/hub inbox — разобрать сохранённое\n/remind edit ID ДАТА ДНИ — изменить срок и повтор\n/remind move ID МИНУТЫ — перенести\n/remind cancel ID — отменить\n/hub newlist Название — создать список\n/hub share СПИСОК TELEGRAM_ID — дать доступ\n/hub export — выгрузить мои записи\n/hub erase — удалить мои данные'
    nav=[]
    if offset:nav.append(('← Назад',f'hub:page:{max(0,offset-50)}:{state}'))
    if data['has_more']:nav.append(('Далее →',f'hub:page:{offset+50}:{state}'))
    await classified(message.answer(text[:4000],parse_mode=None,reply_markup=buttons(([nav] if nav else [])+[[('📥 Входящие','hub:view:inbox'),('⏰ Напоминания','hub:view:upcoming')]])),'protected')


def install(app):
    async def private(m):
        if m.chat.type!='private' or not m.from_user or m.chat.id!=m.from_user.id:
            await classified(m.answer('Личные записи доступны в личном чате с ботом.',parse_mode=None),'protected');return False
        return True

    @app.dp.message(Command('hub','note','task','remind','reminders','find','capture','choose'))
    async def command(m):
        if not await private(m):return
        user=m.from_user.id;cmd=(m.text or '').split()[0].split('@')[0][1:];arg=(m.text or '').partition(' ')[2].strip()
        try:
            if cmd=='choose':
                parts=arg.split(maxsplit=1);minutes=int(parts[0]) if parts else 120
                if not 1<=minutes<=1440:raise ValueError('Время: 1–1440 минут')
                return await classified(m.answer(await asyncio.to_thread(organizer.choose,minutes,parts[1] if len(parts)>1 else '',app.store.path,user),parse_mode=None),'random_result')
            if cmd=='reminders':return await show(app,m,user,state='upcoming')
            if cmd=='remind' and arg.split() and arg.split()[0] in ('edit','move','cancel','repeat'):
                import shlex
                parts=shlex.split(arg);operation=parts[0]
                if len(parts)<2:raise ValueError('/remind edit ID ДАТА [ПОВТОР_ДНЕЙ], /remind move ID МИНУТЫ или /remind cancel ID')
                row=await asyncio.to_thread(organizer.entry,app.store.path,user,int(parts[1]))
                value={'id':row['id'],'revision':row['revision']}
                if operation=='cancel' and len(parts)==2:value['operation']='cancel_reminder'
                elif operation=='move' and len(parts)==3:value.update(operation='snooze',minutes=int(parts[2]))
                elif operation=='edit' and len(parts) in (3,4):value.update(operation='schedule',due=parts[2],repeat_days=int(parts[3]) if len(parts)==4 else row['repeat_days'])
                elif operation=='repeat' and len(parts)==3 and row['due']:
                    value.update(operation='schedule',due=datetime.fromtimestamp(row['due'],timezone.utc).isoformat(),repeat_days=int(parts[2]))
                else:raise ValueError('Укажи будущую дату: /remind edit ID 2026-11-01T18:00 7. Повтор 0 — без повтора.')
                await asyncio.to_thread(organizer.action,app.store.path,user,value)
                return await open_entry(m,user,row['id'])
            if cmd=='hub':
                import shlex
                parts=shlex.split(arg)
                if arg in ('inbox','upcoming'):return await show(app,m,user,state=arg)
                if parts and parts[0] in ('newlist','rename','share','unshare','review','move'):
                    operation=parts[0]
                    if operation=='newlist' and len(parts)>1:value={'operation':'list','name':' '.join(parts[1:])}
                    elif operation in ('rename','share','unshare') and len(parts)>=3:
                        current=await asyncio.to_thread(organizer.view,app.store.path,user)
                        row=next((row for row in current['lists'] if row['id']==int(parts[1])),None)
                        if not row:raise ValueError('Список недоступен')
                        value={'operation':'rename_list' if operation=='rename' else operation,'list_id':row['id'],'revision':row['revision']}
                        if operation=='rename':value['name']=' '.join(parts[2:])
                        else:value['member']=int(parts[2])
                    elif operation in ('review','move') and len(parts)>1:
                        row=await asyncio.to_thread(organizer.entry,app.store.path,user,int(parts[1]))
                        value={'operation':operation,'id':row['id'],'revision':row['revision']}
                        if operation=='move':
                            if len(parts)!=3:raise ValueError('/hub move ID СПИСОК или /hub move ID private')
                            value['list_id']=None if parts[2]=='private' else int(parts[2])
                    else:raise ValueError('/hub newlist Название · /hub rename СПИСОК Название · /hub share СПИСОК TELEGRAM_ID · /hub review ID')
                    result=await asyncio.to_thread(organizer.action,app.store.path,user,value)
                    return await classified(m.answer('Сохранено'+(' · список #'+str(result['id']) if result.get('id') else '')+'. Доступ участника распространяется на все записи совместного списка.',parse_mode=None),'protected')
                if arg=='export':
                    from aiogram.types import BufferedInputFile
                    import json
                    value=await asyncio.to_thread(organizer.action,app.store.path,user,{'operation':'export'})
                    return await m.answer_document(BufferedInputFile(json.dumps(value,ensure_ascii=False,indent=2).encode(),filename='azella-personal.json'))
                if arg=='erase DELETE':
                    await asyncio.to_thread(organizer.action,app.store.path,user,{'operation':'erase','confirm':'DELETE'})
                    return await m.answer('Личные записи и списки удалены.',parse_mode=None)
                if arg=='erase':return await m.answer('Удалить все свои записи, голоса и списки без восстановления: /hub erase DELETE. Чужие записи сохранятся у авторов.',parse_mode=None)
                if not arg:return await show(app,m,user)
                return await open_entry(m,user,int(arg))
            if cmd=='find':
                if not arg:raise ValueError('Напиши /find запрос')
                data=await asyncio.to_thread(organizer.view,app.store.path,user,arg)
                text='Личные записи:\n'+('\n'.join(f"#{r['id']} · {r['title']}" for r in data['rows'] if not r['deleted']) or 'Ничего не найдено.')
                await classified(m.answer(text[:4000],parse_mode=None),'search_result')
                if await asyncio.to_thread(modules.enabled,'library',app.store.path):
                    return await app.navigator.create(m,arg,{'movie','series','book','place','recipe'})
                return
            if cmd=='capture':
                source=m.reply_to_message
                if not source:raise ValueError('Ответь /capture на текст, ссылку, пересланное сообщение или фото. Перед сохранением выбери раздел.')
                body=source.text or source.caption or ''
                if not body and not source.photo:raise ValueError('Поддерживаются текст, ссылки и фото. Для голосового используй /voice и сохрани расшифровку.')
                # Callback is tied to the actor's private chat and original message ID.
                rows=[[('Заметка',f'hub:save:{source.message_id}:note'),('Задача',f'hub:save:{source.message_id}:task')],[(title,f'hub:save:{source.message_id}:{kind}') for title,kind in [('Фильм','movie'),('Книга','book'),('Рецепт','recipe')]], [('Место',f'hub:save:{source.message_id}:place'),('Разное',f'hub:save:{source.message_id}:article')]]
                # Persist only a short-lived preview; no library publication.
                await asyncio.to_thread(save_preview,app.store.path,user,source)
                return await classified(m.answer('Сохранить в личное пространство?\n\n'+body[:1500]+'\n\nФото останется доступным через Telegram. Выбор раздела не публикует запись в общий каталог.',parse_mode=None,reply_markup=buttons(rows)),'protected')
            data={'operation':'create','kind':'note' if cmd=='note' else 'task','title':arg,'source_key':f'command:{m.chat.id}:{m.message_id}'}
            if cmd=='remind':
                parts=arg.split(maxsplit=1)
                if len(parts)!=2 or not parts[0].isascii() or not parts[0].isdecimal():raise ValueError('/remind МИНУТЫ ТЕКСТ, например /remind 30 Почитать')
                minutes=int(parts[0])
                if not 1<=minutes<=525600:raise ValueError('От 1 минуты до года')
                data.update(title=parts[1],due=(datetime.now(timezone.utc)+timedelta(minutes=minutes)).isoformat())
            value=await asyncio.to_thread(organizer.action,app.store.path,user,data)
            await classified(m.answer(f"Сохранено #{value['id']}. /hub {value['id']} — открыть",parse_mode=None),'protected')
        except (ValueError,KeyError) as exc:await classified(m.answer(str(exc),parse_mode=None),'protected')

    async def open_entry(m,user,ident):
        # Locate by ID within ACL, independent of pagination.
        row=await asyncio.to_thread(entry,app.store.path,user,ident)
        labels=[('Восстановить','restore')] if row['deleted'] else [('Выполнено','done'),('Вернуть в работу','reopen'),('＋30 минут','snooze'),('В корзину','delete'),('Отменить изменение','undo')]
        controls=[[(title,f"hub:act:{row['id']}:{row['revision']}:{op}") for title,op in labels[:2]]]
        if len(labels)>2:controls.append([(title,f"hub:act:{row['id']}:{row['revision']}:{op}") for title,op in labels[2:]])
        controls.append([('👍',f"hub:vote:{row['id']}:1"),('👎',f"hub:vote:{row['id']}:-1"),('🗂 Мои записи','hub:page:0')])
        body=f"#{row['id']} · {row['title']}\n\n{row['body']}\n\nТеги: {row['tags']}\nУведомление: {row['delivery']}"
        body+='\nИзменить: /remind edit '+str(row['id'])+' ДАТА ПОВТОР_ДНЕЙ · /remind move '+str(row['id'])+' МИНУТЫ · /remind cancel '+str(row['id'])
        if row['due']:body+='\nСрок UTC: '+datetime.fromtimestamp(row['due'],timezone.utc).isoformat(timespec='minutes')
        if row.get('photo'):await m.answer_photo(row['photo'],caption='Вложение личной записи')
        await classified(m.answer(body[:4000],reply_markup=buttons(controls),parse_mode=None),'protected')

    @app.dp.callback_query(F.data.startswith('hub:'))
    async def callback(c):
        m=c.message
        if not m or m.chat.type!='private' or m.chat.id!=c.from_user.id:return await c.answer('Открой личный чат',show_alert=True)
        p=c.data.split(':');user=c.from_user.id
        try:
            if p[1]=='page':await show(app,m,user,int(p[2]),p[3] if len(p)>3 else 'all')
            elif p[1]=='view':await show(app,m,user,state=p[2])
            elif p[1]=='save':
                value=await asyncio.to_thread(commit_preview,app.store.path,user,int(p[2]),p[3])
                await m.edit_reply_markup(reply_markup=None)
                await open_entry(m,user,value['id'])
            elif p[1]=='vote':await asyncio.to_thread(organizer.action,app.store.path,user,{'operation':'vote','id':int(p[2]),'value':int(p[3])})
            elif p[1]=='act':
                await asyncio.to_thread(organizer.action,app.store.path,user,{'operation':p[4],'id':int(p[2]),'revision':int(p[3]),'minutes':30})
                await open_entry(m,user,int(p[2]))
            await c.answer('Готово')
        except (ValueError,KeyError) as exc:await c.answer(str(exc)[:180],show_alert=True)


def entry(path,user,ident):
    organizer.initialize(path)
    with organizer.reading(path) as db:
        row=db.execute('SELECT * FROM hub_entries WHERE id=?',(ident,)).fetchone()
        if not organizer._access(db,user,row):raise ValueError('Запись недоступна')
        return dict(row)


def save_preview(path,user,message):
    import json,time
    organizer.initialize(path)
    with organizer.transaction(path) as db:
        db.execute('CREATE TABLE IF NOT EXISTS hub_previews(user_id INTEGER,message_id INTEGER,payload TEXT,expires REAL,PRIMARY KEY(user_id,message_id))')
        db.execute('DELETE FROM hub_previews WHERE expires<?',(time.time(),))
        if db.execute('SELECT count(*) FROM hub_previews WHERE user_id=?',(user,)).fetchone()[0]>=30:raise ValueError('Заверши один из открытых предпросмотров или подожди 10 минут')
        db.execute('INSERT OR REPLACE INTO hub_previews VALUES(?,?,?,?)',(user,message.message_id,json.dumps({'body':(message.text or message.caption or '')[:8000],'photo':message.photo[-1].file_id if message.photo else None}),time.time()+600))


def commit_preview(path,user,message_id,kind):
    import json,time
    if kind not in ('note','task','movie','book','recipe','place','article'):raise ValueError('Неизвестный раздел')
    with organizer.reading(path) as db:
        row=db.execute('SELECT payload FROM hub_previews WHERE user_id=? AND message_id=? AND expires>?',(user,message_id,time.time())).fetchone()
        if not row:raise ValueError('Предпросмотр истёк. Повтори /capture')
        value=json.loads(row[0])
    body=value['body'];title=(body.splitlines()[0] if body else 'Фото из Telegram')[:300]
    return organizer.action(path,user,dict(operation='create',kind=kind if kind in ('note','task') else 'capture',title=title,body=body,tags='' if kind in ('note','task') else kind,photo=value['photo'],source_key='capture:'+str(message_id)))
