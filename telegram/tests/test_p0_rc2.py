"""RC2 fixes exercised through the real dispatcher, without Telegram/network."""
from unittest.mock import AsyncMock
import sqlite3
import pytest
from aiogram import Bot
from aiogram.types import Update
from aiogram.methods import SendMessage,EditMessageReplyMarkup
from azella.storage import Storage
from azella.navigation import Navigator
from azella.companion_storage import CompanionStore
from azella.recipe_ui import input_state
from azella.error_details import safe_error
from test_dispatcher_rc import TelegramMock,incoming


async def test_private_disabled_ai_settings_unknown_recipe_and_reset(tmp_path,monkeypatch):
    from azella import main
    store=Storage(tmp_path/'rc2.db');await store.connect()
    monkeypatch.setattr(main,'store',store);monkeypatch.setattr(main,'navigator',Navigator(store))
    session=TelegramMock();bot=Bot('9001:synthetic-test-token',session=session);user=44501
    async def send(text,index):
        before=len(session.calls)
        await main.dp.feed_update(bot,Update.model_validate({'update_id':index,'message':incoming(user,text)}))
        return [c for c in session.calls[before:] if isinstance(c,SendMessage)]
    try:
        assert 'выключено' in (await send('Привет',1))[-1].text
        assert 'Настройки' in (await send('/settings',2))[-1].text
        assert 'Не знаю' in (await send('/doesnotexist',3))[-1].text
        recipe=(await send('/recipes',4))[-1]
        assert '🍳 Рецепты' in recipe.text
        assert len(next(c for c in reversed(session.calls) if isinstance(c,EditMessageReplyMarkup)).reply_markup.inline_keyboard)>=8
        await store.add('book',{'title':'Synthetic','author':'Author'})
        await send('Что почитать книгу',5)
        input_state(store.path,user,user,'search')
        CompanionStore(store.path).set_input(user,user,'search')
        state=main.dp.fsm.get_context(bot=bot,chat_id=user,user_id=user)
        await state.set_state('AddFlow:entry')
        assert (await send('/start',6))
        assert await state.get_state() is None
        assert input_state(store.path,user,user) is None
        assert CompanionStore(store.path).input(user,user) is None
        assert (await send('Привет',7))
        assert not await send('/unknown@OtherBot',8)
        assert (await send('/start@AzellaBot',9))
        assert (await send('/language en',10))
        assert 'Общение с ИИ пока выключено' in (await send('hello',11))[-1].text
    finally:
        await store.close();await session.close()


async def test_rc1_upgrade_snapshot_and_restart_input(tmp_path):
    path=tmp_path/'old.db';s=Storage(path);await s.connect()
    await s.add('book',{'title':'Retained','author':'Author'});await s.close()
    with sqlite3.connect(path) as db:db.execute('DROP TABLE recipe_ui_input')
    s=Storage(path);await s.connect()
    assert s.pre_upgrade_backup
    input_state(path,1,1,'search');await s.close()
    s=Storage(path);await s.connect()
    assert s.pre_upgrade_backup is None
    assert input_state(path,1,1)=='search'
    assert (await s.get(1))['title']=='Retained'
    await s.close()


def test_sqlite_diagnostic_excludes_exception_text():
    with sqlite3.connect(':memory:') as db:
        with pytest.raises(sqlite3.OperationalError) as caught:db.execute('SELECT secret_user_text FROM absent')
    detail=safe_error(caught.value)
    assert 'SQLITE_ERROR' in detail and 'code=1' in detail
    assert 'secret' not in detail and 'absent' not in detail
    assert safe_error(ValueError('api-key-secret'))=='ValueError'
