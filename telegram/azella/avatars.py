"""Manifest-driven avatars; Telegram effects occur only through AvatarManager."""
import asyncio
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import logging
import secrets
import os
import sys
from contextlib import contextmanager
import time as clock
from pathlib import Path
from zoneinfo import ZoneInfo

from azella.group_destinations import supergroup_id

from aiogram.types import FSInputFile, InlineKeyboardMarkup, InlineKeyboardButton, InputMediaPhoto
from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter

_SOURCE_ROOT = Path(__file__).resolve().parent.parent
PROJECT_ROOT = next((root for root in (_SOURCE_ROOT,_SOURCE_ROOT/'share/azella',Path(sys.prefix)/'share/azella')
                     if (root/'assets/avatars/manifest.json').is_file()),_SOURCE_ROOT)
MANIFEST = PROJECT_ROOT / 'assets/avatars/manifest.json'
def group_avatar_chat():
    return supergroup_id('AZELLA_AVATAR_CHAT_ID')


@contextmanager
def avatar_lease(database):
    """Serialize Bot/Studio photo effects without holding a database transaction."""
    from azella.runtime import process_lock
    try:
        with process_lock(str(database)+'.avatar.lock'):yield
    except RuntimeError as exc:
        if str(exc)!='Another AZELLA process holds the database runtime lock':raise
        raise ValueError('Group photo update already in progress') from None


def avatar_directory(database):
    return Path(os.getenv('AZELLA_AVATAR_DIRECTORY',str(database)+'.avatars')).resolve()


def managed_avatar_paths(uploads,directory):
    if not isinstance(uploads,dict) or len(uploads)>24:raise ValueError('Invalid avatar upload inventory')
    result={}
    for name,extension in uploads.items():
        if not isinstance(name,str) or not name.startswith('upload_') or len(name)!=71 or any(c not in '0123456789abcdef' for c in name[7:]) or extension not in ('.jpg','.png'):
            raise ValueError('Invalid managed avatar reference')
        path=Path(directory)/(name+extension)
        if path.is_symlink():raise ValueError('Symlink avatar is not permitted')
        result[name]=path
    return result


def snapshot_avatar_paths(database,directory):
    """Read only the inventory in a coordinated SQLite snapshot."""
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():return {}
        row=db.execute("SELECT value FROM settings WHERE key='avatar_uploads'").fetchone()
    paths=managed_avatar_paths(json.loads(row[0]) if row else {},directory)
    for name,path in paths.items():
        validate_image(path)
        if hashlib.sha256(path.read_bytes()).hexdigest()!=name[7:]:raise ValueError('Managed avatar hash mismatch')
    return paths


LABELS = {'default':'Обычные дни', 'new_year':'Новый год', 'valentines':'День влюблённых',
          'easter':'Пасха', 'ligo':'Лиго', 'halloween':'Хэллоуин',
          'latvia_independence':'День независимости Латвии', 'winter':'Зима',
          'spring':'Весна', 'summer':'Лето', 'autumn':'Осень'}
MONTHS = {1:'январь',2:'февраль',3:'март',4:'апрель',5:'май',6:'июнь',
          7:'июль',8:'август',9:'сентябрь',10:'октябрь',11:'ноябрь',12:'декабрь'}


def validate_image(path):
    """Fully decode bounded public assets, including truncated-file detection."""
    from PIL import Image
    if not 0 < path.stat().st_size <= 10_000_000:
        raise ValueError('Invalid avatar size')
    with Image.open(path) as image:
        if image.format not in {'JPEG','PNG'} or min(image.size)<320 or max(image.size)>4096:
            raise ValueError('Invalid avatar format or dimensions')
        if image.format=='JPEG' and path.suffix.lower() not in {'.jpg','.jpeg'} or image.format=='PNG' and path.suffix.lower()!='.png':
            raise ValueError('Avatar extension does not match image format')
        image.verify()
    with Image.open(path) as image:
        image.load()
        return image.size


def western_easter(year):
    """Gregorian Easter Sunday (Meeus/Jones/Butcher computus)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def holiday_dates(config, year):
    if config.get('calculation') == 'western_easter':
        start = end = western_easter(year)
    elif 'start' in config:
        month, day = map(int, config['start'].split('-'))
        start = date(year, month, day)
        month, day = map(int, config['end'].split('-'))
        end = date(year, month, day)
        if end < start:
            end = date(year + 1, month, day)
    else:
        start = date(year, config['month'], config.get('start_day', config.get('day')))
        end = date(year, config['month'], config.get('end_day', config.get('day')))
    if end < start:
        raise ValueError('Holiday ends before it starts')
    return start, end


class AvatarCalendar:
    def __init__(self, manifest=MANIFEST, project_root=PROJECT_ROOT):
        self.config = json.loads(Path(manifest).read_text(encoding='utf-8'))
        if not isinstance(self.config,dict) or any(not isinstance(self.config.get(key),dict) for key in ('assets','seasons','holidays')):
            raise ValueError('Invalid avatar manifest structure')
        self.padding({})
        self.zone = ZoneInfo(self.config['timezone'])
        if self.config['timezone'] != 'Europe/Riga':
            raise ValueError('Avatar timezone must be Europe/Riga')
        root = Path(project_root).resolve()
        media = (root / 'assets/avatars').resolve()
        self.assets = {}
        for name, filename in self.config['assets'].items():
            relative = Path(filename)
            if relative.is_absolute() or '..' in relative.parts:
                raise ValueError('Unsafe avatar path')
            current=root
            for part in relative.parts:
                current=current/part
                if current.is_symlink(): raise ValueError('Symlink avatar path')
            path = (root / relative).resolve(strict=True)
            if not path.is_relative_to(media) or not path.is_file() or path.suffix.lower() not in {'.jpg', '.jpeg', '.png'}:
                raise ValueError('Invalid avatar asset')
            self.assets[name] = path
            validate_image(path)
        if set(self.assets)!=set(LABELS):
            raise ValueError('Expected the eleven known avatar IDs')
        for name, months in self.config['seasons'].items():
            if name not in self.assets or not isinstance(months, list) or any(type(m) is not int or not 1 <= m <= 12 for m in months):
                raise ValueError('Invalid avatar season')
        for name, holiday in self.config['holidays'].items():
            if not isinstance(holiday,dict) or name not in self.assets or holiday.get('calculation', 'western_easter') != 'western_easter':
                raise ValueError('Invalid avatar holiday')
            self.padding(holiday)
            # Validate against leap and non-leap calendars, including cross-year end.
            for year in (2024, 2025):
                holiday_dates(holiday, year)

    def padding(self, holiday):
        before = holiday.get('before_days', self.config['before_days'])
        after = holiday.get('after_days', self.config['after_days'])
        if type(before) is not int or type(after) is not int or not 0 <= before <= 30 or not 1 <= after <= 30:
            raise ValueError('Invalid holiday padding')
        return before, after

    def select(self, now, manual=''):
        if now.tzinfo is None:
            raise ValueError('Avatar selection requires a timezone-aware datetime')
        if manual:
            if manual not in self.assets:
                raise ValueError('Unknown manual avatar')
            return manual, 'manual'
        today = now.astimezone(self.zone).date()
        # Manifest order is the deterministic tie-breaker for overlapping holidays.
        for name, config in self.config['holidays'].items():
            before, after = self.padding(config)
            for year in (today.year - 1, today.year, today.year + 1):
                start, end = holiday_dates(config, year)
                if start - timedelta(days=before) <= today < end + timedelta(days=after):
                    return name, 'holiday'
        for name, months in self.config['seasons'].items():
            if today.month in months:
                return name, 'season'
        return 'default', 'default'

    def next_check(self, now):
        if now.tzinfo is None:
            raise ValueError('Avatar scheduling requires a timezone-aware datetime')
        local = now.astimezone(self.zone)
        target = datetime.combine(local.date(), time(0, 5), self.zone)
        if target <= local:
            target = datetime.combine(local.date() + timedelta(days=1), time(0, 5), self.zone)
        return target

    def describe(self, name, year=None):
        if name not in self.assets: raise ValueError('Unknown avatar')
        if name in self.config['seasons']:
            return LABELS.get(name,name), 'сезон', ', '.join(MONTHS[m] for m in self.config['seasons'][name])
        if name in self.config['holidays']:
            year=year or datetime.now(self.zone).year
            holiday=self.config['holidays'][name]
            before,after=self.padding(holiday)
            start,end=holiday_dates(holiday,year)
            return LABELS.get(name,name), 'праздник', f'{(start-timedelta(days=before)):%d.%m.%Y} — {(end+timedelta(days=after-1)):%d.%m.%Y}'
        return LABELS.get(name,name), 'обычный день', 'вне настроенных сезонов и праздников'


class AvatarManager:
    def __init__(self, calendar, store, chat_id, admins, channel_id=0):
        self.calendar, self.store = calendar, store
        # Legacy constructor arguments stay compatible; non-group effects are retired.
        self.chat_id = chat_id
        self.lock = asyncio.Lock()

    async def selection(self, now=None, scope=None):
        await self.load_configuration()
        now = now or datetime.now(timezone.utc)
        manual=await self.store.setting('avatar_manual', '')
        if scope:
            self.check_scope(scope)
            manual=await self.store.setting('avatar_manual:'+scope,manual)
        return self.calendar.select(now, manual)

    @staticmethod
    def check_scope(scope):
        if scope not in {'group','channel','bot'}: raise ValueError('Unknown avatar target')

    async def enabled(self, scope):
        self.check_scope(scope)
        return scope=='group' and await self.store.setting('avatar_enabled:group','true')=='true'

    async def enable(self, scope, enabled, actor_id):
        self.check_scope(scope)
        if scope!='group':raise ValueError('Only the authorized group photo can be managed')
        await self.store.set_setting('avatar_enabled:'+scope,'true' if enabled else 'false')
        await self.store.audit('avatar_target_enabled',actor_id,{'scope':scope,'enabled':enabled})

    async def target_status(self, scope, state, **details):
        previous=json.loads(await self.store.setting('avatar_status:'+scope,'{}'))
        await self.store.set_setting('avatar_status:'+scope,json.dumps(dict(previous,state=state,**details)))

    async def gallery_view(self, token, name, target, confirm=None):
        if target!='group':raise ValueError('Only the authorized group photo can be managed')
        title,kind,period=self.calendar.describe(name)
        current,_=await self.selection(scope=target)
        caption=f'🌸 {title}\nID: {name}\nТип: {kind}\nПериод: {period}\n{TARGET_LABELS[target]}\nСтатус: {"выбрана" if current==name else "неактивная"}'
        def button(label,action): return InlineKeyboardButton(text=label,callback_data=f'av:{token}:{action}')
        if confirm:
            caption+='\n\nПодтвердить '+{'apply':'применение этой темы','auto':'автоматический режим','enable':'включение цели','disable':'отключение цели'}[confirm]+'?'
            rows=[[button('✅ Подтвердить','confirm'),button('Отмена','preview')]]
        else:
            rows=[[button('◀️ Предыдущая','prev'),button('▶️ Следующая','next')],
                  [button('👁 Предпросмотр','preview'),button('✅ Применить','apply')],
                  [button('🔄 Автоматически','auto')],
                  [button('Выключить' if await self.enabled(target) else 'Включить','disable' if await self.enabled(target) else 'enable')]]
        rows.append([button('🏠 Назад','home')])
        return caption,InlineKeyboardMarkup(inline_keyboard=rows)

    async def open_gallery(self, message, name=None):
        from azella.cleanup import classified
        name=name or (await self.selection(scope='group'))[0]
        if name not in self.calendar.assets: raise ValueError('Unknown avatar')
        token=secrets.token_urlsafe(12)
        caption,markup=await self.gallery_view(token,name,'group')
        path=self.calendar.assets[name]
        digest=await asyncio.to_thread(lambda:hashlib.sha256(path.read_bytes()).hexdigest())
        sent=await classified(message.answer_photo(FSInputFile(path),caption=caption,reply_markup=markup),'temporary_response')
        await self.store.db.execute('DELETE FROM avatar_gallery WHERE expires_at<=?',(clock.time(),))
        await self.store.db.execute('INSERT INTO avatar_gallery(token,user_id,chat_id,message_id,topic_id,name,target,digest,expires_at) VALUES(?,?,?,?,?,?,?,?,?)',
            (token,message.from_user.id,message.chat.id,sent.message_id,message.message_thread_id or 0,name,'group',digest,clock.time()+900))
        await self.store.db.commit()
        return token

    async def gallery_callback(self, callback, *, owner=False):
        from azella.cleanup import classified
        parts=(callback.data or '').split(':')
        if len(parts)!=3: return await callback.answer('Кнопка устарела',show_alert=True)
        _,token,action=parts
        async with self.store.db.execute('SELECT * FROM avatar_gallery WHERE token=?',(token,)) as cursor:
            row=await cursor.fetchone()
        m=callback.message
        if not row or not m or row['expires_at']<=clock.time() or (row['user_id'],row['chat_id'],row['message_id'],row['topic_id'])!=(callback.from_user.id,m.chat.id,m.message_id,m.message_thread_id or 0):
            return await callback.answer('Галерея устарела или открыта другим администратором. /avatars',show_alert=True)
        if clock.time()-row['last_click']<0.5: return await callback.answer('Подождите секунду')
        name,target=row['name'],row['target']
        if target!='group' or action in {'bot','channel','api','api_off'}:
            return await callback.answer('Доступна только фотография разрешённой группы',show_alert=True)
        confirm=None
        if action in {'prev','next'}:
            names=list(self.calendar.assets)
            name=names[(names.index(name)+(1 if action=='next' else -1))%len(names)]
        elif action=='group':
            target='group'
        elif action in {'apply','auto','enable','disable'}:
            if target!='group' and not owner: return await callback.answer('Доступно владельцу',show_alert=True)
            confirm=action
        elif action=='confirm':
            operation=row['confirm_action']
            if not operation: return await callback.answer('Сначала выберите действие',show_alert=True)
            if operation not in {'apply','auto','enable','disable'}:
                return await callback.answer('Действие больше не поддерживается',show_alert=True)
            if target!='group' and not owner: return await callback.answer('Доступно владельцу',show_alert=True)
            path=self.calendar.assets[name]
            digest=await asyncio.to_thread(lambda:hashlib.sha256(path.read_bytes()).hexdigest())
            if digest!=row['digest']: return await callback.answer('Изображение изменилось. Откройте /avatars заново.',show_alert=True)
            cursor=await self.store.db.execute('UPDATE avatar_gallery SET confirm_action=NULL WHERE token=? AND confirm_action=?',(token,operation))
            await self.store.db.commit()
            if cursor.rowcount!=1: return await callback.answer('Действие уже обработано')
            if operation in {'enable','disable'}:
                await self.enable(target,operation=='enable',callback.from_user.id)
            else:
                await self.reconcile(callback.bot,manual=name if operation=='apply' else '',actor_id=callback.from_user.id,target=target)
            await callback.answer('Настройка сохранена. /avatar_status — результат обновления.')
        elif action=='home':
            await callback.answer()
            markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='👁 Галерея',callback_data=f'av:{token}:preview')]])
            text=(await self.status())[:1024]
            try: return await classified(m.edit_caption(caption=text,reply_markup=markup),'temporary_response')
            except TelegramBadRequest:
                return await classified(m.answer(text,reply_markup=markup),'temporary_response')
        elif action!='preview': return await callback.answer('Неизвестное действие',show_alert=True)
        path=self.calendar.assets[name]
        digest=await asyncio.to_thread(lambda:hashlib.sha256(path.read_bytes()).hexdigest())
        caption,markup=await self.gallery_view(token,name,target,confirm)
        await self.store.db.execute('UPDATE avatar_gallery SET name=?,target=?,digest=?,confirm_action=?,last_click=? WHERE token=?',
            (name,target,digest,confirm,clock.time(),token))
        await self.store.db.commit()
        if action!='confirm': await callback.answer()
        try:
            await classified(m.edit_media(InputMediaPhoto(media=FSInputFile(path),caption=caption),reply_markup=markup),'temporary_response')
        except TelegramBadRequest:
            # Failed edits never delete the original message or modify a chat photo.
            sent=await classified(m.answer_photo(FSInputFile(path),caption=caption,reply_markup=markup),'temporary_response')
            await self.store.db.execute('UPDATE avatar_gallery SET message_id=? WHERE token=?',(sent.message_id,token))
            await self.store.db.commit()

    async def error(self, scope, exc):
        # Exception messages may contain tokens/requests; store only the error class.
        details = {'scope': scope, 'error': type(exc).__name__, 'at': datetime.now(timezone.utc).isoformat()}
        await self.store.set_setting('avatar_error', json.dumps(details))
        target=scope.split(':')[0]
        if target in {'group','channel','bot'}:
            state='forbidden' if isinstance(exc,TelegramForbiddenError) else 'no_permission' if isinstance(exc,PermissionError) else 'error'
            await self.target_status(target,state,error=type(exc).__name__,at=details['at'])
            if isinstance(exc,TelegramRetryAfter):
                await self.store.set_setting('avatar_retry_after:'+target,str(clock.time()+exc.retry_after))
        await self.store.audit('avatar_error', None, details)
        logging.warning('Avatar %s failed: %s', scope, type(exc).__name__)

    async def inspect_target(self, bot, scope, me=None):
        """Read-only diagnostics; no uploads or notifications."""
        self.check_scope(scope)
        if scope!='group':return 'unsupported'
        chat_id=self.chat_id
        if not chat_id: return 'not_connected'
        if type(chat_id) is not int or chat_id!=group_avatar_chat():return 'invalid_target'
        me=me or await bot.get_me()
        chat=await bot.get_chat(chat_id)
        if chat.type not in {'group','supergroup'}:
            return 'wrong_chat_type'
        member=await bot.get_chat_member(chat_id,me.id)
        return 'ready' if (member.status=='creator' or
            (member.status=='administrator' and member.can_change_info)) else 'no_permission'

    async def diagnose(self, bot):
        result={}
        for scope in ('group',):
            try: result[scope]=await self.inspect_target(bot,scope)
            except TelegramForbiddenError: result[scope]='forbidden'
            except Exception: result[scope]='unavailable'
        return '\n'.join(f'{TARGET_LABELS[s]}: {STATE_LABELS.get(v,v)}' for s,v in result.items())

    async def reconcile(self, bot, now=None, *, manual=None, actor_id=None, target=None):
        async with self.lock:
            with avatar_lease(self.store.path):
                return await self._reconcile(bot,now,manual=manual,actor_id=actor_id,target=target)

    async def configuration(self):
        values={key:await self.store.setting(key,'') for key in (
            'avatar_manual','avatar_manual:group','avatar_enabled:group','avatar_schedule','avatar_uploads')}
        revision=hashlib.sha256(json.dumps(values,sort_keys=True).encode()).hexdigest()
        return values,revision

    async def load_configuration(self):
        uploads=json.loads(await self.store.setting('avatar_uploads','{}'))
        self.calendar.assets.update(managed_avatar_paths(uploads,avatar_directory(self.store.path)))
        schedule=json.loads(await self.store.setting('avatar_schedule','null'))
        if schedule is not None:self.calendar.config['holidays']=self.validate_schedule(schedule)

    def validate_schedule(self,schedule):
        if not isinstance(schedule,dict) or len(schedule)>24:raise ValueError('At most 24 scheduled events')
        for name,event in schedule.items():
            if name not in self.calendar.assets or not isinstance(event,dict) or set(event)-{'start','end','month','day','start_day','end_day','before_days','after_days','calculation'}:
                raise ValueError('Invalid avatar event or image')
            modes=sum(key in event for key in ('calculation','start','month'))
            if modes!=1 or ('calculation' in event and event['calculation']!='western_easter'):
                raise ValueError('Choose one supported event date mode')
            if 'start' in event:
                if 'end' not in event or any(not isinstance(event[k],str) or len(event[k])!=5 for k in ('start','end')):
                    raise ValueError('Start and end must be MM-DD')
            for key in ('month','day','start_day','end_day'):
                if key in event and type(event[key]) is not int:raise ValueError('Event dates must be integers')
            self.calendar.padding(event)
            for year in (2024,2025):holiday_dates(event,year)
        return schedule

    async def control(self,bot,data,actor_id):
        """Revision checked settings, using the same lease and sender as daily checks."""
        async with self.lock:
            with avatar_lease(self.store.path):
                await self.load_configuration()
                _,revision=await self.configuration()
                if data.get('revision')!=revision:raise ValueError('Avatar configuration changed; reload before applying')
                operation=data.get('operation')
                if operation=='schedule':
                    value=self.validate_schedule(data.get('schedule'))
                    await self.store.set_setting('avatar_schedule',json.dumps(value))
                elif operation=='enabled':
                    if type(data.get('enabled')) is not bool:raise ValueError('Enabled must be boolean')
                    await self.enable('group',data['enabled'],actor_id)
                elif operation in ('apply','default','auto'):
                    name='' if operation=='auto' else 'default' if operation=='default' else data.get('name')
                    if name is None or name and name not in self.calendar.assets:raise ValueError('Unknown avatar')
                    if operation!='auto' and os.getenv('AZELLA_GROUP_AVATAR_WRITES','false').lower()!='true':
                        raise ValueError('Group photo writes are disabled; owner approval and AZELLA_GROUP_AVATAR_WRITES are required')
                    if not group_avatar_chat() or data.get('confirm_chat_id') != group_avatar_chat():raise ValueError('Confirm the authorized group ID')
                    await self._reconcile(bot,None,manual=name,actor_id=actor_id,target='group')
                else:raise ValueError('Unknown avatar operation')
                await self.store.audit('avatar_control',actor_id,{'operation':operation,'chat_id':group_avatar_chat()})

    async def _reconcile(self,bot,now,*,manual,actor_id,target):
        if target not in (None,'group'):raise ValueError('Only the authorized group photo can be managed')
        await self.load_configuration()
        if manual is not None:
            if manual and manual not in self.calendar.assets:raise ValueError('Unknown avatar ID')
            await self.store.set_setting('avatar_manual:group',manual)
            # Keep the legacy global manual setting consistent for old readers.
            await self.store.set_setting('avatar_manual',manual)
            await self.store.audit('avatar_mode',actor_id,{'manual':manual,'target':'group'})
        selected,reason=await self.selection(now,'group')
        await self.store.set_setting('avatar_selected',json.dumps({'id':selected,'reason':reason}))
        if os.getenv('AZELLA_GROUP_AVATAR_WRITES','false').lower()!='true':
            await self.target_status('group','writes_disabled')
            return selected,reason
        if not await self.enabled('group'):
            await self.target_status('group','disabled')
            return selected,reason
        if not group_avatar_chat() or self.chat_id != group_avatar_chat() or type(self.chat_id) is not int:
            await self.target_status('group','invalid_target')
            return selected,reason
        if float(await self.store.setting('avatar_retry_after:group','0'))>clock.time():return selected,reason
        try:
            path=self.calendar.assets[selected]
            await asyncio.to_thread(validate_image,path)
            digest=await asyncio.to_thread(lambda:hashlib.sha256(path.read_bytes()).hexdigest())
            if selected.startswith('upload_') and digest!=selected[7:]:raise ValueError('Managed avatar hash mismatch')
            signature=selected+':'+digest
            me=await bot.get_me()
            key=f'avatar_group:{me.id}:{self.chat_id}'
            if await self.store.setting(key)==signature:return selected,reason
            permission=await self.inspect_target(bot,'group',me)
            if permission!='ready':
                await self.target_status('group',permission,avatar=selected)
                if permission=='no_permission':await self.error('group',PermissionError())
                return selected,reason
            updated=await bot.set_chat_photo(self.chat_id,FSInputFile(path))
            if not updated:raise RuntimeError('Photo update was not accepted')
            at=datetime.now(timezone.utc).isoformat()
            await self.store.set_setting(key,signature)
            await self.target_status('group','updated',avatar=selected,updated_at=at,error=None)
            await self.store.set_setting('avatar_group_status',json.dumps({'avatar':selected,'updated_at':at}))
            await self.store.audit('avatar_group_updated',actor_id,{'chat_id':self.chat_id,'avatar':selected})
        except Exception as exc:await self.error('group',exc)
        return selected,reason

    async def safe_check(self, bot):
        try:
            await self.reconcile(bot)
        except Exception as exc:
            from azella.error_details import safe_error
            logging.warning('Avatar check failed: %s', safe_error(exc))
            try:
                await self.error('check', exc)
            except Exception as persist_exc:
                logging.warning('Avatar error could not be persisted: %s',safe_error(persist_exc))

    async def run(self, bot):
        await self.safe_check(bot)
        while True:
            target = self.calendar.next_check(datetime.now(timezone.utc)).astimezone(timezone.utc)
            while (remaining := (target - datetime.now(timezone.utc)).total_seconds()) > 0:
                await asyncio.sleep(min(remaining, 60))
            await self.safe_check(bot)

    async def status(self):
        name, reason = await self.selection(scope='group')
        label,_,period=self.calendar.describe(name)
        lines=['🌸 Azella — оформление',f'🎨 Тема: {label}',f'📅 Период: {period}']
        for scope in ('group',):
            current,mode=await self.selection(scope=scope)
            data=json.loads(await self.store.setting('avatar_status:'+scope,'{}'))
            state=data.get('state','pending')
            if not await self.enabled(scope): state='disabled'
            lines.append(f'{TARGET_LABELS[scope]}: {STATE_LABELS.get(state,"ошибка; /avatar_test — диагностика")}')
            lines.append(f'  {LABELS.get(current,current)} · {"ручной" if mode=="manual" else "автоматический"}')
            if data.get('updated_at'): lines.append('  Обновление: '+data['updated_at'])
        lines.append('🔄 Режим: '+('ручной' if reason=='manual' else 'автоматический'))
        lines.append('🕒 Следующая проверка: '+self.calendar.next_check(datetime.now(timezone.utc)).strftime('%d.%m.%Y %H:%M Europe/Riga'))
        return '\n'.join(lines)


TARGET_LABELS={'group':'👥 Группа'}
STATE_LABELS={'updated':'обновлён', 'disabled':'выключено','pending':'ожидает проверки',
    'not_connected':'не подключён','unsupported':'цель не поддерживается',
    'writes_disabled':'изменения фото отключены владельцем',
    'notification_failed':'уведомление не доставлено; администратору нужно открыть личный чат с ботом',
    'no_permission':'нет права изменять информацию чата',
    'forbidden':'чат недоступен: проверьте членство бота и выбранный чат',
    'error':'ошибка API; /avatar_test — диагностика',
    'invalid_target':'неверный тип ID: требуется ID группы или канала',
    'wrong_chat_type':'настроен чат другого типа', 'ready':'права подтверждены',
    'supported':'метод API поддерживается установленной библиотекой',
    'unavailable':'проверка API не удалась; повторите позже'}


def import_assets(archive, manifest=MANIFEST, *, apply=False):
    """Offline, allowlisted ZIP import. Originals are retained byte for byte.

    A supplied manifest maps IDs to archive filenames; absent that manifest,
    filenames must be exactly the known IDs. Nothing is inferred from pictures.
    """
    import io
    import shutil
    import tempfile
    import zipfile
    from PIL import Image, ImageOps
    manifest=Path(manifest)
    config=json.loads(manifest.read_text(encoding='utf-8'))
    ids=set(LABELS)
    if not isinstance(config,dict) or not isinstance(config.get('assets'),dict): raise ValueError('Invalid avatar manifest')
    if set(config['assets'])!=ids: raise ValueError('Expected the eleven known avatar IDs')
    with zipfile.ZipFile(archive) as bundle:
        entries=bundle.infolist()
        if len(entries)>100 or sum(e.file_size for e in entries)>120_000_000:
            raise ValueError('Oversized avatar archive')
        if len({e.filename for e in entries})!=len(entries): raise ValueError('Duplicate archive filenames')
        for entry in entries:
            path=Path(entry.filename)
            if path.is_absolute() or '..' in path.parts or '\\' in entry.filename or (entry.external_attr>>16)&0o170000==0o120000:
                raise ValueError('Unsafe archive entry')
        images=[e for e in entries if not e.is_dir() and Path(e.filename).suffix.lower() in {'.jpg','.jpeg','.png'}]
        if len(images)!=11: raise ValueError('Expected exactly eleven images')
        manifests=[e for e in entries if Path(e.filename).name=='manifest.json']
        if len(manifests)>1: raise ValueError('Ambiguous archive manifest')
        if manifests and manifests[0].file_size>100_000: raise ValueError('Oversized archive manifest')
        supplied=json.loads(bundle.read(manifests[0])) if manifests else {}
        if not isinstance(supplied,dict): raise ValueError('Invalid archive manifest')
        mapping=supplied.get('assets',{}) if manifests else {key:key for key in ids}
        if not isinstance(mapping,dict): raise ValueError('Invalid archive manifest')
        # Preserve the manifest as the authority for calendar configuration too.
        for field in ('timezone','before_days','after_days','seasons','holidays'):
            if field in supplied: config[field]=supplied[field]
        if set(mapping)!=ids: raise ValueError('Archive manifest must map the eleven known IDs')
        selected={}
        for key in ids:
            value=mapping[key]
            if not isinstance(value,str): raise ValueError('Invalid avatar filename')
            matches=[e for e in images if e.filename==value or
                     (Path(e.filename).name==Path(value).name if manifests else Path(e.filename).stem==key)]
            if len(matches)!=1: raise ValueError('Missing or ambiguous avatar filename: '+key)
            if matches[0].file_size>10_000_000: raise ValueError('Oversized avatar image')
            selected[key]=matches[0]
        if len({e.filename for e in selected.values()})!=11: raise ValueError('Avatar images must be distinct')
        digest=hashlib.sha256()
        report={'apply':apply,'images':[]}
        with tempfile.TemporaryDirectory(prefix='azella-avatar-import-') as temporary:
            staging=Path(temporary)/'bundle'
            (staging/'originals').mkdir(parents=True)
            (staging/'optimized').mkdir()
            metadata={}
            for key in sorted(ids):
                entry=selected[key]
                raw=bundle.read(entry)
                sha=hashlib.sha256(raw).hexdigest()
                digest.update((key+sha).encode())
                suffix=Path(entry.filename).suffix.lower()
                original=staging/'originals'/(key+suffix)
                original.write_bytes(raw)
                size=validate_image(original)
                with Image.open(io.BytesIO(raw)) as image:
                    image=ImageOps.exif_transpose(image).convert('RGB')
                    image.thumbnail((1024,1024))
                    image.save(staging/'optimized'/(key+'.jpg'),'JPEG',quality=90,optimize=True)
                validate_image(staging/'optimized'/(key+'.jpg'))
                metadata[key]={'original_sha256':sha,'dimensions':list(size),'original':key+suffix,
                               'optimized_sha256':hashlib.sha256((staging/'optimized'/(key+'.jpg')).read_bytes()).hexdigest()}
                report['images'].append({'id':key,'dimensions':list(size),'sha256':sha})
            folder='imports/'+digest.hexdigest()[:20]
            # Validate the candidate calendar with already decoded files before apply.
            candidate_root=Path(temporary)/'candidate'
            candidate_media=candidate_root/'assets/avatars'
            shutil.copytree(staging/'optimized',candidate_media)
            candidate_config=dict(config,assets={key:f'assets/avatars/{key}.jpg' for key in ids})
            candidate_manifest=candidate_media/'manifest.json'
            candidate_manifest.write_text(json.dumps(candidate_config),encoding='utf-8')
            AvatarCalendar(candidate_manifest,candidate_root)
            destination=manifest.parent/folder
            report['bundle']=folder
            if apply:
                if destination.parent.is_symlink(): raise ValueError('Symlink avatar import directory')
                destination.parent.mkdir(parents=True,exist_ok=True)
                if not destination.exists():
                    pending=Path(tempfile.mkdtemp(prefix='.avatar-import-',dir=destination.parent))
                    try:
                        shutil.copytree(staging,pending,dirs_exist_ok=True)
                        os.replace(pending,destination)
                    finally:
                        if pending.exists(): shutil.rmtree(pending)
                # Repeated execution verifies the immutable bundle before referencing it.
                for key in ids:
                    original=destination/'originals'/metadata[key]['original']
                    if any(p.is_symlink() for p in (destination,destination/'originals',destination/'optimized',original)):
                        raise ValueError('Symlink avatar bundle')
                    if hashlib.sha256(original.read_bytes()).hexdigest()!=metadata[key]['original_sha256']:
                        raise ValueError('Existing avatar bundle was modified')
                    optimized=destination/'optimized'/(key+'.jpg')
                    if optimized.is_symlink() or hashlib.sha256(optimized.read_bytes()).hexdigest()!=metadata[key]['optimized_sha256']:
                        raise ValueError('Existing optimized avatar was modified')
                    validate_image(optimized)
                prefix='assets/avatars'
                config['assets']={key:f'{prefix}/{folder}/optimized/{key}.jpg' for key in config['assets']}
                config['image_metadata']=metadata
                # Write manifest last and atomically: incomplete imports are never selected.
                fd,temporary_manifest=tempfile.mkstemp(prefix='.manifest-',dir=manifest.parent)
                try:
                    with os.fdopen(fd,'w',encoding='utf-8') as output:
                        json.dump(config,output,ensure_ascii=False,indent=2)
                        output.write('\n')
                        output.flush()
                        os.fsync(output.fileno())
                    os.replace(temporary_manifest,manifest)
                finally:
                    if Path(temporary_manifest).exists(): Path(temporary_manifest).unlink()
    return report


def main():
    import argparse
    import zipfile
    parser=argparse.ArgumentParser(description='Offline avatar validation/import; never calls Telegram')
    parser.add_argument('--archive',type=Path,required=True)
    parser.add_argument('--manifest',type=Path,default=MANIFEST)
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run',action='store_true')
    mode.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    try: report=import_assets(args.archive,args.manifest,apply=args.apply)
    except (OSError,ValueError,KeyError,TypeError,zipfile.BadZipFile) as exc: parser.exit(1,f'Avatar import failed: {type(exc).__name__}: {exc}\n')
    print(json.dumps(report,ensure_ascii=False,indent=2))


if __name__=='__main__': main()
