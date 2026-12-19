import asyncio
import httpx
import json
import logging
import os
from types import SimpleNamespace
from pathlib import Path
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeAllChatAdministrators, URLInputFile, FSInputFile
from aiogram.enums import ParseMode, ChatMemberStatus
from azella_core.core import CATEGORIES, LABELS, card, parse_entry
from azella.catalog_audit import audit as full_catalog_audit
from azella.avatars import AvatarCalendar, AvatarManager
from azella.storage import Storage
from azella.intake import parse_media, parse_book, parse_place, topic_for
from azella.guardrails import RateLimiter, safe_urls, needs_review
from azella_core.catalog import normalize, safe_enrich, edited_payload, encoded
from azella.media import send_card, MediaError
from azella.cleanup import CleanupManager, TrackingMiddleware, classified
from azella.command_menu import help_view, register_commands, PUBLIC_COMMANDS
from azella.navigation import Navigator
from azella.monitoring import parse_topic, source_fields
from azella.scheduler import parse_when, run_due
from azella.runtime import process_lock, supervise, PrivateLogFilter
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramUnauthorizedError
from aiogram.utils.token import TokenValidationError
from azella.settings import DEFAULTS, valid_setting
from aiogram.filters import StateFilter
from html import escape
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

load_dotenv(Path.cwd() / '.env')
TOKEN = os.getenv('BOT_TOKEN','')
ADMINS = {int(x) for x in os.getenv('ADMIN_IDS','').split(',') if x.strip().isdigit()}
OWNER_ID = int(os.getenv('OWNER_ID','0')) if os.getenv('OWNER_ID','').strip().isdigit() else None
if OWNER_ID:
    ADMINS.add(OWNER_ID)
PATH = os.getenv('DATABASE_PATH','data/azella.sqlite3')
from azella.group_workspaces import ScopedStorage,Workspaces,CURRENT,CleanupProxy,WorkspaceMiddleware
root_store = Storage(PATH)
store = ScopedStorage(root_store)
group_workspaces = None
navigator = Navigator(store)
dp = Dispatcher()
avatar_manager = None
cleanup_manager = None
CLEANUP_ADMINS = {int(x) for x in os.getenv('CLEANUP_ADMIN_IDS','').split(',') if x.strip().isdigit()}
class CommandCleanupMiddleware(BaseMiddleware):
    """Keep original user commands; outgoing responses are classified separately."""
    async def __call__(self, handler, event, data):
        return await handler(event, data)


dp.message.outer_middleware(CommandCleanupMiddleware())

limiter = RateLimiter(limit=5,window=60)
AUTO_DELETE = False  # Deliberately disabled until publication, audit and restore are tested.


TARGET_CHAT_ID = int(os.getenv('TARGET_CHAT_ID','0') or '0')
TOPICS = {int(v): k for k, v in [('place',os.getenv('TOPIC_PLACE')),('book',os.getenv('TOPIC_BOOK')),('media',os.getenv('TOPIC_MOVIE'))] if v and v.lstrip('-').isdigit()}
def context_target():
    value=CURRENT.get()
    return value['chat'] if value else TARGET_CHAT_ID

def context_topics():
    value=CURRENT.get()
    return value['topics'] if value else TOPICS

# Safe default: submissions are queued; no deletion and no automatic publication.


async def is_admin(user_id, bot=None, chat_id=None):
    from azella.platform_access import enabled as private_enabled, AccessEngine
    if private_enabled():
        root=getattr(store,'root',store)
        admission=await asyncio.to_thread(AccessEngine(root.path,OWNER_ID).authorize,user_id,'access',group_id=chat_id if chat_id and chat_id<0 else None,minimum='Admin')
        if not admission.allowed:return False
        if chat_id and chat_id<0 and bot is not None:
            try:
                member=await bot.get_chat_member(chat_id,user_id)
                return member.status in (ChatMemberStatus.CREATOR,ChatMemberStatus.ADMINISTRATOR)
            except Exception:return False
        return True
    # Legacy ADMIN_IDS keep their global admin meaning in private chats. Inside
    # the configured group, also verify Telegram's current admin status before
    # allowing a group-scoped admin operation.
    allowed = user_id in ADMINS or (OWNER_ID and user_id==OWNER_ID)
    from azella.permissions import PermissionService
    scope = context_target() if chat_id is None or chat_id > 0 else chat_id
    if not allowed:
        try:
            allowed = await asyncio.to_thread(PermissionService(store.path,OWNER_ID,ADMINS).allows,user_id,scope,'catalog')
        except Exception:
            allowed = False
    if chat_id == context_target() and context_target() < 0 and bot is not None:
        try:
            member = await bot.get_chat_member(chat_id, user_id)
            return member.status in (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR)
        except Exception:
            return False
    if allowed:
        return True
    if bot is None or chat_id != context_target() or not context_target():
        return False
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR)
    except Exception:
        return False

async def is_owner(user_id):
    # Ownership is always an explicit numeric Telegram ID, never a username/message claim.
    return bool(OWNER_ID and user_id == OWNER_ID)

async def is_moderator(user_id,bot=None,chat_id=None):
    from azella.platform_access import enabled as private_enabled, AccessEngine
    if private_enabled():
        root=getattr(store,'root',store)
        return (await asyncio.to_thread(AccessEngine(root.path,OWNER_ID).authorize,user_id,'access',group_id=chat_id if chat_id and chat_id<0 else None,minimum='Moderator')).allowed
    if await is_admin(user_id,bot,chat_id):return True
    from azella.permissions import PermissionService
    try:return await asyncio.to_thread(PermissionService(store.path,OWNER_ID,ADMINS).allows,user_id,context_target(),'moderate')
    except Exception:return False

class AddFlow(StatesGroup):
    category = State()
    entry = State()
    review = State()

class EditFlow(StatesGroup):
    text = State()

class AdminEditFlow(StatesGroup):
    text = State()

class CatalogEditFlow(StatesGroup):
    text = State()

def keyboard(prefix, categories=True, recipes=False):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label,callback_data=f'{prefix}:{key}')] for key,label in CATEGORIES.items() if key != 'recipe' or recipes])

def actions(item_id, category):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='🎲 Ещё',callback_data=f'random:{category}')],
        [InlineKeyboardButton(text='❤️ Избранное',callback_data=f'fav:{item_id}'), InlineKeyboardButton(text='✅ Готово',callback_data=f'done:{item_id}')],
        [InlineKeyboardButton(text='🚫 Не предлагать',callback_data=f'skip:{item_id}')]
    ])

async def show_item(message, item, buttons=None, *, message_type='search_result', submission_id=None, change_id=None):
    payload = json.loads(item['payload'])
    return await send_card(message.answer, message.answer_photo, 'movie' if item['category']=='anime' else item['category'], payload,
                           viewing=True, reply_markup=buttons, message_type=message_type, submission_id=submission_id, change_id=change_id)

async def active_topics():
    value=CURRENT.get()
    if value:return value['topics']
    from azella.workspace_config import record
    group=await asyncio.to_thread(record,root_store.path,'group',TARGET_CHAT_ID) if TARGET_CHAT_ID else None
    if group and group['revision']:return {v:k for k,v in group['document'].get('topics',{}).items()}
    configured = await store.topic_bindings()
    return configured or TOPICS

def category_scope(m):
    if m.chat.type == 'private': return None
    if m.chat.id != context_target(): return 'forbidden'
    return topic_for(m, context_topics())

def menu_markup(scope=None):
    entries = [('🔎 Поиск','menu:search'),('🎲 Рандом','menu:random'),('❤️ Избранное','menu:favorites'),('📋 Мои списки','menu:mylist'),('🎲 Чем заняться?','chance:activity'),('🤔 Да / нет / возможно','chance:decision')]
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t,callback_data=c) for t,c in entries[i:i+2]] for i in range(0,len(entries),2)])


def random_markup(scope=None, *, recipes=False):
    labels = dict(CATEGORIES, anime='🎌 Аниме')
    kinds = [scope] if scope in ('place','book','recipe') else ['movie','series','anime'] if scope == 'media' else list(labels)
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=labels[k], callback_data='random:'+k)]
        for k in kinds if k != 'recipe' or recipes
    ])

@dp.callback_query(F.data.startswith('menu:'))
async def menu_callback(c:CallbackQuery):
    action = c.data.partition(':')[2]
    if c.message.chat.type != 'private' and c.message.chat.id != context_target():
        return await c.answer('Нет доступа',show_alert=True)
    await c.answer()
    if action == 'random':
        scope = category_scope(c.message)
        recipes = c.message.chat.type=='private' or await store.setting('recipes_enabled','false')=='true'
        return await classified(c.message.answer('Что предложить?',reply_markup=random_markup(scope,recipes=recipes)), 'protected')
    if action == 'search':
        scope=category_scope(c.message)
        if scope == 'forbidden': return
        if scope in ('place','book','recipe'): categories={scope}
        elif scope=='media': categories={'movie','series'}
        else:
            categories={'movie','series','book','place'}
            if c.message.chat.type=='private' or await store.setting('recipes_enabled','false')=='true':categories.add('recipe')
        if c.message.chat.type!='private' and scope=='recipe' and await store.setting('recipes_enabled','false')!='true':
            return await classified(c.message.edit_text('Поиск рецептов в этой группе выключен. Обратись к администратору.',parse_mode=None),'protected')
        if c.message.chat.type=='private':
            from azella.companion_storage import CompanionStore
            await asyncio.to_thread(CompanionStore(store.path).set_input,c.from_user.id,c.message.chat.id,'search')
        else:
            from azella.recipe_ui import input_state
            await asyncio.to_thread(input_state,store.path,c.from_user.id,c.message.chat.id,'catalog_search:'+str(c.message.message_thread_id or 0))
        return await classified(c.message.edit_text('🔎 Напиши запрос обычным сообщением. Для отмены отправь /cancel.',
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='Отмена',callback_data='menu:cancel_search')]]),parse_mode=None),'protected')
    if action == 'cancel_search':
        from azella.recipe_ui import input_state
        await asyncio.to_thread(input_state,store.path,c.from_user.id,c.message.chat.id,None,True)
        if c.message.chat.type=='private':
            from azella.companion_storage import CompanionStore
            await asyncio.to_thread(CompanionStore(store.path).input,c.from_user.id,c.message.chat.id,True)
        return await c.message.edit_text('Поиск отменён.',parse_mode=None)
    if action in ('favorites','mylist'):
        rows = await store.list_user('favorites' if action=='favorites' else 'statuses', c.from_user.id)
        if not rows:
            return await classified(c.message.answer('Пока пусто. Сохраняй карточки кнопкой ❤️ или отмечай их просмотренными.'), 'protected')
        proxy = c.message.model_copy(update={'from_user':c.from_user}).as_(c.bot)
        scope = category_scope(c.message)
        categories = {scope} if scope in ('place','book','recipe') else {'movie','series'} if scope=='media' else {'movie','series','book','place'}
        if scope is None and (c.message.chat.type=='private' or await store.setting('recipes_enabled','false')=='true'):
            categories.add('recipe')
        return await navigator.create(proxy, '', categories, item_ids={row['id'] for row in rows})
    return await classified(c.message.answer('Открой меню кнопкой /menu.'), 'protected')

async def cleanup_authorized(user_id, bot, chat_id, *, change=False):
    configured = user_id in ADMINS or await is_owner(user_id)
    allowed = configured or ((not change or user_id in CLEANUP_ADMINS) and await is_admin(user_id,bot,chat_id))
    if not allowed:
        return False
    if chat_id == context_target() and context_target() < 0 and bot is not None:
        try:
            member=await bot.get_chat_member(chat_id,user_id)
            return member.status in (ChatMemberStatus.CREATOR,ChatMemberStatus.ADMINISTRATOR)
        except Exception:
            return False
    return True


@dp.message(Command('cleanup','clean','cleanup_status','cleanup_preview','cleanup_now','cleanup_manual','cleanup_on','cleanup_off','cleanup_settings'))
async def cleanup_command(m: Message):
    if not m.from_user or not await cleanup_authorized(m.from_user.id,m.bot,m.chat.id):
        return
    if cleanup_manager is None:
        return await classified(m.answer('Очистка ещё не настроена.'),'diagnostic_message')
    args=(m.text or '').split()
    command=args[0].split('@')[0]
    mutates=command in ('/clean','/cleanup_now','/cleanup_manual','/cleanup_on','/cleanup_off') or (command=='/cleanup_settings' and len(args)>1)
    if mutates and not await cleanup_authorized(m.from_user.id,m.bot,m.chat.id,change=True):
        return await classified(m.answer('Доступно владельцу или явно уполномоченному администратору.'),'diagnostic_message')
    if command=='/cleanup_on':
        if not await is_owner(m.from_user.id):
            return await classified(m.answer('Включение удаления доступно только владельцу.'),'diagnostic_message')
        await cleanup_manager.mode(True,m.from_user.id)
        result=await cleanup_manager.clean_with_retries(m.bot,trigger='manual_on')
        from azella.cleanup_ui import result_text
        return await classified(m.answer('Автоочистка включена. Выполнена немедленная проверка просроченных временных сообщений.\n\n'+result_text(result)),'command_confirmation')
    if command=='/cleanup_off':
        await cleanup_manager.mode(False,m.from_user.id)
        return await classified(m.answer('Удаление выключено; действует dry-run.'),'command_confirmation')
    if command=='/cleanup_settings':
        if len(args)==3:
            try: await cleanup_manager.configure(args[1],args[2])
            except ValueError: return await classified(m.answer('Неверная настройка. TTL: 1–47 часов; настройки режима — /cleanup_on и /cleanup_off.'),'diagnostic_message')
        settings=await cleanup_manager.settings()
        return await classified(m.answer('Очистка: 04:30 Europe/Riga\n'+'\n'.join(f'{k}={v}' for k,v in settings.items())),'diagnostic_message')
    if command=='/cleanup_status':
        from azella.cleanup_ui import send_status
        return await send_status(_sys.modules[__name__],m)
    if command=='/cleanup':
        # Safe entry point: show status/preview controls; do not imply deletion.
        from azella.cleanup_ui import send_status
        return await send_status(_sys.modules[__name__],m)
    if command=='/cleanup_preview':
        rows=await cleanup_manager.preview(m.bot)
        return await classified(m.answer(f'Кандидатов: {len(rows)}. Без удаления.\n'+'\n'.join(f"{r['message_type']} — сообщение {r['message_id']}, тема {r['topic_id']}" for r in rows[:20])),'diagnostic_message')
    from azella.cleanup_ui import send_manual_preview
    return await send_manual_preview(_sys.modules[__name__],m,m.from_user.id)


@dp.callback_query(F.data.startswith('cleanup_manual_confirm:') | F.data.startswith('cleanup_manual_cancel:'))
async def cleanup_manual_confirm(c: CallbackQuery):
    if not c.message or not await cleanup_authorized(c.from_user.id,c.bot,c.message.chat.id,change=True):
        return await c.answer('Нет доступа',show_alert=True)
    if cleanup_manager is None:
        return await c.answer('Очистка недоступна',show_alert=True)
    token=c.data.partition(':')[2]
    if c.data.startswith('cleanup_manual_cancel:'):
        from azella import cleanup_storage as ledger
        from azella.cleanup import stamp,utc
        ids=await asyncio.to_thread(ledger.consume_confirmation,store.path,token,
            c.from_user.id,cleanup_manager.chat_id,stamp(utc()),manual=True)
        if ids is None:
            return await c.answer('Подтверждение устарело или принадлежит другому пользователю',show_alert=True)
        await c.answer('Очистка отменена')
        return await c.message.edit_reply_markup(reply_markup=None)
    # Answer before deletion; a batch can outlive Telegram's callback deadline.
    await c.answer('Выполняю ручную очистку')
    result=await cleanup_manager.confirm(c.bot,token,c.from_user.id,manual=True)
    from azella.cleanup_ui import result_text
    if result.get('status')!='invalid_confirmation':
        await c.message.edit_reply_markup(reply_markup=None)
    await classified(c.message.answer(result_text(result)),'diagnostic_message')


@dp.callback_query(F.data.startswith('cleanup_confirm:'))
async def cleanup_confirm(c: CallbackQuery):
    if not c.message or not await cleanup_authorized(c.from_user.id,c.bot,c.message.chat.id,change=True):
        return await c.answer('Нет доступа',show_alert=True)
    if cleanup_manager is None:
        return await c.answer('Очистка недоступна',show_alert=True)
    await c.answer('Выполняю проверку')
    result=await cleanup_manager.confirm(c.bot,c.data.partition(':')[2],c.from_user.id)
    from azella.cleanup_ui import result_text
    await classified(c.message.answer(result_text(result)),'diagnostic_message')


class PinProtectionMiddleware(BaseMiddleware):
    async def __call__(self,handler,event,data):
        if isinstance(event,Message) and event.chat.id==context_target() and event.pinned_message and cleanup_manager:
            await cleanup_manager.protect(event.chat.id,event.pinned_message.message_id,'pin_service_update')
        return await handler(event,data)


@dp.message(Command('catalog_changes'))
async def catalog_changes_cmd(m: Message):
    if not m.from_user or not await is_admin(m.from_user.id, m.bot, m.chat.id):
        return
    changes = await store.catalog_changes()
    if not changes:
        return await classified(m.answer('Изменений на проверке нет.'), 'moderation_notice')
    for change in changes:
        buttons = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text='✅ Принять в каталог', callback_data=f'catalog_change:approve:{change["id"]}'),
            InlineKeyboardButton(text='❌ Отклонить', callback_data=f'catalog_change:reject:{change["id"]}')]])
        await classified(m.answer(f'Изменение #{change["id"]}. ' + ('Нужен ручной ввод: /catalog_edit ' + str(change['item_id']) if change['reason'].startswith('ambiguous_source_edit') and change['item_id'] else 'Изменение источника или конфликт метаданных.')), 'moderation_notice')
        await classified(m.answer('Текущие данные:'), 'moderation_notice')
        await show_item(m, {'id': change['id'], 'category': change['base_category'], 'payload': change['base_payload']})
        await classified(m.answer('Предложенные данные:'), 'moderation_notice')
        await show_item(m, {'id': change['id'], 'category': change['category'], 'payload': change['payload']}, buttons, message_type='moderation_notice', change_id=change['id'])


@dp.callback_query(F.data.startswith('catalog_change:'))
async def catalog_change_callback(c: CallbackQuery):
    if not c.message or not await is_admin(c.from_user.id, c.bot, c.message.chat.id):
        return await c.answer('Нет доступа', show_alert=True)
    try:
        _, action, ident = c.data.split(':')
        if action not in ('approve', 'reject'):
            raise ValueError()
        result = await store.decide_catalog_change(int(ident), action == 'approve', c.from_user.id)
    except (ValueError, TypeError):
        return await c.answer('Неверный номер изменения', show_alert=True)
    labels = {'approved': 'Каталог обновлён. Сообщения Telegram не изменялись.',
              'rejected': 'Изменение отклонено.', 'stale': 'Карточка уже изменилась: требуется новая проверка.',
              'duplicate': 'Дубликат: изменение не применено.', 'busy': 'Публикация ещё обрабатывается.',
              'processed': 'Изменение уже обработано.', 'ambiguous': 'Нужен ручной ввод полей через /catalog_edit или /editrequest.'}
    await c.answer(labels[result], show_alert=True)


@dp.message(Command('catalog_edit'))
async def catalog_edit_cmd(m: Message, state: FSMContext):
    if not m.from_user or not await is_admin(m.from_user.id, m.bot, m.chat.id):
        return
    parts = (m.text or '').split()
    if len(parts) not in (2, 3) or not parts[1].isdigit() or (len(parts) == 3 and parts[2] not in CATEGORIES):
        return await classified(m.answer('Формат: /catalog_edit ITEM_ID [place|book|movie|series]'), 'protected')
    row = await store.get(int(parts[1]))
    if not row:
        return await classified(m.answer('Карточка не найдена.'), 'protected')
    await state.set_state(CatalogEditFlow.text)
    await state.update_data(catalog_item_id=row['id'], catalog_category=parts[2] if len(parts) == 3 else row['category'])
    await classified(m.answer('Пришли название на первой строке, затем поля «Автор:», «Год:», «Описание:» и т. д. Можно приложить фото. /cancel — отменить. Изменения потребуют одобрения.'), 'protected')


@dp.message(CatalogEditFlow.text, F.text.regexp(r'^(?!/)') | F.caption.regexp(r'^(?!/)'))
async def catalog_edit_finish(m: Message, state: FSMContext):
    if not m.from_user or not await is_admin(m.from_user.id, m.bot, m.chat.id):
        await state.clear()
        return
    data = await state.get_data()
    row = await store.get(data['catalog_item_id'])
    if not row:
        await state.clear()
        return await classified(m.answer('Карточка не найдена.'), 'command_confirmation')
    raw = m.text or m.caption or ''
    if raw.startswith('/') or not safe_urls(raw):
        return await classified(m.answer('Неверный формат. /cancel — отменить.'), 'command_confirmation')
    fields = parse_entry(raw)
    if m.photo:
        fields['file_id'] = m.photo[-1].file_id
    proposed = edited_payload(data['catalog_category'], fields, json.loads(row['payload']))
    ident = await store.queue_catalog_change(dict(row, item_id=row['id'], submission_id=None), data['catalog_category'], proposed, 'administrator_edit')
    await state.clear()
    await classified(m.answer(f'Изменение #{ident} готово для /catalog_changes.' if ident else 'Такое изменение уже ожидает проверки.'), 'command_confirmation', change_id=ident)


@dp.message(Command('catalog_enrich'))
async def catalog_enrich_cmd(m: Message):
    if not m.from_user or not await is_admin(m.from_user.id, m.bot, m.chat.id):
        return
    parts = (m.text or '').split()
    if len(parts) != 2 or not parts[1].isdigit():
        return await classified(m.answer('Формат: /catalog_enrich ITEM_ID'), 'protected')
    row = await store.get(int(parts[1]))
    if not row:
        return await classified(m.answer('Карточка не найдена.'), 'protected')
    original = normalize(row['category'], json.loads(row['payload']), row['title'])
    result = await safe_enrich(row['category'], original)
    proposed = normalize(row['category'], result.payload | result.suggestions)
    if proposed == original:
        return await classified(m.answer('Новых подтверждённых данных нет. ' + result.note), 'protected')
    ident = await store.queue_catalog_change(dict(row, item_id=row['id'], submission_id=None), row['category'], proposed, 'provider_review:' + result.note)
    await classified(m.answer(f'Предложение #{ident} готово для /catalog_changes.' if ident else 'Предложение уже проверялось или карточка изменилась.'), 'protected')


@dp.message(Command('avatars','avatar_list','avatar_test','avatar_preview', 'avatar_status', 'avatar_set', 'avatar_auto'))
async def avatar_command(m: Message):
    if not m.from_user or not await is_admin(m.from_user.id, m.bot, m.chat.id):
        return
    if avatar_manager is None:
        return await classified(m.answer('Аватары недоступны: проверьте manifest.json и журнал ошибок.'), 'temporary_response')
    args = (m.text or '').split()
    command = args[0].split('@')[0]
    try:
        if command=='/avatar_test':
            return await classified(m.answer(await avatar_manager.diagnose(m.bot)), 'diagnostic_message')
        if command=='/avatar_list':
            return await classified(m.answer('\n'.join(f'{key} — {avatar_manager.calendar.describe(key)[0]}' for key in avatar_manager.calendar.assets)), 'temporary_response')
        if command == '/avatar_status':
            return await classified(m.answer(await avatar_manager.status()), 'temporary_response')
        if command=='/avatars' or (command in {'/avatar_preview','/avatar_set'} and len(args)==1):
            return await avatar_manager.open_gallery(m)
        if command == '/avatar_preview':
            name = args[1] if len(args) == 2 else (await avatar_manager.selection())[0]
            if len(args) > 2 or name not in avatar_manager.calendar.assets:
                raise ValueError('Unknown avatar')
            return await classified(m.answer_photo(FSInputFile(avatar_manager.calendar.assets[name]), caption=f'Аватар: {name}. Предпросмотр.'), 'temporary_response')
        if command == '/avatar_set':
            if len(args) != 2 or args[1] not in avatar_manager.calendar.assets:
                raise ValueError('Unknown avatar')
            return await avatar_manager.open_gallery(m,args[1])
        else:
            if len(args) != 1:
                raise ValueError('Unexpected arguments')
            name, reason = await avatar_manager.reconcile(m.bot, manual='', actor_id=m.from_user.id,
                                                        target=None if await is_owner(m.from_user.id) else 'group')
        await classified(m.answer(f'Выбран аватар: {name} ({reason}). /avatar_status — результат обновления группы.'), 'temporary_response')
    except ValueError:
        await classified(m.answer('Формат: /avatar_preview [ID], /avatar_status, /avatar_set ID, /avatar_auto.\nID: ' + ', '.join(avatar_manager.calendar.assets)), 'temporary_response')
    except Exception as exc:
        await avatar_manager.error('command', exc)
        await classified(m.answer('Не удалось выполнить команду аватара. /avatar_status — последняя ошибка.'), 'temporary_response')


@dp.callback_query(F.data.startswith('av:'))
async def avatar_gallery_callback(c:CallbackQuery):
    if not c.message or not await is_admin(c.from_user.id,c.bot,c.message.chat.id):
        return await c.answer('Требуются права администратора',show_alert=True)
    if avatar_manager is None: return await c.answer('Аватары недоступны',show_alert=True)
    try:
        await avatar_manager.gallery_callback(c,owner=await is_owner(c.from_user.id))
    except Exception as exc:
        await avatar_manager.error('gallery',exc)
        await c.answer('Не удалось обновить галерею. Откройте /avatars заново.',show_alert=True)


@dp.message(Command('menu'))
async def menu(m:Message):
    if category_scope(m) == 'forbidden': return
    if m.chat.type=='private':
        from azella.companion_ui import home
        return await home(_sys.modules[__name__],m)
    from azella.workspace_menu import render as workspace_markup
    configured_markup=await workspace_markup(_sys.modules[__name__],m)
    topic=m.message_thread_id
    previous=await cleanup_manager.latest_menu(m.chat.id,topic) if cleanup_manager else None
    if previous:
        try:
            return await classified(m.bot.edit_message_text('🌸 Меню Azella',chat_id=m.chat.id,message_id=previous,
                reply_markup=configured_markup or menu_markup(category_scope(m))), 'menu')
        except TelegramBadRequest as exc:
            if 'message is not modified' in str(exc).lower(): return None
    await classified(m.answer('🌸 Меню Azella',reply_markup=configured_markup or menu_markup(category_scope(m))), 'menu')

@dp.message(CommandStart())
async def start(m:Message,state:FSMContext=None):
    if state:await state.clear()
    if m.chat.type=='private' and (m.text or '').partition(' ')[2].strip()=='stickers':
        return await open_sticker_menu(m)  # noqa: F821 - installed by azella.sticker_ui at startup
    if m.chat.type=='private':
        from azella.companion_ui import home
        return await home(_sys.modules[__name__],m,welcome=True)
    await menu(m)

@dp.message(Command('help'))
async def help_cmd(m:Message):
    if category_scope(m) == 'forbidden': return
    text, markup = help_view()
    await classified(m.answer(text,reply_markup=markup), 'temporary_response')

@dp.callback_query(F.data.startswith('help:'))
async def help_callback(c:CallbackQuery):
    if category_scope(c.message) == 'forbidden':
        return await c.answer('Недоступно в этой теме',show_alert=True)
    section=c.data.partition(':')[2]
    if section=='menu' and c.message.chat.type=='private':
        from azella.companion_ui import home
        await c.answer()
        return await home(_sys.modules[__name__],c.message,actor=c.from_user.id,edit=True)
    if section=='menu':
        text,markup='🌸 Меню Azella',menu_markup(category_scope(c.message))
    else:
        try: text,markup=help_view(section)
        except ValueError: return await c.answer('Раздел не найден',show_alert=True)
    await c.answer()
    try:
        await classified(c.message.edit_text(text,reply_markup=markup),'temporary_response')
    except TelegramBadRequest:
        await classified(c.message.answer(text,reply_markup=markup), 'temporary_response')

@dp.message(Command('random'))
async def random_cmd(m:Message):
    scope = category_scope(m)
    if scope == 'forbidden': return
    kb=random_markup(scope,recipes=m.chat.type=='private' or await store.setting('recipes_enabled','false')=='true')
    await classified(m.answer('Что предложить?',reply_markup=kb), 'random_result')

@dp.callback_query(F.data.startswith('random:'))
async def random_pick(c:CallbackQuery):
    category=c.data.split(':')[1]
    if category=='recipe' and c.message.chat.type!='private' and await store.setting('recipes_enabled','false')!='true':return await c.answer('Рецепты выключены',show_alert=True)
    scope = category_scope(c.message)
    if scope == 'forbidden' or (scope in ('place','book','recipe') and category != scope) or (scope == 'media' and category not in ('movie','series','anime')):
        return await c.answer('Недоступно в этой теме',show_alert=True)
    if category not in set(CATEGORIES)|{'anime'}: return await c.answer('Неверная категория',show_alert=True)
    if not limiter.allow(('random',c.from_user.id)):
        return await c.answer('Слишком много запросов. Попробуй чуть позже.',show_alert=True)
    item=await store.random(c.from_user.id,category)
    await c.answer()
    if not item: return await classified(c.message.answer('В этой категории нет новых рекомендаций. Добавь записи или обратись к администратору.'), 'random_result')
    await show_item(c.message,item,actions(item['id'],category),message_type='random_result')


async def roll_chance(message, actor, mode):
    from azella.random_tools import dice_result,load_activities,ACTIVITY_OPTIONS
    import secrets
    if category_scope(message)=='forbidden':return
    if not limiter.allow(('chance',actor)):
        return await classified(message.answer('Дай кубику немного отдохнуть. Попробуй позже.'),'random_result')
    sent = await classified(message.answer_dice(emoji='🎲'), 'random_result')
    value = sent.dice.value
    from azella import modules
    custom=await asyncio.to_thread(modules.setting,'activities',getattr(store,'path',None))
    legacy=await store.setting('activities_json','')
    raw=legacy or (json.dumps([custom.splitlines()[i:i+2] for i in range(0,12,2)]) if custom else '')
    options=load_activities(raw) if mode=='activity' else ACTIVITY_OPTIONS
    defaults=options==ACTIVITY_OPTIONS
    await asyncio.sleep(3)
    buttons = [[InlineKeyboardButton(text='🎲 Ещё раз',callback_data='chance:'+mode)]]
    if mode=='activity' and defaults and value==3 and category_scope(message) in (None,'recipe'):
        buttons.append([InlineKeyboardButton(text='🍳 Выбрать рецепт',callback_data='random:recipe')])
    if mode=='activity' and defaults and value==6 and category_scope(message) not in ('place','book','recipe'):
        buttons.append([InlineKeyboardButton(text='🎬 Выбрать фильм',callback_data='random:movie'),InlineKeyboardButton(text='📺 Выбрать сериал',callback_data='random:series')])
    if mode=='activity' and defaults and value==4 and category_scope(message) in (None,'book'):
        buttons.append([InlineKeyboardButton(text='📖 Выбрать книгу',callback_data='random:book')])
    await classified(message.answer(dice_result(value,mode,secrets.randbelow(2),options),reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),parse_mode=None), 'random_result')


@dp.message(Command('ideas'))
async def ideas_command(m:Message):
    if category_scope(m)=='forbidden':return
    if not m.from_user or not await is_admin(m.from_user.id,m.bot,m.chat.id):return
    from azella.random_tools import load_activities,replace_activity
    args=(m.text or '').split(maxsplit=2)
    if len(args)>1:
        if not await is_owner(m.from_user.id):
            return await classified(m.answer('Изменять общий список может владелец.',parse_mode=None),'diagnostic_message')
        if args[1]=='reset' and len(args)==2:
            await store.set_setting('activities_json','')
        elif len(args)==3 and args[1].isascii() and args[1].isdecimal():
            try:value=replace_activity(await store.setting('activities_json',''),int(args[1]),args[2])
            except ValueError as exc:return await classified(m.answer(str(exc),parse_mode=None),'diagnostic_message')
            await store.set_setting('activities_json',value)
        else:return await classified(m.answer('Формат: /ideas НОМЕР ТЕКСТ или /ideas reset',parse_mode=None),'diagnostic_message')
    rows=load_activities(await store.setting('activities_json',''))
    text='Занятия для /do:\n'+'\n'.join(f'{i}. {v}' for i,v in enumerate([v for pair in rows for v in pair],1))
    return await classified(m.answer(text+'\n\nИзменить: /ideas 1 Полежать и отдохнуть\nСбросить: /ideas reset',parse_mode=None),'diagnostic_message')


@dp.message(Command('dice','decide','do','yesno'))
async def chance_command(m:Message):
    if not m.from_user:return
    mode='decision' if (m.text or '').split()[0].split('@')[0]in ('/decide','/yesno') else 'activity'
    await roll_chance(m,m.from_user.id,mode)


@dp.callback_query(F.data.startswith('chance:'))
async def chance_callback(c:CallbackQuery):
    mode=c.data.partition(':')[2]
    if not c.message or category_scope(c.message)=='forbidden' or mode not in ('activity','decision'):
        return await c.answer('Недоступно',show_alert=True)
    await c.answer()
    await roll_chance(c.message,c.from_user.id,mode)

@dp.callback_query(F.data.startswith(('fav:','done:','skip:')))
async def personal(c:CallbackQuery):
    action, raw=c.data.split(':',1)
    if not c.message or not raw.isascii() or not raw.isdecimal() or len(raw)>18:
        return await c.answer('Запись не найдена',show_alert=True)
    item = await store.get(int(raw))
    if not item: return await c.answer('Запись не найдена',show_alert=True)
    scope = category_scope(c.message)
    if scope == 'forbidden' or (scope in ('place','book','recipe') and item['category'] != scope) or (scope == 'media' and item['category'] not in ('movie','series')):
        return await c.answer('Недоступно в этой теме',show_alert=True)
    if action=='fav': await store.favorite(c.from_user.id,int(raw))
    else: await store.status(c.from_user.id,int(raw),'done' if action=='done' else 'skip')
    await c.answer('Сохранено ✓')

@dp.message(Command('mylibrary'))
async def mylibrary_command(m:Message):
    if m.chat.type!='private':
        await m.answer('Личная библиотека доступна в личном чате с Azella.')
        return
    from azella.personal_libraries import PersonalLibrary
    import html
    root=getattr(store,'root',store)
    query=(m.text or '').partition(' ')[2]
    result=await asyncio.to_thread(PersonalLibrary(root.path,m.from_user.id).list,query)
    lines=[html.escape(r['title'])+(' · '+html.escape(str(r['payload']['year'])) if r['payload'].get('year') else '') for r in result['rows'][:20]]
    await m.answer('Твоя личная библиотека:\n'+('\n'.join(lines) if lines else 'Пока нет записей. Добавь их в разделе «Личная библиотека» Studio.'),parse_mode='HTML')


@dp.message(Command('search','s'))
async def search(m:Message):
    if not m.from_user: return
    if not limiter.allow(('search',m.from_user.id)):
        return await classified(m.answer('Слишком много запросов. Попробуй позже.'),'search_result')
    parts=(m.text or '').split(maxsplit=1)
    query=parts[1].strip() if len(parts)>1 else ''
    scope=category_scope(m)
    if scope == 'forbidden': return
    categories={scope} if scope in ('place','book','recipe') else {'movie','series'} if scope=='media' else {'movie','series','book','place'}
    recipes_enabled=await store.setting('recipes_enabled','false')=='true'
    if (m.chat.type=='private' or recipes_enabled) and scope is None:categories.add('recipe')
    if m.chat.type!='private' and 'recipe' in categories and not recipes_enabled:
        return await classified(m.answer('Поиск рецептов в этой группе выключен. Открой /recipes в личном чате или попроси администратора включить доступ.'),'search_result')
    if not query:
        if m.chat.type=='private':
            from azella.companion_storage import CompanionStore
            await asyncio.to_thread(CompanionStore(store.path).set_input,m.from_user.id,m.chat.id,'search')
        else:
            from azella.recipe_ui import input_state
            await asyncio.to_thread(input_state,store.path,m.from_user.id,m.chat.id,'catalog_search:'+str(m.message_thread_id or 0))
        from aiogram.types import ForceReply
        return await classified(m.reply('🔎 Что ищем? Напиши название или поисковую фразу в ответ на это сообщение. /cancel — отмена.',
            reply_markup=ForceReply(selective=True,input_field_placeholder='Название или поисковая фраза'),parse_mode=None),'protected')
    # A complete command supersedes a previously opened input prompt.
    if m.chat.type=='private':
        from azella.companion_storage import CompanionStore
        await asyncio.to_thread(CompanionStore(store.path).input,m.from_user.id,m.chat.id,True)
    else:
        from azella.recipe_ui import input_state
        await asyncio.to_thread(input_state,store.path,m.from_user.id,m.chat.id,None,True)
    await navigator.create(m,query,categories)


@dp.callback_query(F.data.startswith('ui:'))
async def navigation_callback(c:CallbackQuery):
    if not c.message: return await c.answer('Кнопка устарела',show_alert=True)
    scope=category_scope(c.message)
    if scope=='forbidden': return await c.answer('Недоступно в этой теме',show_alert=True)
    categories={scope} if scope in ('place','book','recipe') else {'movie','series'} if scope=='media' else {'movie','series','book','place'}
    if (c.message.chat.type=='private' or await store.setting('recipes_enabled','false')=='true') and scope is None:categories.add('recipe')
    if c.message.chat.type!='private' and 'recipe' in categories and await store.setting('recipes_enabled','false')!='true':return await c.answer('Рецепты выключены')
    try: await navigator.callback(c,categories)
    except Exception as exc:
        logging.warning('Navigation failed: %s',type(exc).__name__)
        await c.answer('Не удалось открыть карточку. Попробуй /search заново.',show_alert=True)

@dp.message(Command('favorites','history','mylist','lists'))
async def lists(m:Message):
    command=(m.text or '').split()[0].split('@')[0][1:]
    if not m.from_user or category_scope(m)=='forbidden':return
    table={'favorites':'favorites','history':'recommendations','mylist':'statuses','lists':'statuses'}[command]
    items=await store.list_user(table,m.from_user.id)
    await classified(m.answer('\n'.join(f"• {LABELS[x['category']]} — {x['title']}" for x in items) if items else 'Пока пусто.'), 'protected')


@dp.message(Command('profile'))
async def profile(m:Message):
    if not m.from_user or category_scope(m)=='forbidden': return
    user=m.from_user.id
    async with store.db.execute('SELECT COUNT(*) FROM favorites WHERE user_id=?',(user,)) as cursor:
        favorites=(await cursor.fetchone())[0]
    async with store.db.execute("SELECT COUNT(*) FROM statuses WHERE user_id=? AND status='done'",(user,)) as cursor:
        done=(await cursor.fetchone())[0]
    async with store.db.execute('SELECT COUNT(*) FROM submissions WHERE user_id=?',(user,)) as cursor:
        requests=(await cursor.fetchone())[0]
    configured_markup=None
    if m.chat.type!='private':
        from azella.workspace_menu import render as workspace_markup
        configured_markup=await workspace_markup(_sys.modules[__name__],m)
    await classified(m.answer(f'👤 Мой профиль\n⭐ Избранное: {favorites}\n👁 Отмечено: {done}\n➕ Заявки: {requests}\n\n/favorites — избранное\n/mylist — отметки\n/myrequests — заявки',reply_markup=configured_markup or menu_markup(category_scope(m))), 'temporary_response')

@dp.message(Command('commands'))
async def owner_commands(m:Message):
    if not m.from_user or not await is_owner(m.from_user.id):return
    from azella.bot_commands import CATALOG
    rows=[f"/{name} — {value['description']}" for name,value in CATALOG.items()]
    for start in range(0,len(rows),35):await classified(m.answer('Все команды владельца:\n'+'\n'.join(rows[start:start+35]),parse_mode=None),'protected')

@dp.message(Command('stats'))
async def stats(m:Message):
    counts=await store.stats()
    await classified(m.answer('📊 Каталог:\n'+'\n'.join(f'{v}: {counts.get(k,0)}' for k,v in LABELS.items())), 'diagnostic_message')

@dp.message(Command('fullcheck'))
async def fullcheck_cmd(m:Message):
    # Only explicitly configured owners can run full diagnostics.
    if not m.from_user or not await is_owner(m.from_user.id):
        return
    try:
        result=await asyncio.to_thread(full_catalog_audit, PATH)
    except Exception as exc:
        logging.warning("Full catalog audit failed: %s",type(exc).__name__)
        return await classified(m.answer("Проверка не удалась. Посмотри журнал бота."), 'diagnostic_message')
    counts=result["categories"]
    summary=(
        "🔍 Полная проверка каталога (только чтение)\\n"
        f"Всего: {result['total']}\\n"
        + "\\n".join(f"{LABELS.get(k,k)}: {v}" for k,v in sorted(counts.items()))
        + f"\\nНеполных: {len(result['incomplete'])}"
        + f"\\nНужна дополнительная информация: {len(result['needs_enrichment'])}"
        + f"\\nВозможных дубликатов: {len(result['duplicates'])}"
        + f"\\nОшибок данных: {len(result['invalid'])}"
        + "\\nНичего не удалено и не опубликовано."
    )
    await classified(m.answer(summary.replace("\\\\n","\\n")), 'diagnostic_message')


@dp.message(Command('review'))
async def review_queue(m:Message):
    if not m.from_user or not await is_moderator(m.from_user.id,m.bot,m.chat.id):
        return await classified(m.answer('Просматривать очередь могут модераторы и администраторы.'), 'protected')
    items=await store.pending()
    if not items: return await classified(m.answer('Очередь пуста.'), 'protected')
    for x in items:
        payload=json.loads(x['payload'])
        await classified(m.answer(f"🗂 Заявка #{x['id']} — {escape(x['category'])}\n{escape(payload.get('title',''))}\nАвтор: {x['user_id']}", reply_markup=moderation_buttons(x['id'])), 'protected')

@dp.message(Command('admin'))
async def admin(m:Message):
    if not m.from_user or not await is_admin(m.from_user.id,m.bot,m.chat.id): return await classified(m.answer('Недостаточно прав.'), 'protected')
    await classified(m.answer('⚙️ Azella — администрирование\n/setlimit USER_ID N — личный лимит\n/ban, /kick, /mute MIN, /unmute — ответом на сообщение\n/unban USER_ID — разбан\n/review — очередь и кнопки решений\n/settings — настройки\n/audit — журнал публикаций\n/add — ручная карточка\nАвтоудаление выключено по умолчанию.'), 'protected')

def moderation_buttons(ident):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='🔍 Проверить данные',callback_data=f'mod:check:{ident}')],
        [InlineKeyboardButton(text='✏️ Редактировать',callback_data=f'mod:edit:{ident}')],
        [InlineKeyboardButton(text='✅ Опубликовать',callback_data=f'mod:approve:{ident}'),InlineKeyboardButton(text='❌ Отклонить',callback_data=f'mod:reject:{ident}')]
    ])

@dp.message(Command('settings','system_settings'))
async def settings_cmd(m:Message):
    if m.chat.type=='private' and m.from_user and (m.text or '').split()[0].split('@')[0]=='/settings':
        from azella.companion_ui import settings_screen
        return await settings_screen(_sys.modules[__name__],m)
    if not m.from_user or not await is_owner(m.from_user.id): return
    if m.chat.type=='private':
        from azella.owner_panel import root_view
        text,buttons=root_view()
        return await classified(m.answer(text,reply_markup=buttons,parse_mode=None),'protected')
    vals=[f'{k} = {await store.setting(k,v)}' for k,v in DEFAULTS.items()]
    await classified(m.answer('⚙️ Настройки Azella\n'+'\n'.join(vals)+'\n\nИзменение: /setcfg daily_media_limit 2\nИзменения доступны только владельцу.'), 'protected')

@dp.message(Command('setcfg'))
async def setcfg_cmd(m:Message):
    if not m.from_user or not await is_owner(m.from_user.id): return
    args=(m.text or '').split()
    if len(args)!=3 or not valid_setting(args[1],args[2]):
        return await classified(m.answer('Неверное значение. /system_settings покажет допустимые ключи.'), 'command_confirmation')
    if args[1]=='auto_delete' and args[2]=='true':
        return await classified(m.answer('Автоудаление заблокировано до тестирования резервных копий и восстановления.'), 'command_confirmation')
    if args[1]=='auto_publish' and args[2]=='true':
        return await classified(m.answer('Автопубликация заблокирована до проверки качества источников.'), 'command_confirmation')
    await store.set_setting(args[1],args[2])
    await store.audit('setting_changed',m.from_user.id,{'key':args[1],'value':args[2]})
    await classified(m.answer('Настройка сохранена.'), 'command_confirmation')

@dp.message(Command('audit'))
async def audit_cmd(m:Message):
    if not m.from_user or not await is_owner(m.from_user.id): return
    rows=await store.audit_recent()
    await classified(m.answer('📋 Журнал:\n'+'\n'.join(f"#{x['id']} {escape(x['action'])} — {escape(x['created_at'])}" for x in rows) if rows else 'Журнал пуст.',parse_mode=ParseMode.HTML), 'diagnostic_message')

@dp.callback_query(F.data.startswith('mod:'))
async def moderate(c:CallbackQuery):
    if not await is_moderator(c.from_user.id,c.bot,context_target()): return await c.answer('Нет доступа',show_alert=True)
    try:
        _,action,raw=c.data.split(':',2)
        ident=int(raw)
    except (ValueError,AttributeError): return await c.answer('Ошибка',show_alert=True)
    row=await store.get_submission(ident)
    if not row or row['status']!='pending': return await c.answer('Заявка уже обработана',show_alert=True)
    payload=json.loads(row['payload'])
    if action=='edit':
        await c.answer()
        await classified(c.message.answer(f'✏️ Для заявки #{ident} отправь /editrequest {ident} и затем исправленный текст. Редактировать могут только администраторы.'), 'moderation_notice')
        return
    if action=='check':
        if await store.has_pending_catalog_changes(ident):
            return await c.answer('Сначала проверьте правки через /catalog_changes.', show_alert=True)
        result = await safe_enrich(row['category'], payload)
        enriched = normalize(row['category'], result.payload)
        if await store.is_duplicate(row['category'], enriched, exclude_submission_id=ident):
            return await c.answer('Найден дубликат', show_alert=True)
        await store.update_submission(ident, row['user_id'], enriched)
        if result.suggestions:
            target = await store.source_target(row['source_chat_id'], row['source_message_id'])
            await store.queue_catalog_change(target, row['category'], normalize(row['category'], enriched | result.suggestions), 'provider_review:' + result.note)
        await store.audit('metadata_checked', c.from_user.id, {'submission_id': ident, 'confidence': result.confident})
        await c.answer('Проверено')
        await show_item(c.message, {'id': ident, 'category': row['category'], 'payload': encoded(enriched)}, moderation_buttons(ident))
        return await classified(c.message.answer('Проверьте /catalog_changes: спорные данные требуют отдельного одобрения.' if result.suggestions else result.note), 'moderation_notice')
    if action=='reject':
        if not await store.set_submission_status(ident,'rejected'):
            return await c.answer('Заявка уже обрабатывается',show_alert=True)
        await store.audit('submission_rejected',c.from_user.id,{'submission_id':ident})
        await c.answer('Отклонено')
        return await classified(c.message.answer(f'❌ Заявка #{ident} отклонена. Исходное сообщение сохранено.'), 'moderation_notice')
    if action!='approve': return await c.answer('Неизвестное действие')
    if not await publication_scope_allowed(row):
        return await c.answer('Тема не разрешена',show_alert=True)
    # Require verified external metadata for automatic media/book image publishing.
    if row['category'] == 'place' and (not payload.get('title') or payload['title'].startswith('Место по ссылке')):
        return await c.answer('Название не определено. Уточни данные через исправление заявки.',show_alert=True)
    # A human administrator may approve a complete, unverified card.
    if row['category'] in ('movie','series') and (not payload.get('title') or not payload.get('year')):
        return await c.answer('Укажи название и год через редактирование',show_alert=True)
    if row['category']=='book' and (not payload.get('title') or not payload.get('author')):
        return await c.answer('Укажи название и автора через редактирование',show_alert=True)
    if not payload.get('external_id'):
        payload['verification'] = 'Одобрено вручную администратором'
    if await store.is_duplicate(row['category'],payload,exclude_submission_id=ident):
        return await c.answer('Дубликат',show_alert=True)
    try:
        payload = normalize(row['category'], payload)
    except ValueError:
        return await c.answer('Некорректные поля: исправьте заявку до публикации.', show_alert=True)
    if not await store.claim_submission(ident, row['payload']):
        return await c.answer('Заявка уже обрабатывается',show_alert=True)
    try:
        destination = publication_destination(row)
        sent = await send_card(
            lambda text, **kw: c.bot.send_message(destination, text, **kw),
            lambda photo, **kw: c.bot.send_photo(destination, photo, **kw),
            row['category'], payload, message_thread_id=row['topic_id'], message_type='permanent_catalog')
    except (MediaError, TelegramBadRequest, TelegramForbiddenError):
        await store.release_submission(ident)
        return await c.answer('Публикация не удалась. Проверьте данные и медиа; исходник сохранён.', show_alert=True)
    except Exception as exc:
        await store.audit('publication_uncertain', c.from_user.id, {'submission_id': ident, 'error': type(exc).__name__})
        return await c.answer('Результат отправки неизвестен. Не повторяйте; нужна ручная сверка.', show_alert=True)
    try:
        item_id = await store.record_publication(ident, payload, sent.chat.id, sent.message_id, c.from_user.id)
    except Exception as exc:
        await store.audit('publication_database_error', c.from_user.id, {'submission_id': ident, 'error': type(exc).__name__})
        return await c.answer('Сообщение отправлено, но ошибка базы. Не нажимай повторно; сообщи администратору.', show_alert=True)
    # No deletion until a separate audited delete-and-restore flow is implemented.
    await c.answer('Опубликовано')
    await classified(c.message.answer(f'✅ Заявка #{ident} опубликована как карточка #{item_id}. Исходник сохранён.'), 'moderation_notice')

@dp.message(Command('add'))
async def add(m:Message,state:FSMContext):
    if not m.from_user or not await is_owner(m.from_user.id): return await classified(m.answer('Недостаточно прав.'), 'protected')
    await state.set_state(AddFlow.category)
    recipes_enabled = await store.setting('recipes_enabled','false') == 'true' or await is_owner(m.from_user.id)
    await classified(m.answer('Выбери категорию:',reply_markup=keyboard('add',recipes=recipes_enabled)), 'protected')

@dp.callback_query(AddFlow.category,F.data.startswith('add:'))
async def add_category(c:CallbackQuery,state:FSMContext):
    if not await is_owner(c.from_user.id): return await c.answer('Нет доступа',show_alert=True)
    category=c.data.split(':')[1]
    if category=='recipe' and await store.setting('recipes_enabled','false')!='true' and not await is_owner(c.from_user.id):return await c.answer('Рецепты выключены',show_alert=True)
    if c.message.chat.type == 'private':
        scope = None
    elif c.message.chat.id != context_target():
        scope = 'forbidden'
    else:
        scope = topic_for(c.message, await active_topics())
    if scope == 'forbidden' or (scope in ('place','book','recipe') and category != scope) or (scope == 'media' and category not in ('movie','series')):
        return await c.answer('Недоступно в этой теме',show_alert=True)
    if category not in CATEGORIES: return await c.answer('Ошибка')
    await state.update_data(category=category)
    await state.set_state(AddFlow.entry)
    await classified(c.message.answer('Отправь текст. Первая строка — название, остальные поля по одному на строку.\n\nПример:\nПавилоста\nСтрана: Латвия\nГород: Павилоста\nТип: Море\nОписание: Пляж и мол\nСтоимость: Бесплатно\nТеги: Море, Природа\nФото: https://example.org/photo.jpg\n\n/cancel — отмена'), 'protected')
    await c.answer()

@dp.message(Command('cancel'))
async def cancel(m:Message,state:FSMContext):
    if m.from_user:
        from azella.recipe_ui import input_state
        await asyncio.to_thread(input_state,store.path,m.from_user.id,m.chat.id,None,True)
    if m.chat.type=='private' and m.from_user:
        from azella.companion_storage import CompanionStore
        await asyncio.to_thread(CompanionStore(store.path).input,m.from_user.id,m.chat.id,True)
    await state.clear()
    await classified(m.answer('Отменено.'), 'protected')

@dp.message(AddFlow.entry,F.text)
async def add_entry(m:Message,state:FSMContext):
    if not m.from_user or not await is_owner(m.from_user.id):
        await state.clear()
        return await classified(m.answer('Добавлять карточки может только владелец.'), 'protected')
    data=await state.get_data()
    try:
        if data['category']=='recipe':
            from azella.recipes import parse_recipe_text
            payload=parse_recipe_text(m.text)
        else:payload=parse_entry(m.text)
    except ValueError:return await classified(m.answer('Некорректная запись. Проверь поля и ингредиенты.'), 'protected')
    await state.update_data(payload=payload)
    await state.set_state(AddFlow.review)
    preview=card(data['category'],payload)
    await classified(m.answer(__import__('azella.media',fromlist=['excerpt']).excerpt(preview,3900),parse_mode=None,reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='✅ Сохранить',callback_data='review:save'),InlineKeyboardButton(text='✏️ Исправить',callback_data='review:edit')],
        [InlineKeyboardButton(text='❌ Отмена',callback_data='review:cancel')]
    ])), 'protected')

@dp.callback_query(AddFlow.review,F.data.startswith('review:'))
async def review(c:CallbackQuery,state:FSMContext):
    if not await is_owner(c.from_user.id): return await c.answer('Нет доступа',show_alert=True)
    action=c.data.split(':')[1]
    if action=='edit':
        await state.set_state(AddFlow.entry)
        await classified(c.message.answer('Пришли исправленную карточку текстом.'), 'command_confirmation')
    elif action=='save':
        data=await state.get_data()
        try:
            item_id=await store.add(data['category'],data['payload'])
        except ValueError:
            return await c.answer('Дубликат или некорректные поля. Исправь карточку.',show_alert=True)
        await state.clear()
        await classified(c.message.answer(f'Карточка #{item_id} сохранена в каталог. Публикация в группе пока не включена.'), 'command_confirmation')
    else:
        await state.clear()
        await classified(c.message.answer('Отменено.'), 'command_confirmation')
    await c.answer()

@dp.message(Command('editrequest'))
async def admin_edit_request(m:Message,state:FSMContext):
    if not m.from_user or not await is_admin(m.from_user.id,m.bot,m.chat.id):
        return await classified(m.answer('Недостаточно прав.'), 'protected')
    args=(m.text or '').split()
    if len(args)!=2 or not args[1].isdigit():
        return await classified(m.answer('Используй /editrequest НОМЕР'), 'protected')
    row=await store.get_submission(int(args[1]))
    if not row or row['status']!='pending':
        return await classified(m.answer('Заявка недоступна.'), 'protected')
    await state.set_state(AdminEditFlow.text)
    await state.update_data(submission_id=row['id'],category=row['category'])
    await classified(m.answer('Пришли исправленный текст заявки. /cancel — отменить.\nДля места: название места на первой строке и ссылка Google Maps на второй.'), 'protected')

@dp.message(AdminEditFlow.text,F.text | F.caption)
async def admin_edit_request_finish(m:Message,state:FSMContext):
    if not m.from_user or not await is_admin(m.from_user.id,m.bot,m.chat.id):
        await state.clear()
        return
    data=await state.get_data()
    category=data['category']
    if category in ('movie','series'):
        payload=parse_media((m.text or m.caption or ''))
        if payload and payload['category']!=category: payload=None
    elif category=='book': payload=parse_book((m.text or m.caption or ''))
    else:
        payload=parse_place((m.text or m.caption or ''))
        if payload and len((m.text or m.caption or '').splitlines())>=2:
            first=(m.text or m.caption or '').splitlines()[0].strip()
            if first and not first.startswith('http'):
                payload['title']=first
    if not payload:
        return await classified(m.answer('Формат неверный. Попробуй ещё раз или /cancel.'), 'command_confirmation')
    ident=data['submission_id']
    original_row = await store.get_submission(data['submission_id'])
    if not original_row:
        return await classified(m.answer('Заявка недоступна.'), 'command_confirmation')
    if m.photo:
        payload['file_id'] = m.photo[-1].file_id
    payload = edited_payload(category, payload, json.loads(original_row['payload']))
    if await store.is_duplicate(category,payload,exclude_submission_id=ident):
        return await classified(m.answer('Дубликат: запись уже есть в каталоге или очереди.'), 'command_confirmation')
    ok=await store.admin_update_submission(ident,payload)
    if ok:
        await store.audit('admin_submission_edited',m.from_user.id,{'submission_id':ident})
    await state.clear()
    await classified(m.answer('🌸 Заявка исправлена. Открой /review для публикации.' if ok else 'Заявка недоступна.'), 'command_confirmation')

@dp.message(Command('myrequests'))
async def my_requests(m:Message):
    if not m.from_user: return
    rows=await store.user_submissions(m.from_user.id)
    if not rows: return await classified(m.answer('У тебя пока нет заявок.'), 'protected')
    labels={'pending':'⏳ На проверке','publishing':'⌛ Публикуется','published':'✅ Опубликована','rejected':'❌ Отклонена'}
    await classified(m.answer('🌸 Мои заявки:\n'+'\n'.join(f"#{r['id']} {escape(json.loads(r['payload']).get('title',''))} — {labels.get(r['status'],r['status'])}" for r in rows),parse_mode=ParseMode.HTML), 'protected')

@dp.callback_query(F.data.startswith('edit_submission:'))
async def edit_submission_start(c:CallbackQuery,state:FSMContext):
    raw=c.data.split(':',1)[1]
    if not raw.isdigit(): return await c.answer('Неверный номер',show_alert=True)
    row=await store.get_submission(int(raw))
    if not row or row['user_id'] != c.from_user.id or row['status'] != 'pending':
        return await c.answer('Редактирование недоступно',show_alert=True)
    await state.set_state(EditFlow.text)
    await state.update_data(submission_id=row['id'],category=row['category'])
    await c.answer()
    await classified(c.message.answer('✏️ Отправь исправленную заявку. /cancel — отменить.'), 'protected')

@dp.message(EditFlow.text,F.text | F.caption)
async def edit_submission_finish(m:Message,state:FSMContext):
    data=await state.get_data()
    category=data.get('category')
    if category in ('movie','series'):
        payload=parse_media((m.text or m.caption or ''))
        if payload and payload['category']!=category: payload=None
    elif category=='book': payload=parse_book((m.text or m.caption or ''))
    else: payload=parse_place((m.text or m.caption or ''))
    if not payload: return await classified(m.answer('Формат неверный. Исправь и отправь снова или /cancel.'), 'command_confirmation')
    original_row = await store.get_submission(data['submission_id'])
    if not original_row:
        return await classified(m.answer('Заявка недоступна.'), 'command_confirmation')
    if m.photo:
        payload['file_id'] = m.photo[-1].file_id
    payload = edited_payload(category, payload, json.loads(original_row['payload']))
    if await store.is_duplicate(category,payload,exclude_submission_id=data['submission_id']):
        return await classified(m.answer('Такая запись уже есть в каталоге или очереди.'), 'command_confirmation')
    ok=await store.update_submission(data['submission_id'],m.from_user.id,payload)
    await state.clear()
    await classified(m.answer('🌸 Заявка исправлена.' if ok else 'Заявка уже недоступна для изменения.'), 'command_confirmation')

@dp.message(Command('trash'))
async def trash_cmd(m:Message):
    if not m.from_user or not await is_admin(m.from_user.id,m.bot,m.chat.id): return await classified(m.answer('Корзина доступна администраторам.'),'protected')
    entries=await store.trash_list()
    await classified(m.answer('🗑 Корзина (копии до 7 дней):\n'+'\n'.join(f"#{x['id']}: {escape(x['content'][:90])}" for x in entries) if entries else 'Корзина пуста.',parse_mode=ParseMode.HTML), 'protected')

@dp.message(Command('restore'))
async def restore_cmd(m:Message):
    if not m.from_user or not await is_admin(m.from_user.id,m.bot,m.chat.id): return await classified(m.answer('Восстанавливать записи могут администраторы.'),'protected')
    raw=(m.text or '').partition(' ')[2].strip()
    if not raw.isdigit(): return await classified(m.answer('Формат: /restore ID'), 'protected')
    row=await store.trash_get(int(raw))
    if not row: return await classified(m.answer('Копия не найдена или срок истёк.'), 'protected')
    # Restores content as a NEW message, not the original Telegram message.
    await classified(m.answer('📋 Сохранённый текст:\n'+escape(row['content'][:3500]),parse_mode=ParseMode.HTML), 'protected')

@dp.message(Command('reset_random'))
async def reset_random(m:Message):
    if category_scope(m)=='forbidden': return
    await store.forget_recommendations(m.from_user.id)
    await classified(m.answer('История выдачи рекомендаций сброшена. Статусы «готово» и «не предлагать» сохранены.'), 'protected')

@dp.message(Command('bindtopic'))
async def bindtopic(m:Message):
    if not m.from_user or not await is_admin(m.from_user.id,m.bot,m.chat.id): return await classified(m.answer('Привязывать темы могут только администраторы группы.'),'protected')
    if m.chat.id != context_target() or not m.is_topic_message:
        return await classified(m.answer('Выполни /bindtopic place, media или book внутри нужной темы.'), 'protected')
    args=(m.text or '').split()
    if len(args)!=2 or args[1] not in ('place','media','book','recipe'):
        return await classified(m.answer('Формат: /bindtopic place | media | book | recipe'), 'protected')
    from azella import modules,workspace_config
    root,scope=modules.configuration_path(store.path,context_target())
    registration=await asyncio.to_thread(workspace_config.record,root,'group',scope)
    if registration['revision']:
        document=dict(registration['document']);topics={k:v for k,v in document['topics'].items() if k!=args[1] and v!=m.message_thread_id};topics[args[1]]=m.message_thread_id;document['topics']=topics
        if document['topics']!=registration['document']['topics']:
            actor={'id':'telegram:'+str(m.from_user.id),'role':'admin'}
            plan=await asyncio.to_thread(workspace_config.preview,root,actor,[dict(kind='group',scope=scope,ident='main',revision=registration['revision'],document=document)])
            await asyncio.to_thread(workspace_config.apply,root,actor,plan['token'])
    await store.bind_topic(args[1],m.message_thread_id)
    await store.audit('topic_bound',m.from_user.id,{'category':args[1],'thread':m.message_thread_id})
    await classified(m.answer('🌸 Тема привязана. Изменения сохранены в базе.'), 'protected')

@dp.message(Command('topics'))
async def topic_list(m:Message):
    if not m.from_user or not await is_admin(m.from_user.id,m.bot,m.chat.id): return await classified(m.answer('Список тем доступен администраторам.'),'protected')
    topics=await active_topics()
    await classified(m.answer('🌸 Темы:\n'+'\n'.join(f'{k}: {v}' for k,v in topics.items())+'\nПривязка: /bindtopic media в нужной теме.'), 'protected')

@dp.message(Command('filter'))
async def filter_cmd(m:Message):
    scope=category_scope(m)
    if scope=='forbidden': return
    if scope=='place': categories=('place',)
    elif scope=='book': categories=('book',)
    elif scope=='media': categories=('movie','series')
    else: categories=('place','book','movie','series')
    # /filter genre=драма country=Латвия from=2000 to=2024 free=yes sort=year
    raw=(m.text or '').partition(' ')[2]
    import shlex
    try:
        params=dict(x.split('=',1) for x in shlex.split(raw) if '=' in x)
        if set(params)-{'genre','country','from','to','free','sort','category'}: raise ValueError()
        if 'category' in params:
            if params['category'] not in categories: raise ValueError()
            categories=(params['category'],)
        results=await store.filtered(categories,genre=params.get('genre',''),country=params.get('country',''),year_min=int(params['from']) if 'from' in params else None,year_max=int(params['to']) if 'to' in params else None,free_only=params.get('free','no')=='yes',sort=params.get('sort','recent'))
    except (ValueError,KeyError):
        return await classified(m.answer('Формат: /filter genre=Драма from=2000 sort=year\nДля мест: /filter country=Латвия free=yes'), 'search_result')
    if not results: return await classified(m.answer('По заданным фильтрам ничего не найдено.'), 'search_result')
    await classified(m.answer('🌸 Результаты:\n'+'\n'.join(f"#{r['id']} {escape(r['title'])}" for r in results),parse_mode=ParseMode.HTML), 'search_result')

async def publication_scope_allowed(row):
    scope = (await active_topics()).get(row['topic_id'])
    category_ok = scope == row['category'] or (scope == 'media' and row['category'] in ('movie', 'series'))
    if not context_target() or not category_ok:
        return False
    # A private recipe import retains the DM as its source for audit; it is
    # published into the configured recipe forum only after approval.
    return row['source_chat_id'] == context_target() or (row['source_chat_id'] > 0 and row['category'] == 'recipe' and scope == 'recipe')


def publication_destination(row):
    if row['source_chat_id'] == context_target():
        return row['source_chat_id']
    if row['source_chat_id'] > 0 and row['category'] == 'recipe':
        return context_target()
    raise ValueError('Submission source is not publishable')


async def publish_verified(bot, row, payload, actor_id):
    if not await publication_scope_allowed(row):
        raise ValueError('Source chat or category/topic mismatch')
    if await store.is_duplicate(row['category'], payload, exclude_submission_id=row['id']):
        raise ValueError('Duplicate')
    if not await store.claim_submission(row['id'], row['payload']):
        raise ValueError('Submission is claimed, changed or awaiting edit approval')
    destination = publication_destination(row)
    try:
        sent = await send_card(
            lambda text, **kw: bot.send_message(destination, text, **kw),
            lambda photo, **kw: bot.send_photo(destination, photo, **kw),
            row['category'], payload, message_thread_id=row['topic_id'], message_type='permanent_catalog')
    except (MediaError, TelegramBadRequest, TelegramForbiddenError):
        await store.release_submission(row['id'])
        raise
    except Exception as exc:
        await store.audit('publication_uncertain', actor_id, {'submission_id': row['id'], 'error': type(exc).__name__})
        raise
    return await store.record_publication(row['id'], payload, sent.chat.id, sent.message_id, actor_id)


@dp.edited_message(F.text | F.caption | F.photo)
async def topic_edit(m: Message):
    if not m.from_user or m.from_user.is_bot or not context_target() or m.chat.id != context_target():
        return
    scope = topic_for(m, await active_topics())
    if scope=='recipe' and await store.setting('recipes_enabled','false')!='true':return
    raw = m.text or m.caption or ''
    if not scope or raw.startswith('/'):
        return
    if not limiter.allow(m.from_user.id) or not safe_urls(raw):
        return
    target = await store.source_target(m.chat.id, m.message_id)
    if target is None:
        # Unknown historical edits enter the existing moderation intake, never publication directly.
        return await topic_intake(m, rate_checked=True)
    if target.get('submission_id') is not None:
        if target['user_id'] != m.from_user.id and not await is_admin(m.from_user.id, m.bot, m.chat.id):
            return
        if target['status'] not in ('pending', 'publishing'):
            return
    original = json.loads(target['payload'])
    incoming = parse_topic(scope, raw, existing_category=target['category'])
    reason = 'source_edit'
    if incoming is None:
        # Preserve even an ambiguous edited source, but do not infer card facts.
        incoming = {'category': target['category']}
        reason = 'ambiguous_source_edit: use /catalog_edit to supply verified fields'
    category = incoming['category']
    incoming.update(source_fields(m, raw))
    proposed = edited_payload(category, incoming, original)
    if proposed == normalize(target['category'], original, target['title']):
        return
    if await store.is_duplicate(category, proposed, exclude_submission_id=target.get('submission_id'), exclude_item_id=target.get('item_id')):
        return await classified(m.reply('🌸 Изменение похоже на дубликат. Исходное сообщение сохранено.'), 'moderation_notice')
    ident = await store.queue_catalog_change(target, category, proposed, reason,
        chat_id=m.chat.id, message_id=m.message_id, text=raw,
        edit_at=(int(m.edit_date.timestamp()) if isinstance(m.edit_date, datetime) else int(m.edit_date)) if m.edit_date is not None else int(m.date.timestamp()))
    if ident:
        await classified(m.reply(f'🌸 Изменение #{ident} ожидает одобрения администратора. Каталог и исходное сообщение сохранены.'), 'moderation_notice', change_id=ident)
        await notify_catalog_change(m.bot, ident)


async def notify_catalog_change(bot, ident):
    if await store.setting('admin_notifications', 'true') != 'true':
        return
    for admin_id in ADMINS:
        try:
            await classified(bot.send_message(admin_id, f'🌸 Изменение каталога #{ident} требует проверки. /catalog_changes'), 'moderation_notice')
        except Exception:
            logging.info('Catalog review notification unavailable')


@dp.message(F.chat.type != 'private', F.text.regexp(r'^(?!/)') | F.caption.regexp(r'^(?!/)'))
async def topic_intake(m: Message, *, rate_checked=False):
    if not m.from_user or m.from_user.is_bot or not context_target() or m.chat.id != context_target():
        return
    scope = topic_for(m, await active_topics())
    owner = await is_owner(m.from_user.id)
    if scope=='recipe' and await store.setting('recipes_enabled','false')!='true' and not owner:return
    raw = m.text or m.caption or ''
    if not scope or raw.startswith('/'):
        return
    if not owner and not rate_checked and not limiter.allow(m.from_user.id):
        return await classified(m.reply('🌸 Слишком много сообщений. Подожди минуту.'), 'moderation_notice')
    if not safe_urls(raw):
        return await classified(m.reply('🌸 Слишком длинная заявка или небезопасный формат URL.'), 'moderation_notice')
    if await store.source_target(m.chat.id, m.message_id):
        return  # Replayed updates never create a second submission or publication.
    payload = parse_topic(scope, raw)
    if not payload:
        if scope in ('media', 'movie', 'series'):
            await classified(m.reply('🌸 Формат: фильм Название (Год) или сериал Название (Год). Исходник сохранён.'), 'moderation_notice')
        elif scope == 'place':
            await classified(m.reply('🌸 Пришли название и ссылку Google Maps.'), 'moderation_notice')
        return
    category = payload['category']
    if not owner and not await is_admin(m.from_user.id, m.bot, m.chat.id) and await store.submission_count_24h(m.from_user.id) >= await store.user_limit(m.from_user.id, int(await store.setting('daily_media_limit', '2'))):
        return await classified(m.reply('🌸 Лимит заявок за последние 24 часа исчерпан.'), 'moderation_notice')
    payload.update(source_fields(m, raw))
    payload = normalize(category, payload)
    if owner:
        try:
            item_id, created = await store.add_from_source(
                m.from_user.id, category, payload, m.chat.id, m.message_id, m.message_thread_id)
        except ValueError:
            return await classified(m.reply('🌸 Такая запись уже есть в каталоге или поля не прошли проверку.'), 'moderation_notice')
        if item_id is None:
            return
        if created:
            # Owner approval bypasses the human queue only. Keep the normal
            # parser/validator above, persist first, then render the ordinary
            # catalog card. imported_sources makes retries idempotent if a
            # Telegram send fails after the database commit.
            item = await store.get(item_id)
            try:
                await send_card(
                    m.reply, m.reply_photo, item['category'], json.loads(item['payload']),
                    viewing=True, reply_markup=actions(item_id, item['category']),
                    message_type='search_result')
            except Exception as exc:
                await store.audit('owner_catalog_card_failed', m.from_user.id,
                                  {'item_id': item_id, 'error': type(exc).__name__})
                return await classified(m.reply(
                    f'✅ Запись #{item_id} сохранена в общем каталоге, но карточку Telegram не удалось показать. '
                    'Она доступна через поиск; повторно отправлять исходник не нужно.'), 'moderation_notice')
            return await classified(m.reply(
                f'✅ Запись #{item_id} добавлена в общий каталог. Публикация в канал не выполнялась.'),
                'moderation_notice')
        return await classified(m.reply(f'✅ Это сообщение уже обработано как запись #{item_id}.'), 'moderation_notice')
    if await store.is_duplicate(category, payload):
        return await classified(m.reply('🌸 Такая запись уже есть или ожидает проверки.'), 'moderation_notice')
    result = None
    auto = await store.setting('safe_auto_publish', 'false') == 'true' and category in ('movie', 'series', 'book')
    if auto or await store.setting('catalog_enrichment', 'false') == 'true':
        result = await safe_enrich(category, payload)
        payload = normalize(category, result.payload)
        if await store.is_duplicate(category, payload):
            return await classified(m.reply('🌸 Провайдер выявил дубликат; исходник сохранён.'), 'moderation_notice')
    ident = await store.submit(m.from_user.id, category, payload, m.chat.id, m.message_id, m.message_thread_id)
    if not ident:
        return
    if result and result.suggestions:
        target = await store.source_target(m.chat.id, m.message_id)
        change_id = await store.queue_catalog_change(target, category, normalize(category, payload | result.suggestions), 'provider_review:' + result.note)
        if change_id:
            await notify_catalog_change(m.bot, change_id)
    if auto and result and result.confident and payload.get('external_id') and any(payload.get(k) for k in ('file_id', 'local_image', 'image_url')):
        row = await store.get_submission(ident)
        try:
            item_id = await publish_verified(m.bot, row, payload, m.from_user.id)
            return await classified(m.reply(f'🌸 Карточка #{item_id} опубликована. Исходное сообщение сохранено.'), 'moderation_notice')
        except Exception as exc:
            await store.audit('auto_publication_failed', m.from_user.id, {'submission_id': ident, 'error': type(exc).__name__})
    await store.audit('submission_received', m.from_user.id, {'submission_id': ident, 'category': category})
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='✏️ Исправить заявку', callback_data=f'edit_submission:{ident}')]])
    await classified(m.reply(f'🌸 Заявка #{ident} принята на проверку. Исходное сообщение сохранено.', reply_markup=kb), 'moderation_notice')
    for admin_id in ADMINS if await store.setting('admin_notifications', 'true') == 'true' else []:
        try:
            await classified(m.bot.send_message(admin_id, f'🌸 Заявка #{ident} требует проверки\n/review', reply_markup=moderation_buttons(ident)), 'moderation_notice')
        except Exception:
            logging.info('Admin notification unavailable')

@dp.message(Command('setlimit'))
async def setlimit_cmd(m:Message):
    if not m.from_user or not await is_admin(m.from_user.id,m.bot,m.chat.id): return
    parts=(m.text or '').split()
    if len(parts)!=3 or not parts[1].isdigit() or not parts[2].isdigit() or not 0<=int(parts[2])<=100:
        return await classified(m.answer('Формат: /setlimit USER_ID 3 (0–100 заявок за 24 часа)'), 'protected')
    await store.set_user_limit(int(parts[1]),int(parts[2]))
    await store.audit('user_limit_changed',m.from_user.id,{'user_id':int(parts[1]),'limit':int(parts[2])})
    await classified(m.answer('Индивидуальный лимит обновлён.'), 'protected')

async def manageable_target(bot, chat_id, actor_id, target_id):
    if target_id <= 0 or target_id == actor_id or target_id == OWNER_ID or target_id in ADMINS:
        return False
    try:
        from azella.permissions import PermissionService,Role
        permission=PermissionService(store.path,OWNER_ID,ADMINS)
        target_role=await asyncio.to_thread(permission.role,target_id,chat_id)
        actor_role=await asyncio.to_thread(permission.role,actor_id,chat_id)
        if target_role>Role.USER and actor_role<=target_role:return False
        member = await bot.get_chat_member(chat_id, target_id)
    except Exception:
        return False
    return not member.user.is_bot and member.status not in (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR)

async def moderation_target(m):
    if not m.from_user or m.chat.id != context_target() or not m.reply_to_message:
        await classified(m.answer('Команда работает ответом на сообщение пользователя в разрешённой группе.'), 'protected')
        return None
    if not await is_moderator(m.from_user.id,m.bot,m.chat.id):
        await classified(m.answer('Недостаточно прав для модерации. Обратись к администратору группы.'),'protected')
        return None
    target=m.reply_to_message.from_user
    if not target or target.is_bot or not await manageable_target(m.bot,m.chat.id,m.from_user.id,target.id):
        await classified(m.answer('Нельзя применять действие к боту, себе или администратору.'), 'protected')
        return None
    return target

@dp.message(Command('ban','kick','mute','unmute','unban'))
async def moderation_command(m:Message):
    if not m.from_user or m.chat.id != context_target(): return
    command=(m.text or '').split()[0].split('@')[0][1:]
    if not await bot_can_restrict(m.bot,m.chat.id):
        return await classified(m.answer('У бота нет подтверждённого права ограничивать участников в этой группе.'),'protected')
    if command=='unban':
        if not await is_moderator(m.from_user.id,m.bot,m.chat.id):
            return await classified(m.answer('Недостаточно прав для модерации.'),'protected')
        args=(m.text or '').split()
        if len(args)!=2 or not args[1].isdigit(): return await classified(m.answer('Формат: /unban USER_ID'), 'protected')
        user_id=int(args[1])
        if not await manageable_target(m.bot,m.chat.id,m.from_user.id,user_id): return await classified(m.answer('Не удалось подтвердить допустимость цели.'), 'protected')
        try: await m.bot.unban_chat_member(m.chat.id,user_id,only_if_banned=True)
        except (TelegramBadRequest,TelegramForbiddenError):
            return await classified(m.answer('Telegram не разрешил снять бан. Проверьте статус участника и права бота.'),'protected')
    else:
        target=await moderation_target(m)
        if not target: return
        user_id=target.id
        if command=='mute':
            args=(m.text or '').split()
            if len(args)!=2 or not args[1].isdigit() or not 1<=int(args[1])<=10080:
                return await classified(m.answer('Ответь на сообщение: /mute 60 (минуты, от 1 до 10080)'), 'protected')
        from aiogram.types import ChatPermissions
        try:
            if command=='ban': await m.bot.ban_chat_member(m.chat.id,user_id)
            elif command=='kick':
                await m.bot.ban_chat_member(m.chat.id,user_id)
                await m.bot.unban_chat_member(m.chat.id,user_id,only_if_banned=True)
            elif command=='mute':
                until=datetime.now(timezone.utc)+timedelta(minutes=int(args[1]))
                await m.bot.restrict_chat_member(m.chat.id,user_id,permissions=ChatPermissions(can_send_messages=False),until_date=until)
            elif command=='unmute':
                await m.bot.restrict_chat_member(m.chat.id,user_id,permissions=ChatPermissions(can_send_messages=True,can_send_audios=True,can_send_documents=True,can_send_photos=True,can_send_videos=True,can_send_video_notes=True,can_send_voice_notes=True,can_send_polls=True,can_send_other_messages=True,can_add_web_page_previews=True))
        except (TelegramBadRequest,TelegramForbiddenError):
            return await classified(m.answer('Telegram не разрешил применить действие. Проверьте цель и права бота.'),'protected')
    await store.audit('moderation_'+command,m.from_user.id,{'target_user_id':user_id,'chat_id':m.chat.id})
    await classified(m.answer(f'🌸 Действие {command} выполнено для пользователя {user_id}.'), 'protected')


# V7: privileged actions are always restricted to the allowlisted group.
from azella.moderation_policy import FloodGuard, warning_action
from azella_core.ai_assistant import answer_question
from aiogram.types import ChatPermissions

flood_guard = FloodGuard()

async def bot_can_restrict(bot, chat_id):
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id, me.id)
        return member.status == ChatMemberStatus.CREATOR or (member.status == ChatMemberStatus.ADMINISTRATOR and bool(getattr(member, 'can_restrict_members', False)))
    except Exception:
        # Missing or unavailable Telegram permission data must fail closed.
        return False

@dp.message(Command('permissions'))
async def permissions_cmd(m:Message):
    if not m.from_user or not await is_admin(m.from_user.id,m.bot,m.chat.id): return
    if m.chat.id != context_target(): return await classified(m.answer('Проверка доступна только в основной группе.'), 'diagnostic_message')
    try:
        profile=await m.bot.get_me()
        member=await m.bot.get_chat_member(m.chat.id,profile.id)
        short=member.status in ('creator','administrator') or bool(getattr(profile,'can_read_all_group_messages',False))
        short_note='Короткие команды /menu, /do, /yesno: доставка разрешена.' if short else 'Для доставки коротких команд: назначь бота администратором или отключи Privacy Mode через BotFather /setprivacy.'
        await classified(m.answer(f"🌸 Права Azella: статус {member.status}\nБан/мут: {'✅' if await bot_can_restrict(m.bot,m.chat.id) else '❌'}\nУдаление: {'✅' if getattr(member,'can_delete_messages',False) else '❌'}\n{short_note}\nTelegram может сам добавлять @имя при выборе команды из списка. Вручную можно отправлять /menu."), 'diagnostic_message')
    except Exception: await classified(m.answer('Не удалось проверить права бота.'), 'diagnostic_message')

@dp.message(Command('warn','warnings','clearwarn'))
async def warning_cmd(m:Message):
    if not m.from_user or m.chat.id != context_target():return
    if not await is_moderator(m.from_user.id,m.bot,m.chat.id):
        return await classified(m.answer('Недостаточно прав для модерации.'),'protected')
    command=m.text.split()[0].split('@')[0][1:]
    target=await moderation_target(m)
    if not target: return
    if command=='clearwarn':
        await store.clear_warnings(m.chat.id,target.id)
        await store.audit('warnings_cleared',m.from_user.id,{'user_id':target.id})
        return await classified(m.answer('Предупреждения очищены.'), 'protected')
    if command=='warnings':
        stats=await store.user_statistics(target.id)
        return await classified(m.answer(f"Предупреждений: {stats['warnings']} (за всё время)"), 'protected')
    reason=m.text.partition(' ')[2].strip() or 'Нарушение правил'
    count=await store.add_warning(m.chat.id,target.id,m.from_user.id,reason)
    await store.audit('warning_issued',m.from_user.id,{'user_id':target.id,'reason':reason,'count_30d':count})
    if warning_action(count)=='mute':
        if not await bot_can_restrict(m.bot,m.chat.id): return await classified(m.answer(f'⚠️ {count} предупреждения; у бота нет прав для мута.'), 'protected')
        await m.bot.restrict_chat_member(m.chat.id,target.id,permissions=ChatPermissions(can_send_messages=False),until_date=datetime.now(timezone.utc)+timedelta(minutes=60))
        return await classified(m.answer(f'⚠️ {count} предупреждения за 30 дней. Мут на 60 минут.'), 'protected')
    await classified(m.answer(f'⚠️ Предупреждение {count}/3: {escape(reason)}'), 'protected')

@dp.message(Command('userstats'))
async def userstats_cmd(m:Message):
    if not m.from_user: return
    target_id=m.from_user.id
    if m.reply_to_message and m.reply_to_message.from_user:
        if not await is_admin(m.from_user.id,m.bot,m.chat.id): return
        target_id=m.reply_to_message.from_user.id
    stats=await store.user_statistics(target_id)
    await classified(m.answer(f"🌸 Пользователь {target_id}\nЗаявок: {stats['submissions']}\nИзбранное: {stats['favorites']}\nРекомендаций: {stats['recommendations']}\nПредупреждений: {stats['warnings']}"), 'diagnostic_message')

@dp.message(Command('modpanel'))
async def modpanel_cmd(m:Message):
    if not m.from_user or m.chat.id != context_target():return
    if not await is_moderator(m.from_user.id,m.bot,m.chat.id):
        return await classified(m.answer('Недостаточно прав для модерации.'),'protected')
    if not m.reply_to_message or not m.reply_to_message.from_user: return await classified(m.answer('Ответь командой /modpanel на сообщение участника.'), 'protected')
    target=m.reply_to_message.from_user
    if target.is_bot or not await manageable_target(m.bot,m.chat.id,m.from_user.id,target.id): return await classified(m.answer('Нельзя модерировать администратора или бота.'), 'protected')
    keyboard=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='⚠️ Предупреждение',callback_data=f'moderation:warn:{target.id}'),InlineKeyboardButton(text='🔇 Мут 60 мин',callback_data=f'moderation:mute:{target.id}')],
        [InlineKeyboardButton(text='🚪 Кик',callback_data=f'moderation:kick:{target.id}'),InlineKeyboardButton(text='🚫 Бан (подтвердить)',callback_data=f'moderation:confirmban:{target.id}')]])
    await classified(m.answer(f'Панель модерации: {target.id}',reply_markup=keyboard), 'protected')

@dp.callback_query(F.data.startswith('moderation:'))
async def moderation_panel_callback(c:CallbackQuery):
    if not c.from_user or not c.message or c.message.chat.id != context_target() or not await is_moderator(c.from_user.id,c.bot,c.message.chat.id): return await c.answer('Нет прав',show_alert=True)
    parts=(c.data or '').split(':')
    if len(parts)!=3 or parts[1] not in {'warn','mute','kick','ban','confirmban','cancel'} or not parts[2].isascii() or not parts[2].isdecimal() or not 0<len(parts[2])<=16:
        return await c.answer('Некорректная кнопка',show_alert=True)
    _,action,target_raw=parts
    target_id=int(target_raw)
    if target_id<=0: return await c.answer('Недопустимая цель',show_alert=True)
    if not await manageable_target(c.bot,c.message.chat.id,c.from_user.id,target_id):
        return await c.answer('Не удалось проверить участника или недопустимая цель.',show_alert=True)
    if action=='confirmban':
        kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='⛔ Подтвердить бан',callback_data=f'moderation:ban:{target_id}'),InlineKeyboardButton(text='Отмена',callback_data=f'moderation:cancel:{target_id}')]])
        await c.message.edit_reply_markup(reply_markup=kb)
        return await c.answer()
    if action=='cancel':
        await c.message.edit_reply_markup(reply_markup=None)
        return await c.answer('Отменено')
    if action in ('mute','kick','ban') and not await bot_can_restrict(c.bot,c.message.chat.id): return await c.answer('У бота нет прав',show_alert=True)
    if action=='warn':
        count=await store.add_warning(c.message.chat.id,target_id,c.from_user.id,'Предупреждение через панель')
        if warning_action(count)=='mute' and await bot_can_restrict(c.bot,c.message.chat.id):
            await c.bot.restrict_chat_member(c.message.chat.id,target_id,permissions=ChatPermissions(can_send_messages=False),until_date=datetime.now(timezone.utc)+timedelta(minutes=60))
    elif action=='mute': await c.bot.restrict_chat_member(c.message.chat.id,target_id,permissions=ChatPermissions(can_send_messages=False),until_date=datetime.now(timezone.utc)+timedelta(minutes=60))
    elif action=='kick':
        await c.bot.ban_chat_member(c.message.chat.id,target_id)
        await c.bot.unban_chat_member(c.message.chat.id,target_id,only_if_banned=True)
    elif action=='ban': await c.bot.ban_chat_member(c.message.chat.id,target_id)
    else: return await c.answer('Неизвестное действие')
    await store.audit('panel_'+action,c.from_user.id,{'user_id':target_id})
    await c.message.edit_reply_markup(reply_markup=None)
    await c.answer('Готово')

@dp.message(Command('ask'))
async def ask_cmd(m:Message):
    if not m.from_user or category_scope(m)=='forbidden': return
    from azella.extension_ui import answer_ai
    import sys
    await answer_ai(sys.modules[__name__],m,(m.text or '').partition(' ')[2].strip())

@dp.message(Command('schedulepost'))
async def schedulepost_cmd(m:Message):
    if not m.from_user or m.chat.id!=context_target() or not await is_admin(m.from_user.id,m.bot,m.chat.id): return
    args=(m.text or '').split()
    if len(args)!=3 or args[1] not in ('place','book','movie','series'):
        return await classified(m.answer('Формат: /schedulepost book 2026-10-15T18:00 (UTC). Только в соответствующей теме.'), 'protected')
    try: when=parse_when(args[2])
    except ValueError: return await classified(m.answer('Неверная дата.'), 'protected')
    if not datetime.now(timezone.utc)<when<datetime.now(timezone.utc)+timedelta(days=365): return await classified(m.answer('Дата должна быть в будущем (до 365 дней).'), 'protected')
    scope=category_scope(m)
    if scope not in (args[1], 'media' if args[1] in ('movie','series') else args[1]): return await classified(m.answer('Команда должна быть в нужной теме.'), 'protected')
    ident=await store.schedule_post(args[1],m.chat.id,m.message_thread_id or 0,when.strftime('%Y-%m-%d %H:%M:%S'),m.from_user.id)
    await store.audit('schedule_created',m.from_user.id,{'id':ident,'category':args[1]})
    await classified(m.answer(f'Подборка #{ident} запланирована на {when:%Y-%m-%d %H:%M} UTC.'), 'protected')

async def scheduler(bot):
    while True:
        try:
            from azella.access_ui import engine_for,subscription_tick
            await subscription_tick(engine_for(__import__('sys').modules[__name__]),bot)
            await navigator.purge()
            from azella.sticker_ui import get_service as get_sticker_service
            await asyncio.to_thread(get_sticker_service(__import__('sys').modules[__name__]).purge_staging)
            from azella.documents import DocumentStore
            await asyncio.to_thread(DocumentStore(store.path).purge)
            from azella.companion_storage import CompanionStore
            await asyncio.to_thread(CompanionStore(store.path).purge)
            from azella import modules
            from azella.organizer import reminders as personal_reminders
            await personal_reminders(store.path,bot)
            if await asyncio.to_thread(modules.enabled,'publishing',store.path,TARGET_CHAT_ID):
                await run_due(store, bot, TARGET_CHAT_ID, await active_topics())
            from azella.features import reminders
            if await asyncio.to_thread(modules.enabled,'reminders',store.path,TARGET_CHAT_ID):
                await reminders(store,bot,await active_topics(),TARGET_CHAT_ID)
            if group_workspaces:
                from azella.group_workspaces import groups
                for group in await asyncio.to_thread(groups,root_store.path,TARGET_CHAT_ID):
                    if group['scope']==TARGET_CHAT_ID or not group['document']['active']:continue
                    async with group_workspaces.activate(group['scope']) as workspace:
                        if 'cleanup_task' not in workspace:workspace['cleanup_task']=asyncio.create_task(workspace['cleanup'].run(bot),name='cleanup:'+str(group['scope']))
                        if await asyncio.to_thread(modules.enabled,'publishing',store.path,group['scope']):await run_due(store,bot,group['scope'],await active_topics())
                        if await asyncio.to_thread(modules.enabled,'reminders',store.path,group['scope']):await reminders(store,bot,await active_topics(),group['scope'])
            from azella.workspace_rules import tick as workspace_rules
            await workspace_rules(root_store.path,bot,TARGET_CHAT_ID)
        except Exception as exc:
            from azella.error_details import safe_error
            logging.warning('Scheduler iteration failed: %s',safe_error(exc))
        await asyncio.sleep(60)

from aiogram import BaseMiddleware
class AccessMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        global TOPICS
        message=getattr(event,'message',None) if isinstance(event,CallbackQuery) else event
        chat=getattr(message,'chat',None)
        if chat and chat.type != 'private' and chat.id != globals().get('context_target',lambda:TARGET_CHAT_ID)():
            return None
        if chat and chat.id == TARGET_CHAT_ID:
            TOPICS = await active_topics()
        return await handler(event,data)

class AntiSpamMiddleware(BaseMiddleware):
    """Optional, fail-closed enforcement for the allowlisted group only.

    Never punishes administrators, other chats, commands, or bot messages.
    The first two flood incidents create warnings; third triggers a timed mute.
    """
    async def __call__(self, handler, event, data):
        if not isinstance(event, Message) or not event.from_user or event.from_user.is_bot:
            return await handler(event, data)
        if not context_target() or event.chat.id != context_target():
            return await handler(event, data)
        if (event.text or '').startswith('/'):
            return await handler(event, data)
        if await store.setting('antispam_enabled', 'false') != 'true':
            return await handler(event, data)
        if await is_admin(event.from_user.id, event.bot, event.chat.id):
            return await handler(event, data)
        if not flood_guard.exceeded(event.chat.id, event.from_user.id):
            return await handler(event, data)
        try:
            count = await store.add_warning(event.chat.id, event.from_user.id, 0, 'Автоматически: флуд')
            await store.audit('antispam_flood', 0, {'user_id': event.from_user.id, 'count_30d': count})
            if warning_action(count) == 'mute' and await bot_can_restrict(event.bot, event.chat.id):
                await event.bot.restrict_chat_member(event.chat.id, event.from_user.id,
                    permissions=ChatPermissions(can_send_messages=False),
                    until_date=datetime.now(timezone.utc)+timedelta(minutes=60))
            else:
                await classified(event.answer('🌸 Слишком много сообщений. Предупреждение за флуд.'), 'protected')
        except Exception as exc:
            logging.warning('Antispam enforcement failed: %s',type(exc).__name__)
        return None

from azella.access_ui import install as install_private_access
install_private_access(__import__('sys').modules[__name__])
dp.message.outer_middleware(WorkspaceMiddleware(__import__('sys').modules[__name__]))
dp.callback_query.outer_middleware(WorkspaceMiddleware(__import__('sys').modules[__name__]))
dp.edited_message.outer_middleware(WorkspaceMiddleware(__import__('sys').modules[__name__]))
dp.message.outer_middleware(PinProtectionMiddleware())
dp.message.outer_middleware(AccessMiddleware())
dp.message.outer_middleware(AntiSpamMiddleware())
dp.callback_query.outer_middleware(AccessMiddleware())
dp.edited_message.outer_middleware(PinProtectionMiddleware())
dp.edited_message.outer_middleware(AccessMiddleware())
dp.edited_message.outer_middleware(AntiSpamMiddleware())
from azella.organizer_ui import ModuleMiddleware,CommandAccessMiddleware,install as install_organizer
dp.message.middleware(ModuleMiddleware(lambda:store.path))
dp.callback_query.middleware(ModuleMiddleware(lambda:store.path))
dp.message.middleware(CommandAccessMiddleware(__import__('sys').modules[__name__]))
dp.callback_query.middleware(CommandAccessMiddleware(__import__('sys').modules[__name__]))
from azella.workspace_menu import install as install_workspace_menu
install_workspace_menu(__import__('sys').modules[__name__])
install_organizer(_sys.modules[__name__] if '_sys' in globals() else __import__('sys').modules[__name__])  # noqa: F821

@dp.errors()
async def safe_update_error(event):
    logging.error('Update handler failed: %s', type(event.exception).__name__)
    try:
        from azella.features import Features
        await Features(store.path).call('error_count')
    except Exception:pass
    try:
        callback = event.update.callback_query
        if callback:
            await callback.answer('Не удалось выполнить действие. Попробуй позже.', show_alert=True)
        elif event.update.message:
            await classified(event.update.message.answer('Не удалось выполнить действие. Попробуй позже.'), 'protected')
    except Exception:
        pass
    return True


async def main():
    global avatar_manager, cleanup_manager, group_workspaces, root_store
    root_store=getattr(store,'root',store)
    Path(PATH).parent.mkdir(parents=True,exist_ok=True)
    bot = None
    connected = False
    tasks = []
    with process_lock(Path(PATH).parent / '.azella-runtime.lock'):
        try:
            bot = Bot(TOKEN)
            await bot.me()
            await store.connect()
            connected = True
            await store.init_v7()
            from azella.platform_access import AccessEngine
            await asyncio.to_thread(AccessEngine(root_store.path,OWNER_ID).initialize)
            group_workspaces=Workspaces(root_store,TARGET_CHAT_ID)
            from azella import recipe_ui
            await asyncio.to_thread(recipe_ui.initialize,store.path)
            recipe_ui.install(_sys.modules[__name__])
            from azella_core.api.telegram import build_router as build_core_router
            dp.include_router(build_core_router())
            from azella.rag_ui import build_rag_router
            dp.include_router(build_rag_router(_sys.modules[__name__]))
            from azella.document_ui import build_document_router
            dp.include_router(build_document_router(store.path))
            from azella.image_ui import build_image_router
            dp.include_router(build_image_router(store))
            from azella.voice_ui import build_voice_router
            dp.include_router(build_voice_router(store))
            from azella.reformatter_ui import install as install_reformatter
            install_reformatter(_sys.modules[__name__])
            from azella.automation_bridge import install as install_automation
            install_automation(dp, tasks, bot)  # optional; last, so existing commands keep precedence
            from azella.sticker_ui import get_service as get_sticker_service
            if await store.setting('stickers_enabled','false') == 'true':
                tasks.extend(await get_sticker_service(_sys.modules[__name__]).resume(bot))
            cleanup_manager = CleanupProxy(CleanupManager(root_store, TARGET_CHAT_ID, active_topics))
            from azella.cleanup_ui import install as install_cleanup_ui
            install_cleanup_ui(_sys.modules[__name__])
            bot.session.middleware.register(TrackingMiddleware(cleanup_manager))
            from azella.bot_commands import synchronize as synchronize_commands, worker as command_menu_worker
            menu_state=await synchronize_commands(bot,root_store.path,OWNER_ID,TARGET_CHAT_ID or None,ADMINS)
            if menu_state['status']!='ok':logging.warning('Command menu synchronization incomplete; retrying in background')
            tasks.append(asyncio.create_task(command_menu_worker(bot,root_store.path,OWNER_ID,TARGET_CHAT_ID or None,ADMINS,initial_signature=menu_state.get('signature') if menu_state['status']=='ok' else None),name='command-menus'))
            avatar_task = None
            try:
                avatar_manager = AvatarManager(AvatarCalendar(), store, TARGET_CHAT_ID, ADMINS)
                avatar_task = asyncio.create_task(avatar_manager.run(bot), name="avatars")
                tasks.append(avatar_task)
            except Exception as exc:
                logging.warning('Avatar configuration failed: %s', type(exc).__name__)
                await store.audit('avatar_configuration_error', None, {'error': type(exc).__name__})
            cleanup_task = asyncio.create_task(cleanup_manager.run(bot), name="cleanup")
            tasks.append(cleanup_task)
            from azella.runtime_health import worker as runtime_health_worker
            tasks.append(asyncio.create_task(runtime_health_worker(PATH),name='runtime-health'))
            from azella_core.api.client import heartbeat_worker as core_heartbeat
            tasks.append(asyncio.create_task(core_heartbeat(),name='core-heartbeat'))
            task=asyncio.create_task(scheduler(bot), name="scheduler")
            tasks.append(task)
            if os.getenv('STUDIO_DATABASE_URL') and os.getenv('STUDIO_SYNC_ENABLED','true')=='true':
                from azella.studio.repository import Repository
                from azella.studio.sync import sync_worker
                studio_repo=Repository(os.environ['STUDIO_DATABASE_URL'])
                tasks.append(asyncio.create_task(sync_worker(studio_repo,PATH),name='studio-sync'))
            if os.getenv('STUDIO_DATABASE_URL') and os.getenv('STUDIO_PUBLISHING_ENABLED','false')=='true':
                from azella.studio.repository import Repository
                from azella.catalog_publishing import worker as catalog_publishing_worker
                publishing_repo=Repository(os.environ['STUDIO_DATABASE_URL'])
                await asyncio.to_thread(publishing_repo.migrate)
                tasks.append(asyncio.create_task(catalog_publishing_worker(publishing_repo,bot),name='catalog-publishing'))
            await supervise(dp, bot, tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                if group_workspaces:await group_workspaces.close()
                group_workspaces=None
                cleanup_manager=None
                avatar_manager=None
                if connected:
                    await store.close()
            finally:
                if bot is not None:
                    await bot.session.close()

# A child router handles only explicit extension commands/callbacks. Natural AI
# messages enter through middleware after existing access/anti-spam checks.
from azella.extension_ui import install as install_extensions
import sys as _sys
install_extensions(_sys.modules[__name__])
from azella.role_ui import install as install_roles
install_roles(_sys.modules[__name__])
from azella.sticker_ui import install as install_stickers
install_stickers(_sys.modules[__name__])

from azella.publishing_ui import install as install_publishing
install_publishing(_sys.modules[__name__])
from azella.owner_panel import install as install_owner_panel
install_owner_panel(_sys.modules[__name__])

if __name__=='__main__':
    logging.basicConfig(level=logging.INFO)
    # HTTP request URLs can contain provider API keys; retain warnings/errors only.
    logging.getLogger('httpx').setLevel(logging.WARNING)
    logging.getLogger('httpcore').setLevel(logging.WARNING)
    for handler in logging.getLogger().handlers:
        handler.addFilter(PrivateLogFilter())
    if not TOKEN:
        raise SystemExit('Configuration error: set BOT_TOKEN in .env')
    if not OWNER_ID:
        raise SystemExit('Configuration error: set OWNER_ID in .env')
    try:
        asyncio.run(main())
    except (TokenValidationError, TelegramUnauthorizedError):
        raise SystemExit('Telegram rejected BOT_TOKEN. Check the token in .env') from None
    except Exception as exc:
        logging.error('AZELLA stopped: %s',type(exc).__name__)
        raise SystemExit(1) from None
