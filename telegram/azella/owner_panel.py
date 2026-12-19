"""Owner-only advanced menu: every setting, tool and command reachable by buttons.

Opens from the private home menu («🛠 Расширенное меню»), from /panel and from
/system_settings. Settings are grouped by category, each with a plain-language
description, current value and buttons for allowed values. The same validation,
safety locks and audit log as /setcfg apply, so nothing here can set a value the
command could not.
"""

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup

from azella.cleanup import classified
from azella.features import FLAGS
from azella.settings import DEFAULTS, valid_setting

PREFIX = 'own:'
ENTRY_LABEL = '🛠 Расширенное меню'

# Values that cannot be enabled from the panel (same rule as /setcfg).
LOCKED = {
    ('auto_delete', 'true'): 'Автоудаление заблокировано до проверки резервных копий и восстановления.',
    ('auto_publish', 'true'): 'Автопубликация заблокирована до проверки качества источников.',
}
# Values that ask for one more confirmation before saving.
CONFIRM = {
    ('ai_paid_enabled', 'true'): 'Включить платные вызовы ИИ? Расход ограничен дневным и месячным бюджетом.',
    ('ai_enabled', 'true'): 'Включить внешний ИИ? Ему будут уходить вопросы пользователей.',
}

MODULE_LABELS = {
    'recipes': 'Рецепты', 'kitchen': 'Моя кухня', 'shopping': 'Список покупок',
    'recommendations': 'Рекомендации', 'mealplan': 'План питания', 'polls': 'Голосования',
    'events': 'События', 'reminders': 'Напоминания', 'reviews': 'Отзывы',
    'achievements': 'Достижения', 'multilingual': 'Несколько языков', 'ai_metrics': 'Метрики ИИ',
    'recipe_import': 'Импорт рецептов', 'ai_quick': 'Быстрые ответы ИИ',
    'substitutions': 'Замена ингредиентов', 'stickers': 'Стикеры',
}

USD = 1_000_000  # settings store money in micro-dollars


def _usd(value):
    amount = int(value) / USD
    return f'${amount:g}'


# key -> (label, description, presets or None for on/off, formatter)
SETTINGS = {
    'moderation': ('Модерация заявок', 'Новые карточки ждут проверки администратора перед публикацией.', None, None),
    'auto_publish': ('Автопубликация', 'Публиковать проверенные карточки без ручного одобрения. Сейчас заблокирована.', None, None),
    'safe_auto_publish': ('Безопасная автопубликация', 'Публиковать сразу только полностью проверенные карточки из надёжных источников.', None, None),
    'block_duplicates': ('Блокировать дубли', 'Не принимать карточку, если такая уже есть в каталоге.', None, None),
    'daily_media_limit': ('Лимит заявок в день', 'Сколько карточек один участник может прислать за 24 часа (0 — без заявок).', ('0', '1', '2', '3', '5', '10', '20'), None),
    'admin_notifications': ('Уведомления админам', 'Писать администраторам о новых заявках и изменениях каталога.', None, None),
    'auto_delete': ('Автоудаление', 'Удалять старые сообщения бота по расписанию. Сейчас заблокировано.', None, None),
    'catalog_enrichment': ('Дополнение карточек', 'Подтягивать недостающие поля (год, жанр, описание) из открытых источников.', None, None),
    'antispam_enabled': ('Антиспам', 'Предупреждать и временно мутить флуд в группе. Админов не трогает.', None, None),
    'ai_enabled': ('Внешний ИИ', 'Отвечать на вопросы через подключённую модель.', None, None),
    'ai_paid_enabled': ('Платные модели', 'Разрешить платные вызовы ИИ в пределах бюджета.', None, None),
    'ai_user_daily_limit': ('Вопросов ИИ на человека', 'Сколько вопросов ИИ один участник может задать за сутки.', ('1', '3', '5', '10', '20', '50', '100'), None),
    'ai_global_daily_limit': ('Вопросов ИИ всего', 'Общий дневной лимит вопросов ИИ на весь бот.', ('10', '20', '50', '100', '200', '500', '1000'), None),
    'ai_daily_budget_microusd': ('Бюджет ИИ в день', 'Максимум трат на ИИ за сутки. 0 — платные вызовы не идут.', tuple(str(x * USD // 100) for x in (0, 10, 50, 100, 200, 500)), _usd),
    'ai_monthly_budget_microusd': ('Бюджет ИИ в месяц', 'Максимум трат на ИИ за месяц. 0 — платные вызовы не идут.', tuple(str(x * USD) for x in (0, 1, 5, 10, 20, 50)), _usd),
    'ai_warning_low': ('Первое предупреждение', 'Предупредить, когда израсходован этот процент бюджета.', ('25', '50', '60', '70'), lambda v: v + '%'),
    'ai_warning_high': ('Второе предупреждение', 'Второе предупреждение при этом проценте бюджета.', ('75', '80', '90', '95'), lambda v: v + '%'),
    'ai_input_microusd_per_million': ('Цена входа (1M токенов)', 'Цена провайдера за миллион входных токенов, для учёта расходов.', tuple(str(x * USD // 100) for x in (0, 10, 25, 50, 100, 300)), _usd),
    'ai_output_microusd_per_million': ('Цена выхода (1M токенов)', 'Цена провайдера за миллион выходных токенов, для учёта расходов.', tuple(str(x * USD // 100) for x in (0, 40, 100, 200, 400, 1500)), _usd),
}
for _flag in FLAGS:
    SETTINGS[_flag + '_enabled'] = (MODULE_LABELS.get(_flag, _flag), f'Модуль «{MODULE_LABELS.get(_flag, _flag)}» для участников.', None, None)

CATEGORIES = (
    ('publish', '📝 Публикация и модерация', ('moderation', 'safe_auto_publish', 'auto_publish', 'block_duplicates', 'daily_media_limit', 'admin_notifications')),
    ('catalog', '🗂 Каталог', ('catalog_enrichment',)),
    ('safety', '🛡 Безопасность и очистка', ('antispam_enabled', 'auto_delete')),
    ('ai', '🤖 ИИ и лимиты', ('ai_enabled', 'ai_paid_enabled', 'ai_user_daily_limit', 'ai_global_daily_limit')),
    ('budget', '💰 Бюджет ИИ', ('ai_daily_budget_microusd', 'ai_monthly_budget_microusd', 'ai_warning_low', 'ai_warning_high', 'ai_input_microusd_per_million', 'ai_output_microusd_per_million')),
    ('modules', '🧩 Модули', tuple(flag + '_enabled' for flag in FLAGS)),
)
CATEGORY_BY_KEY = {key: cid for cid, _, keys in CATEGORIES for key in keys}

# Tools run existing handlers with a synthetic command text.
TOOLS = (
    ('stats', '📊 Статистика каталога', 'stats', '/stats'),
    ('fullcheck', '🔍 Полная проверка каталога', 'fullcheck_cmd', '/fullcheck'),
    ('review', '🗂 Очередь заявок', 'review_queue', '/review'),
    ('changes', '✏️ Изменения каталога', 'catalog_changes_cmd', '/catalog_changes'),
    ('audit', '📋 Журнал действий', 'audit_cmd', '/audit'),
    ('cleanup', '🧹 Статус очистки', 'cleanup_command', '/cleanup_status'),
    ('trash', '🗑 Корзина', 'trash_cmd', '/trash'),
    ('topics', '🧵 Темы группы', 'topic_list', '/topics'),
)
TOOL_BY_ID = {tid: (label, handler, text) for tid, label, handler, text in TOOLS}

# Argument formats for commands that take them. Shown in the command reference.
ARGS = {
    'search': '/search запрос — например /search дюна', 's': '/s запрос',
    'note': '/note текст', 'task': '/task текст', 'remind': '/remind МИНУТЫ текст · /remind edit ID ДАТА ДНИ · /remind move ID МИНУТЫ · /remind cancel ID',
    'find': '/find запрос', 'choose': '/choose МИНУТЫ место настроение — например /choose 30 дома отдых',
    'hub': '/hub ID · /hub inbox · /hub newlist Название · /hub share СПИСОК TELEGRAM_ID · /hub export · /hub erase',
    'filter': '/filter genre=Драма from=2000 sort=year · для мест: /filter country=Латвия free=yes',
    'recommend': '/recommend категория (movie, series, book, place, recipe)',
    'recipes': '/recipes запрос', 'ingredients': '/ingredients продукт, продукт',
    'language': '/language ru|lv|en', 'rate': '/rate ID 1-5 текст',
    'forget_me': '/forget_me confirm',
    'setlimit': '/setlimit USER_ID N — N от 0 до 100 заявок за 24 часа',
    'ban': 'ответом на сообщение: /ban', 'kick': 'ответом на сообщение: /kick',
    'mute': 'ответом на сообщение: /mute МИНУТЫ', 'unmute': 'ответом на сообщение: /unmute',
    'unban': '/unban USER_ID', 'restore': '/restore ID',
    'catalog_edit': '/catalog_edit ITEM_ID [place|book|movie|series]', 'catalog_enrich': '/catalog_enrich ITEM_ID',
    'bindtopic': '/bindtopic place|media|book|recipe — в нужной теме группы',
    'schedulepost': '/schedulepost book 2026-10-15T18:00 — время UTC, в соответствующей теме',
    'ideas': '/ideas НОМЕР ТЕКСТ · /ideas reset',
    'avatar_preview': '/avatar_preview [ID]', 'avatar_set': '/avatar_set ID',
    'roles': '/roles USER_ID USER|MODERATOR|ADMIN', 'setcfg': '/setcfg ключ значение — проще через «Настройки» здесь',
    'cleanup_settings': '/cleanup_settings [ключ значение]',
}
AUDIENCES = (('users', '👥 Участники'), ('admins', '🛡 Админы'), ('owner', '👑 Владелец'))
PAGE = 20


def markup(rows):
    return Markup(inline_keyboard=[[Button(text=t, callback_data=PREFIX + d) for t, d in row] for row in rows])


def nav(back='root'):
    return [('◀️ Назад', back), ('🏠 Меню', 'home')]


def show_value(key, value):
    meta = SETTINGS.get(key)
    if not meta or meta[2] is None:
        return '✅ вкл.' if value == 'true' else '❌ выкл.'
    return meta[3](value) if meta[3] else value


def root_view():
    text = ('🛠 Расширенное меню владельца\n\n'
            'Все настройки и инструменты бота по разделам. '
            'Нажми раздел — увидишь, что каждая настройка делает, и сможешь поменять её кнопкой.')
    rows = [[(label, 'cat:' + cid)] for cid, label, _ in CATEGORIES]
    rows.append([('🧰 Инструменты', 'tools'), ('📖 Команды и аргументы', 'cmds:users:0')])
    rows.append([('🏠 Меню', 'home')])
    return text, markup(rows)


def category_view(cid, values):
    found = next((c for c in CATEGORIES if c[0] == cid), None)
    if not found:
        return root_view()
    _, label, keys = found
    lines = [label, '']
    rows = []
    for key in keys:
        name, description, presets, _ = SETTINGS[key]
        value = values.get(key, DEFAULTS[key])
        lines.append(f'• {name}: {show_value(key, value)}\n  {description}')
        if presets is None:
            target = 'false' if value == 'true' else 'true'
            icon = '🔒' if (key, target) in LOCKED else ('✅' if value == 'true' else '❌')
            rows.append([(f'{icon} {name}', f'set:{key}:{target}')])
        else:
            rows.append([(f'✏️ {name}: {show_value(key, value)}', 'key:' + key)])
    rows.append(nav())
    return '\n'.join(lines), markup(rows)


def key_view(key, value):
    name, description, presets, _ = SETTINGS[key]
    text = f'{name}\n\n{description}\n\nСейчас: {show_value(key, value)}\nВыбери новое значение:'
    buttons = [((('• ' if p == value else '') + show_value(key, p)), f'set:{key}:{p}') for p in presets]
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    rows.append(nav('cat:' + CATEGORY_BY_KEY.get(key, 'root')))
    return text, markup(rows)


def confirm_view(key, value):
    return CONFIRM[(key, value)], markup([[('✅ Да, включить', f'ok:{key}:{value}'), ('Отмена', 'cat:' + CATEGORY_BY_KEY[key])]])


def tools_view():
    text = '🧰 Инструменты\n\nОтчёты открываются отдельным сообщением. Ничего не удаляется и не публикуется без подтверждения.'
    rows = [[(label, 'run:' + tid)] for tid, label, _, _ in TOOLS]
    rows.append(nav())
    return text, markup(rows)


def commands_view(catalog, audience, page):
    entries = [v for v in catalog.values() if v.get('audience') == audience]
    entries.sort(key=lambda v: v['name'])
    pages = max(1, (len(entries) + PAGE - 1) // PAGE)
    page = min(max(0, page), pages - 1)
    title = dict(AUDIENCES)[audience]
    lines = [f'📖 Команды — {title} (стр. {page + 1}/{pages})', '']
    for entry in entries[page * PAGE:(page + 1) * PAGE]:
        line = f"/{entry['name']} — {entry['description']}"
        if entry['name'] in ARGS:
            line += f"\n   ↳ {ARGS[entry['name']]}"
        lines.append(line)
    tabs = [(('• ' if aid == audience else '') + label, f'cmds:{aid}:0') for aid, label in AUDIENCES]
    pager = []
    if page:
        pager.append(('← Назад', f'cmds:{audience}:{page - 1}'))
    if page + 1 < pages:
        pager.append(('Далее →', f'cmds:{audience}:{page + 1}'))
    rows = [tabs] + ([pager] if pager else []) + [nav()]
    return '\n'.join(lines)[:4000], markup(rows)


async def current_values(store, keys):
    return {key: await store.setting(key, DEFAULTS[key]) for key in keys}


async def apply_setting(app, actor, key, value):
    """Validate, enforce locks, save and audit. Returns an error text or None."""
    if key not in SETTINGS or not valid_setting(key, value):
        return 'Недопустимое значение.'
    if (key, value) in LOCKED:
        return LOCKED[(key, value)]
    await app.store.set_setting(key, value)
    await app.store.audit('setting_changed', actor, {'key': key, 'value': value, 'via': 'owner_panel'})
    return None


async def edit(message, text, buttons):
    try:
        return await classified(message.edit_text(text, reply_markup=buttons, parse_mode=None), 'protected')
    except TelegramBadRequest as exc:
        if 'message is not modified' in str(exc).lower():
            return None
        return await classified(message.answer(text, reply_markup=buttons, parse_mode=None), 'protected')


def install(app):
    router = Router(name='azella_owner_panel')

    async def allowed(user, chat):
        return chat.type == 'private' and chat.id == user.id and await app.is_owner(user.id)

    @router.message(Command('panel'))
    async def panel(m):
        if not m.from_user or not await allowed(m.from_user, m.chat):
            return None
        text, buttons = root_view()
        return await classified(m.answer(text, reply_markup=buttons, parse_mode=None), 'protected')

    @router.callback_query(F.data.startswith(PREFIX))
    async def callback(c):
        m = c.message
        if not m or not await allowed(c.from_user, m.chat):
            return await c.answer('Нет доступа', show_alert=True)
        parts = (c.data or '')[len(PREFIX):].split(':')
        action = parts[0]
        if action == 'home':
            await c.answer()
            from azella.companion_ui import home
            return await home(app, m, actor=c.from_user.id, edit=True)
        if action == 'root':
            await c.answer()
            return await edit(m, *root_view())
        if action == 'cat' and len(parts) == 2:
            keys = next((k for cid, _, k in CATEGORIES if cid == parts[1]), ())
            await c.answer()
            return await edit(m, *category_view(parts[1], await current_values(app.store, keys)))
        if action == 'key' and len(parts) == 2 and parts[1] in SETTINGS and SETTINGS[parts[1]][2]:
            await c.answer()
            return await edit(m, *key_view(parts[1], await app.store.setting(parts[1], DEFAULTS[parts[1]])))
        if action in ('set', 'ok') and len(parts) == 3:
            key, value = parts[1], parts[2]
            if action == 'set' and (key, value) in CONFIRM:
                await c.answer()
                return await edit(m, *confirm_view(key, value))
            error = await apply_setting(app, c.from_user.id, key, value)
            if error:
                return await c.answer(error, show_alert=True)
            await c.answer('Сохранено ✓')
            cid = CATEGORY_BY_KEY[key]
            keys = next(k for i, _, k in CATEGORIES if i == cid)
            return await edit(m, *category_view(cid, await current_values(app.store, keys)))
        if action == 'tools':
            await c.answer()
            return await edit(m, *tools_view())
        if action == 'run' and len(parts) == 2 and parts[1] in TOOL_BY_ID:
            _, handler_name, text = TOOL_BY_ID[parts[1]]
            handler = getattr(app, handler_name, None)
            if handler is None:
                return await c.answer('Инструмент недоступен в этой сборке.', show_alert=True)
            await c.answer()
            proxy = m.model_copy(update={'from_user': c.from_user, 'text': text}).as_(c.bot)
            return await handler(proxy)
        if action == 'cmds' and len(parts) == 3 and parts[1] in dict(AUDIENCES) and parts[2].isdigit():
            from azella.bot_commands import CATALOG
            await c.answer()
            return await edit(m, *commands_view(CATALOG, parts[1], int(parts[2])))
        return await c.answer('Кнопка устарела')

    app.dp.include_router(router)
    app.owner_panel_view = root_view
    return router


def entry_button():
    return Button(text=ENTRY_LABEL, callback_data=PREFIX + 'root')
