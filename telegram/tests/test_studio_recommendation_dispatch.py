from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from azella import extension_ui, modules
from azella.studio import recommendations


async def test_disabled_library_skips_studio(monkeypatch, tmp_path):
    module_enabled = Mock(return_value=False)
    monkeypatch.setattr(modules, 'enabled', module_enabled)
    monkeypatch.setenv('STUDIO_DATABASE_URL', 'unused-test-database')
    app = SimpleNamespace(store=SimpleNamespace(path=tmp_path / 'catalog.sqlite3'))
    message = SimpleNamespace(chat=SimpleNamespace(id=-42, type='supergroup'))

    assert await recommendations.bot_answer(app, message, 'посоветуй фильм') is False
    module_enabled.assert_called_once_with('library', app.store.path, message.chat.id)


async def test_group_recipe_flag_is_checked_before_studio(monkeypatch, tmp_path):
    monkeypatch.setattr(modules, 'enabled', Mock(return_value=True))
    recipe_enabled = AsyncMock(return_value=False)
    monkeypatch.setattr(extension_ui, 'enabled', recipe_enabled)
    monkeypatch.setenv('STUDIO_DATABASE_URL', 'unused-test-database')
    app = SimpleNamespace(
        store=SimpleNamespace(path=tmp_path / 'catalog.sqlite3'),
        category_scope=lambda message: 'recipe',
    )
    message = SimpleNamespace(chat=SimpleNamespace(id=-42, type='supergroup'))

    assert await recommendations.bot_answer(app, message, 'покажи рецепт') is False
    recipe_enabled.assert_awaited_once_with(app, 'recipes')
