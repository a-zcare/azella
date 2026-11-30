"""Actual aiogram Dispatcher and Telegram method serialization; network-free session."""
from datetime import datetime, timezone
from types import SimpleNamespace as NS
import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendMessage,EditMessageText,AnswerCallbackQuery,EditMessageReplyMarkup,GetMe
from aiogram.types import Message,Update,InlineKeyboardMarkup
from azella.storage import Storage
from azella.navigation import Navigator
from azella.companion_storage import CompanionStore

class TelegramMock(BaseSession):
    def __init__(self):super().__init__();self.calls=[];self.next_id=500
    async def close(self):pass
    async def make_request(self,bot,method,timeout=None):
        self.calls.append(method)
        if isinstance(method,(SendMessage,EditMessageText)):
            self.next_id+=1
            return Message(message_id=getattr(method,'message_id',None) or self.next_id,
                date=datetime.now(timezone.utc),chat={'id':int(method.chat_id),'type':'private'},
                from_user={'id':bot.id,'is_bot':True,'first_name':'Azella'},text=method.text,
                reply_markup=method.reply_markup if isinstance(method.reply_markup,InlineKeyboardMarkup) else None).as_(bot)
        if isinstance(method,EditMessageReplyMarkup):return True
        if isinstance(method, GetMe):
            # aiogram returns User or BotFullInfo, depending on the Telegram API version.
            return method.__returning__.model_validate({
                'id': bot.id, 'is_bot': True, 'first_name': 'Azella', 'username': 'AzellaBot',
                'can_join_groups': True, 'can_read_all_group_messages': False,
                'supports_guest_queries': False, 'supports_inline_queries': False,
                'needs_inline_query_location': False, 'can_connect_to_business': False,
                'has_main_web_app': False, 'has_topics_enabled': False,
                'allows_users_to_create_topics': False, 'has_topic_sidebar': False,
                'can_manage_bots': False, 'supports_join_request_queries': False,
            })
        if isinstance(method,AnswerCallbackQuery):return True
        raise AssertionError('Unexpected Telegram method: '+type(method).__name__)
    async def stream_content(self,*args,**kwargs):
        raise AssertionError('No download expected')
        yield b''


def incoming(user,text):
    return {'message_id':17,'date':int(datetime.now(timezone.utc).timestamp()),
        'chat':{'id':user,'type':'private'},'from':{'id':user,'is_bot':False,'first_name':'Synthetic'},'text':text}

async def test_start_language_search_and_cancel_through_dispatcher(tmp_path,monkeypatch):
    from azella import main
    store=Storage(tmp_path/'e2e.db');await store.connect()
    monkeypatch.setattr(main,'store',store);monkeypatch.setattr(main,'navigator',Navigator(store))
    session=TelegramMock();bot=Bot('9001:synthetic-test-token',session=session)
    user=44101
    try:
        await main.dp.feed_update(bot,Update.model_validate({'update_id':1,'message':incoming(user,'/start')}))
        sent=session.calls[-1]
        assert isinstance(sent,SendMessage) and 'виртуальная' in sent.text
        assert sum(len(row) for row in sent.reply_markup.inline_keyboard)==11
        async def click(data,ident):
            message=incoming(user,'menu');message['message_id']=session.next_id
            message['from']={'id':9001,'is_bot':True,'first_name':'Azella'}
            update=Update.model_validate({'update_id':ident,'callback_query':{'id':str(ident),
                'from':{'id':user,'is_bot':False,'first_name':'Synthetic'},'chat_instance':'test','data':data,'message':message}})
            return await main.dp.feed_update(bot,update)
        await click('v1:set:language:en',2)
        assert CompanionStore(store.path).preferences(user,user)['language']=='ru'
        await click('v1:search',3)
        assert CompanionStore(store.path).input(user,user)=='search'
        await main.dp.feed_update(bot,Update.model_validate({'update_id':4,'message':incoming(user,'Dune')}))
        assert CompanionStore(store.path).input(user,user) is None
        assert any(isinstance(c,SendMessage) and 'Ничего не найдено' in c.text for c in session.calls)
        await click('v1:search',5);await click('v1:cancel',6)
        assert CompanionStore(store.path).input(user,user) is None
    finally:
        await store.close();await bot.session.close()

async def test_admin_not_owner_and_other_group_denied(tmp_path,monkeypatch):
    from azella import main
    store=Storage(tmp_path/'e2e.db');await store.connect()
    monkeypatch.setattr(main,'store',store);monkeypatch.setattr(main,'OWNER_ID',1);monkeypatch.setattr(main,'ADMINS',{1,2})
    assert await main.is_owner(1)
    assert not await main.is_owner(2)
    assert await main.is_admin(2)
    session=TelegramMock();bot=Bot('9001:synthetic-test-token',session=session)
    try:
        m=incoming(2,'/setcfg ai_enabled true')
        await main.dp.feed_update(bot,Update.model_validate({'update_id':9,'message':m}))
        assert await store.setting('ai_enabled','false')=='false'
        group=incoming(2,'/start');group['chat']={'id':-999999,'type':'supergroup'}
        await main.dp.feed_update(bot,Update.model_validate({'update_id':10,'message':group}))
        assert session.calls==[]
    finally:await store.close();await session.close()


async def test_short_and_long_search_commands_work_through_dispatcher(tmp_path,monkeypatch):
    from azella import main
    store=Storage(tmp_path/'search-alias.db');await store.connect()
    await store.add('book',{'title':'Synthetic Search Book'})
    monkeypatch.setattr(main,'store',store);monkeypatch.setattr(main,'navigator',Navigator(store))
    session=TelegramMock();bot=Bot('9001:synthetic-test-token',session=session)
    try:
        for update_id,user,command in ((20,55101,'/s Synthetic Search Book'),(21,55102,'/search Synthetic Search Book')):
            await main.dp.feed_update(bot,Update.model_validate({'update_id':update_id,'message':incoming(user,command)}))
        messages=[call for call in session.calls if isinstance(call,SendMessage)]
        labels=[button.text for call in messages for row in call.reply_markup.inline_keyboard for button in row]
        assert sum('Synthetic Search Book' in label for label in labels)>=2
    finally:
        await store.close();await bot.session.close()
