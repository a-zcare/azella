"""Private navigation localization retains callback protocols and saved subsets."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from azella.companion_storage import CompanionStore
from azella.navigation import Navigator
from azella.storage import Storage


@pytest.fixture
async def browser(tmp_path):
    store = Storage(tmp_path / 'locale.db')
    await store.connect()
    yield Navigator(store)
    await store.close()


def message(user=1, chat=1):
    return SimpleNamespace(
        from_user=SimpleNamespace(id=user),
        chat=SimpleNamespace(id=chat, type='private' if chat > 0 else 'supergroup'),
        message_thread_id=None, message_id=33, photo=None,
        answer=AsyncMock(return_value=SimpleNamespace(message_id=33)),
        edit_text=AsyncMock(return_value=SimpleNamespace(message_id=33)))


def labels(call):
    return {button.text for row in call.kwargs['reply_markup'].inline_keyboard for button in row}


async def click(browser, m, token, action):
    await browser.store.db.execute('UPDATE navigation_sessions SET last_click=0 WHERE token=?', (token,))
    await browser.store.db.commit()
    callback = SimpleNamespace(data=f'ui:{token}:{action}', message=m,
                               from_user=m.from_user, answer=AsyncMock())
    await browser.callback(callback, {'book', 'recipe', 'place', 'movie', 'series'})
    return callback


async def test_russian_results_actions_and_restart(browser):
    heading,category,all_label,home='Результаты: 7','Рецепты','Все категории','🏠 Главное меню'
    favorite,done,shopping,back,saved='⭐ В избранное','👁 Отметить','🛒 В список покупок','Назад к результатам','Сохранено ✓'
    ids = [await browser.store.add('recipe', {'title':f'Soup {n}', 'ingredients':[{'name':'water','amount':'1','unit':'l'}]}) for n in range(7)]
    await browser.store.set_setting('shopping_enabled', 'true')
    m = message()
    token = await browser.create(m, categories={'recipe'})
    assert heading in m.answer.call_args.args[0]
    assert {category, all_label, home} <= labels(m.answer.call_args)
    assert any(b.callback_data == f'ui:{token}:p1'
               for row in m.answer.call_args.kwargs['reply_markup'].inline_keyboard for b in row)
    assert 'Далее ▶️' in labels(m.answer.call_args)
    await click(browser, m, token, 'p1')
    assert '◀️ Назад' in labels(m.edit_text.call_args)
    assert '2/2' in m.edit_text.call_args.args[0]
    # Recreated navigator uses persisted preferences/session rather than in-memory language state.
    restarted = Navigator(browser.store)
    await click(restarted, m, token, f'i{ids[0]}')
    assert {favorite, done, shopping, back, home} <= labels(m.edit_text.call_args)
    callback = await click(restarted, m, token, 'fav')
    assert callback.answer.call_args.args[0] == saved
    assert (await browser.store.list_user('favorites', 1))[0]['id'] == ids[0]


async def test_empty_and_group_default_are_russian_and_scoped(browser):
    with pytest.raises(ValueError):
        CompanionStore(browser.store.path).configure(1, 1, 'language', 'en')
    private = message()
    await browser.create(private, 'missing')
    assert 'Ничего не найдено' in private.answer.call_args.args[0]
    group = message(chat=-100)
    await browser.create(group, 'missing')
    assert 'Ничего не найдено' in group.answer.call_args.args[0]
    assert not any('Главное меню' in label for label in labels(group.answer.call_args))
    other = message(user=2, chat=2)
    await browser.create(other, 'missing')
    assert 'Ничего не найдено' in other.answer.call_args.args[0]


async def test_category_filters_keep_personal_subset(browser):
    with pytest.raises(ValueError):
        CompanionStore(browser.store.path).configure(1, 1, 'language', 'en')
    selected = await browser.store.add('book', {'title':'Saved book'})
    await browser.store.add('book', {'title':'Other book'})
    await browser.store.add('movie', {'title':'Other film'})
    m = message()
    token = await browser.create(m, categories={'book'}, item_ids={selected})
    for action in ('cbook', 'call', 'cbook', 'call'):
        await click(browser, m, token, action)
        async with browser.store.db.execute('SELECT results,filters FROM navigation_sessions WHERE token=?', (token,)) as cursor:
            state = await cursor.fetchone()
        assert json.loads(state['results']) == [selected]
        assert json.loads(state['filters'])['_personal_ids'] == [selected]
