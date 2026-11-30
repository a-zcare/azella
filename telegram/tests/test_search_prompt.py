"""Selecting a bare search command must wait, not search the entire catalog."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import pytest
from aiogram import Bot
from aiogram.types import Update
from azella.storage import Storage
from azella.recipe_ui import input_state
from azella.companion_storage import CompanionStore
from test_dispatcher_rc import TelegramMock,incoming


@pytest.fixture
async def search_app(tmp_path,monkeypatch):
    from azella import main
    store=Storage(tmp_path/'search-prompt.sqlite');await store.connect()
    session=TelegramMock();client=Bot('9001:synthetic-test-token',session=session)
    monkeypatch.setenv('AZELLA_PRIVATE_ACCESS','false')
    monkeypatch.setattr(main,'store',store)
    monkeypatch.setattr(main,'navigator',NS(create=AsyncMock()))
    monkeypatch.setattr(main,'TARGET_CHAT_ID',-100001)
    monkeypatch.setattr(main,'category_scope',lambda _:None)
    monkeypatch.setattr(main,'limiter',NS(allow=lambda _:True))
    async def send(text,user=42,group=False,thread=7):
        message=incoming(user,text)
        if group:message.update(chat={'id':-100001,'type':'supergroup','is_forum':True},message_thread_id=thread,is_topic_message=True)
        await main.dp.feed_update(client,Update.model_validate({'update_id':len(session.calls)+1,'message':message}))
    try:yield main,store,session,send
    finally:await store.close();await client.session.close()


@pytest.mark.parametrize('group',[False,True])
@pytest.mark.parametrize('command',['/s','/search','/search@AzellaBot'])
async def test_bare_command_then_query_through_dispatcher(search_app,group,command):
    app,store,session,send=search_app
    await send(command,group=group)
    app.navigator.create.assert_not_awaited()
    prompt=session.calls[-1]
    assert 'Что ищем' in prompt.text and prompt.reply_markup.force_reply
    assert prompt.reply_parameters.message_id==17
    await send('Dune',group=group)
    app.navigator.create.assert_awaited_once()
    assert app.navigator.create.await_args.args[1]=='Dune'
    if group:assert input_state(store.path,42,-100001) is None
    else:assert CompanionStore(store.path).input(42,42) is None


async def test_group_prompt_is_bound_to_actor_chat_and_topic_and_keeps_invalid_input(search_app):
    app,store,session,send=search_app
    await send('/s',group=True)
    await send('Other person',user=43,group=True)
    await send('Other topic',group=True,thread=8)
    app.navigator.create.assert_not_awaited()
    assert input_state(store.path,42,-100001)=='catalog_search:7'
    await send('x'*257,group=True)
    app.navigator.create.assert_not_awaited()
    assert input_state(store.path,42,-100001)=='catalog_search:7'
    await send('Valid query',group=True)
    app.navigator.create.assert_awaited_once()


@pytest.mark.parametrize('group',[False,True])
async def test_cancel_clears_pending_query_without_searching(search_app,group):
    app,store,session,send=search_app
    await send('/search',group=group)
    await send('/cancel',group=group)
    app.navigator.create.assert_not_awaited()
    if group:assert input_state(store.path,42,-100001) is None
    else:assert CompanionStore(store.path).input(42,42) is None


@pytest.mark.parametrize('group',[False,True])
async def test_explicit_query_still_works_and_replaces_pending_prompt(search_app,group):
    app,store,session,send=search_app
    await send('/search',group=group)
    await send('/s Dune',group=group)
    app.navigator.create.assert_awaited_once()
    assert app.navigator.create.await_args.args[1]=='Dune'
    if group:assert input_state(store.path,42,-100001) is None
    else:assert CompanionStore(store.path).input(42,42) is None
