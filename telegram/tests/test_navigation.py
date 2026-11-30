import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from azella.storage import Storage
from azella.navigation import Navigator


@pytest.fixture
async def browser(tmp_path):
    store=Storage(tmp_path/'navigation.db');await store.connect()
    for n in range(14): await store.add('place' if n%2==0 else 'book',{'title':f'Море {n}','description':'Природа','city':'Rīga'})
    yield Navigator(store)
    await store.close()


def message(user=1):
    m=SimpleNamespace(from_user=SimpleNamespace(id=user),chat=SimpleNamespace(id=-10042),message_thread_id=12,message_id=33,photo=None)
    m.answer=AsyncMock(return_value=SimpleNamespace(message_id=33))
    m.answer_photo=AsyncMock(return_value=SimpleNamespace(message_id=34))
    m.edit_text=AsyncMock(return_value=SimpleNamespace(message_id=33))
    m.edit_media=AsyncMock(return_value=SimpleNamespace(message_id=33))
    return m


async def click(browser,m,token,action,user=1):
    await browser.store.db.execute('UPDATE navigation_sessions SET last_click=0 WHERE token=?',(token,));await browser.store.db.commit()
    c=SimpleNamespace(data=f'ui:{token}:{action}',message=m,from_user=SimpleNamespace(id=user),answer=AsyncMock())
    await browser.callback(c,{'place','book','movie','series','recipe'})
    return c


async def test_pages_open_back_next_and_unicode(browser):
    m=message();token=await browser.create(m,'моРе')
    assert 'Результаты: 14' in m.answer.call_args.args[0]
    buttons=m.answer.call_args.kwargs['reply_markup'].inline_keyboard
    assert len([b for row in buttons for b in row if b.callback_data.split(':')[2].startswith('i')])==6
    await click(browser,m,token,'p1')
    assert 'страница 2/3' in m.edit_text.call_args.args[0]
    async with browser.store.db.execute('SELECT results FROM navigation_sessions WHERE token=?',(token,)) as cursor:
        ids=json.loads((await cursor.fetchone())[0])
    await click(browser,m,token,f'i{ids[6]}')
    assert 'Море' in m.edit_text.call_args.args[0]
    await click(browser,m,token,'back')
    assert 'страница 2/3' in m.edit_text.call_args.args[0]
    await click(browser,m,token,f'i{ids[7]}')
    await click(browser,m,token,'fav')
    assert (await browser.store.list_user('favorites',1))[0]['id']==ids[7]


async def test_filters_multiple_users_deleted_and_stale_callbacks(browser):
    m=message();token=await browser.create(m,'море')
    other=message(2);second=await browser.create(other,'Riga')
    c=await click(browser,m,token,'p1',user=2)
    assert 'другим пользователем' in c.answer.call_args.args[0]
    m.edit_text.assert_not_awaited()
    await click(browser,m,token,'cbook')
    assert 'Результаты: 7' in m.edit_text.call_args.args[0]
    c=await click(browser,m,token,'i2',user=1)
    assert c.answer.await_count==1
    await browser.store.db.execute('DELETE FROM items WHERE id=2');await browser.store.db.commit()
    c=await click(browser,m,token,'i2')
    assert 'удалена' in c.answer.call_args.args[0]
    await click(browser,other,second,'p1',user=2)
    assert 'страница 2/3' in other.edit_text.call_args.args[0]
    await browser.store.db.execute('UPDATE navigation_sessions SET expires_at=0 WHERE token=?',(token,));await browser.store.db.commit()
    c=await click(browser,m,token,'back')
    assert 'устарел' in c.answer.call_args.args[0]


async def test_restart_photo_render_and_permanent_protection(browser):
    await browser.store.db.execute('UPDATE items SET payload=? WHERE id=1',(json.dumps({'title':'Море 0','description':'Природа','file_id':'telegram_photo_id'}),));await browser.store.db.commit()
    m=message();token=await browser.create(m,'море')
    restarted=Navigator(browser.store)
    await click(restarted,m,token,'i1')
    m.answer_photo.assert_awaited_once()
    assert m.answer_photo.call_args.args[0]=='telegram_photo_id'
    m.message_id=34;m.photo=['photo']
    await browser.store.db.execute('INSERT INTO publications VALUES(1,?,?,12)',(m.chat.id,34));await browser.store.db.commit()
    c=await click(restarted,m,token,'back')
    assert 'защищена' in c.answer.call_args.args[0]
    m.edit_media.assert_not_awaited()


async def test_empty_search_and_topic_restrictions(browser):
    m=message();token=await browser.create(m,'несуществующийзапрос',{'book'})
    assert 'Ничего не найдено' in m.answer.call_args.args[0]
    c=SimpleNamespace(data=f'ui:{token}:call',message=m,from_user=m.from_user,answer=AsyncMock())
    await browser.callback(c,{'place'})
    assert 'Недоступно' in c.answer.call_args.args[0]
    for row in m.answer.call_args.kwargs['reply_markup'].inline_keyboard:
        assert all(len(b.callback_data.encode())<=64 for b in row)


async def test_private_recipe_card_has_main_menu_and_add_to_shopping(browser):
    from azella.kitchen import Kitchen
    recipe = await browser.store.add('recipe', {'title':'Synthetic soup','servings':2,
        'ingredients':[{'name':'water','amount':'500','unit':'ml'}]})
    await browser.store.set_setting('shopping_enabled','true')
    m=message()
    m.chat=SimpleNamespace(id=1,type='private')
    m.message_thread_id=None
    token=await browser.create(m,'',{'recipe'})
    menu_data=[button.callback_data for row in m.answer.call_args.kwargs['reply_markup'].inline_keyboard for button in row]
    assert 'x:menu:home' in menu_data
    await click(browser,m,token,f'i{recipe}',user=1)
    data=[button.callback_data for row in m.edit_text.call_args.kwargs['reply_markup'].inline_keyboard for button in row]
    assert f'ui:{token}:shop' in data and 'x:menu:home' in data
    await click(browser,m,token,'shop',user=1)
    rows=await Kitchen(browser.store.path).shopping_list(1)
    assert len(rows)==1 and rows[0]['name']=='water' and rows[0]['needed']=='250'
