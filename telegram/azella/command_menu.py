"""Public command presentation; registration happens only during bot startup."""
from aiogram.types import (BotCommand, BotCommandScopeDefault,
    BotCommandScopeAllPrivateChats, BotCommandScopeAllGroupChats,
    BotCommandScopeAllChatAdministrators, BotCommandScopeChat,
    BotCommandScopeChatAdministrators, BotCommandScopeChatMember, MenuButtonCommands,
    InlineKeyboardButton, InlineKeyboardMarkup)

PUBLIC_COMMANDS = (
    ('start', '🌸 Начать'), ('hub','🗂 Моё пространство'),('capture','📥 Сохранить сообщение'),('note','📝 Заметка'),('task','☑️ Задача'),('remind','⏰ Напоминание'),('find','🔎 Найти везде'),('choose','🎯 Подобрать занятие'), ('menu', '🏠 Меню'), ('azella', '✨ AI и рецепты'), ('search', '🔎 Поиск'), ('s', '🔎 Короткий поиск'),
    ('random', '🎲 Случайное'), ('do', '🎲 Чем заняться'), ('yesno', '🤔 Да / нет / возможно'), ('dice', '🎲 Кубик'), ('decide', '🤔 Случайный ответ'),
    ('lists', '📋 Мои списки'), ('recipes', '🍳 Рецепты'),
    ('ingredients', '🥕 По ингредиентам'), ('settings', '⚙️ Настройки'),
    ('myrequests', '📨 Мои заявки'),
    ('documents', '📄 Документы'), ('document_search', '🔎 Поиск по документам'),
    ('document_answer', '📄 Ответ по документам'), ('documents_forget', '🗑 Удалить документы'), ('photo', '📷 Анализ фото'), ('voice','🎙 Расшифровать голосовое'),
    ('forget_me', '🗑 Удалить память'), ('cancel', '↩️ Отмена'),
    ('favorites', '⭐ Избранное'), ('profile', '👤 Профиль'), ('help', '❔ Помощь'),
)
# Presentation only: all existing handlers and private menus remain available.
GROUP_COMMANDS = tuple((name, dict(PUBLIC_COMMANDS)[name]) for name in
    ('start', 'menu', 's', 'random', 'recipes', 'do', 'capture', 'help'))
GROUP_ADMIN_COMMANDS = (('admin', '⚙️ Администрирование'),
    ('review', '📨 Очередь заявок'), ('cleanup', '🧹 Очистка сообщений'),('publish','📣 Публикации в группу'))
COMMAND_LANGUAGES = ('ru', 'en', 'lv')


async def clear_group_languages(bot, scope):
    """Remove the app's historical localized overrides before using its fallback."""
    for language in COMMAND_LANGUAGES:
        await bot.delete_my_commands(scope=scope, language_code=language)


HELP = {
    'home': '🌸 Azella — твой помощник в My Space!\n\nЯ помогу найти фильмы, книги, места и рецепты, сохранить понравившееся и поделиться рекомендациями.',
    'search': '🔎 Напиши название, жанр, город или ингредиент: /s борщ или /search комедия. Можно нажать «Поиск» и отправить запрос обычным сообщением. Регистр букв не имеет значения.',
    'media': '🎬 Ищи фильм или сериал через /search. В карточке доступны год, жанры, описание и рейтинг, если они известны. /random — случайная рекомендация.',
    'books': '📚 Ищи по названию, автору или жанру: /search фантастика. ⭐ сохраняет книгу в избранное.',
    'places': '📍 Ищи по названию, городу или интересам: /search море. Проверенная ссылка Google Maps доступна в карточке.',
    'recipes': '🍳 Ищи рецепты по названию или продуктам: /recipes борщ, /ingredients курица, картофель, лук. В личке также доступен поиск по обычному сообщению.',
    'add': '➕ Отправь рекомендацию в соответствующую тему форума. Заявка проходит модерацию. /myrequests — состояние заявок. Существующая команда /add позволяет администраторам создать карточку.',
    'favorites': '⭐ Нажми кнопку избранного под карточкой. /favorites — сохранённые записи.',
    'faq': '❓ Бот отвечает в личном чате и разрешённых темах My Space. Отправляй короткие команды: /menu, /do, /yesno. Для их доставки в группе бот должен быть администратором либо иметь выключенный Privacy Mode. Список команд Telegram может сам добавлять имя бота; вид этого списка задаёт Telegram. Постоянные публикации каталога не удаляются при просмотре.',
}
SECTIONS = (('🔎 Как искать','search'), ('🎬 Фильмы и сериалы','media'),
    ('📚 Книги','books'), ('📍 Места','places'), ('🍳 Рецепты','recipes'), ('➕ Как добавить запись','add'),
    ('⭐ Избранное','favorites'), ('❓ Частые вопросы','faq'))


def help_view(section='home'):
    if section not in HELP:
        raise ValueError('Unknown help section')
    rows = [[InlineKeyboardButton(text=label,callback_data='help:'+key)]
            for label,key in SECTIONS] if section=='home' else [
                [InlineKeyboardButton(text='◀️ Назад',callback_data='help:home')]]
    rows.append([InlineKeyboardButton(text='🏠 Главное меню',callback_data='help:menu')])
    return HELP[section], InlineKeyboardMarkup(inline_keyboard=rows)


OWNER_COMMANDS = (
    ('panel', 'Расширенное меню'), ('system_settings', 'Системные параметры'), ('setcfg', 'Системные настройки'), ('audit', 'Журнал действий'),
    ('roles', 'Управление ролями'), ('fullcheck', 'Полная диагностика'),
)
OWNER_ONLY_NAMES = frozenset(name for name, _ in OWNER_COMMANDS)


def _commands(entries):
    """Validate before contacting Telegram; command names never include @bot."""
    import re

    merged = dict(entries)
    if len(merged) > 100:
        raise ValueError('Telegram accepts at most 100 commands per scope')
    for name, description in merged.items():
        if not isinstance(name, str) or not re.fullmatch(r'[a-z0-9_]{1,32}', name):
            raise ValueError('Invalid Telegram command name')
        if not isinstance(description, str) or not 1 <= len(description) <= 256:
            raise ValueError('Invalid Telegram command description')
    return [BotCommand(command=c, description=d) for c, d in merged.items()]


async def register_commands(bot, admin_commands, *, owner_id=None, target_chat_id=None):
    """Register bare names; Telegram itself may display @username in groups.

    Menus are presentation only: handlers must enforce permissions independently.
    Repeated startup calls replace the same scopes without accumulating entries.
    """
    admin_commands = list(admin_commands)
    public = _commands(PUBLIC_COMMANDS)
    # Validate the whole input before any request, including hidden commands.
    _commands([
        *PUBLIC_COMMANDS,
        *((c, d) for c, d in admin_commands if c not in OWNER_ONLY_NAMES),
        *PUBLIC_COMMANDS,
    ])
    group = _commands(GROUP_COMMANDS)
    admin = _commands([*GROUP_COMMANDS, *GROUP_ADMIN_COMMANDS])
    owner = _commands([*PUBLIC_COMMANDS, *admin_commands, *OWNER_COMMANDS, *PUBLIC_COMMANDS])
    for scope in (BotCommandScopeDefault(), BotCommandScopeAllPrivateChats()):
        await bot.set_my_commands(public, scope=scope)
    await bot.set_my_commands(group, scope=BotCommandScopeAllGroupChats())
    await bot.set_my_commands(admin, scope=BotCommandScopeAllChatAdministrators())
    if target_chat_id is not None:
        await bot.set_my_commands(group, scope=BotCommandScopeChat(chat_id=target_chat_id))
        await bot.set_my_commands(admin, scope=BotCommandScopeChatAdministrators(chat_id=target_chat_id))
    scopes=[BotCommandScopeAllGroupChats(),BotCommandScopeAllChatAdministrators()]
    if target_chat_id is not None:
        scopes.extend((BotCommandScopeChat(chat_id=target_chat_id),BotCommandScopeChatAdministrators(chat_id=target_chat_id)))
    for scope in scopes:await clear_group_languages(bot,scope)
    if owner_id is not None:
        await bot.set_my_commands(owner, scope=BotCommandScopeChat(chat_id=owner_id))
        if target_chat_id is not None:
            scope=BotCommandScopeChatMember(chat_id=target_chat_id,user_id=owner_id)
            await bot.delete_my_commands(scope=scope)
            await clear_group_languages(bot,scope)
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
