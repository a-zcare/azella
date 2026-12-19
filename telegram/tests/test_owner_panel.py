from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from azella import owner_panel as panel
from azella.bot_commands import CATALOG
from azella.settings import DEFAULTS, valid_setting


def buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


def test_every_setting_is_in_exactly_one_category():
    listed = [key for _, _, keys in panel.CATEGORIES for key in keys]
    assert sorted(listed) == sorted(DEFAULTS)
    assert len(listed) == len(set(listed))
    assert set(panel.SETTINGS) == set(DEFAULTS)


def test_presets_are_valid_and_callbacks_fit_telegram_limit():
    for key, (_, _, presets, _) in panel.SETTINGS.items():
        for value in presets or ('true', 'false'):
            assert valid_setting(key, value), (key, value)
            assert len((panel.PREFIX + f'set:{key}:{value}').encode()) <= 64


def test_root_category_and_key_views():
    text, markup = panel.root_view()
    data = {b.callback_data for b in buttons(markup)}
    assert {'own:cat:' + cid for cid, _, _ in panel.CATEGORIES} <= data
    assert 'own:tools' in data and 'own:cmds:users:0' in data
    text, markup = panel.category_view('budget', {'ai_monthly_budget_microusd': '5000000'})
    assert 'Бюджет ИИ в месяц: $5' in text
    text, markup = panel.key_view('daily_media_limit', '2')
    assert any(b.text == '• 2' for b in buttons(markup))
    assert buttons(markup)[-2].callback_data == 'own:cat:publish'


def test_locked_values_show_lock():
    text, markup = panel.category_view('safety', {'auto_delete': 'false', 'antispam_enabled': 'true'})
    labels = [b.text for b in buttons(markup)]
    assert any(label.startswith('🔒') for label in labels)
    assert 'Антиспам: ✅ вкл.' in text


def test_command_reference_shows_arguments_and_pages():
    text, markup = panel.commands_view(CATALOG, 'admins', 0)
    assert '↳' in text
    for audience, _ in panel.AUDIENCES:
        text, _ = panel.commands_view(CATALOG, audience, 99)
        assert len(text) <= 4000


class Store:
    def __init__(self):
        self.values = {}
        self.audit = AsyncMock()

    async def setting(self, key, default=None):
        return self.values.get(key, default)

    async def set_setting(self, key, value):
        self.values[key] = value


@pytest.mark.asyncio
async def test_apply_setting_validates_locks_and_audits():
    app = SimpleNamespace(store=Store())
    assert await panel.apply_setting(app, 1, 'daily_media_limit', '5') is None
    assert app.store.values['daily_media_limit'] == '5'
    app.store.audit.assert_awaited_once()
    assert 'заблокировано' in await panel.apply_setting(app, 1, 'auto_delete', 'true')
    assert await panel.apply_setting(app, 1, 'daily_media_limit', '999') == 'Недопустимое значение.'
    assert await panel.apply_setting(app, 1, 'unknown', 'true') == 'Недопустимое значение.'
    assert 'auto_delete' not in app.store.values


class Dispatcher:
    def include_router(self, router):
        self.router = router


def make_app(owner=True):
    app = SimpleNamespace(store=Store(), dp=Dispatcher())
    app.is_owner = AsyncMock(return_value=owner)
    panel.install(app)
    handler = next(h for h in app.dp.router.callback_query.handlers)
    return app, handler.callback


def callback(data, private=True):
    chat = SimpleNamespace(id=7 if private else -100, type='private' if private else 'supergroup')
    message = SimpleNamespace(chat=chat, edit_text=AsyncMock(), answer=AsyncMock(), photo=None)
    return SimpleNamespace(data=data, message=message, from_user=SimpleNamespace(id=7), answer=AsyncMock(), bot=None)


@pytest.mark.asyncio
async def test_callbacks_toggle_confirm_and_deny():
    app, handle = make_app()
    c = callback('own:set:antispam_enabled:true')
    await handle(c)
    assert app.store.values['antispam_enabled'] == 'true'
    assert 'Антиспам: ✅ вкл.' in c.message.edit_text.call_args.args[0]

    c = callback('own:set:ai_paid_enabled:true')
    await handle(c)
    assert 'ai_paid_enabled' not in app.store.values
    assert 'Да, включить' in buttons(c.message.edit_text.call_args.kwargs['reply_markup'])[0].text
    await handle(callback('own:ok:ai_paid_enabled:true'))
    assert app.store.values['ai_paid_enabled'] == 'true'

    c = callback('own:set:auto_publish:true')
    await handle(c)
    assert c.answer.call_args.kwargs.get('show_alert') and 'auto_publish' not in app.store.values

    c = callback('own:root', private=False)
    await handle(c)
    c.message.edit_text.assert_not_awaited()

    stranger, handle_stranger = make_app(owner=False)
    c = callback('own:set:antispam_enabled:true')
    await handle_stranger(c)
    assert 'antispam_enabled' not in stranger.store.values
