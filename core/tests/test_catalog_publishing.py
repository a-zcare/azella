import asyncio
import io
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import pytest
from PIL import Image
from azella import catalog_publishing as publishing
from azella.studio.publications import Retryable,Uncertain

DESTINATION = -1000000000042  # Synthetic supergroup ID.
TOPICS = dict(recipe=1134, place=10, book=12, movie=3, series=3, anime=3)


@pytest.fixture
def setup(repo,tmp_path,monkeypatch):
    monkeypatch.setenv('AZELLA_PRIVATE_ACCESS','false')
    monkeypatch.setenv('AZELLA_CATALOG_CHAT_ID', str(DESTINATION))
    repo.migrate()
    monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'no-bot.sqlite'))
    monkeypatch.setenv('STUDIO_MEDIA_DIRECTORY',str(tmp_path/'media'))
    monkeypatch.setattr('azella.modules.enabled',lambda *a,**kw:True)
    # Mock only publisher pacing. Mutating the shared asyncio module also
    # erased Playwright/worker delays and made real-browser timing invalid.
    monkeypatch.setattr(publishing,'asyncio',NS(sleep=AsyncMock(),to_thread=asyncio.to_thread,shield=asyncio.shield,CancelledError=asyncio.CancelledError))
    actor=repo.create_user('publisher','strong publishing password')
    publishing.configure(repo,actor,{'enabled':True,'paused':False,'confirmation':'PUBLISH','policies':[dict(category=k,auto_enabled=False,topic_id=v) for k,v in dict(TOPICS,article=20).items()]})
    publishing.verify_route(repo,actor,dict(destination=DESTINATION,chat_type='supergroup',is_forum=True,confirmation='VERIFY',evidence='Isolated forum fixture; no live call'))
    return repo,actor,tmp_path


def approved(repo,actor,kind='book',title='A book',description='Facts',auto=False):
    if auto:publishing.configure(repo,actor,{'policies':[dict(category=kind,auto_enabled=True,topic_id=TOPICS.get(kind,123))],'confirmation':'PUBLISH'})
    item=repo.put(dict(kind=kind,title=title,description=description,attributes={'author':'Author','year':2020,**({'ingredients':[{'name':'Salt','amount':'1','unit':'g'}],'steps':'Mix completely.'} if kind=='recipe' else {})},tags=['test']),actor)
    attach_photo(repo,actor,item)
    with repo.connection() as db:db.execute("UPDATE studio_items SET lifecycle='approved',review_revision=revision,reviewed_by=%s WHERE id=%s",(actor,item))
    return item


def attach_photo(repo,actor,item):
    import hashlib,os
    from pathlib import Path
    folder=Path(os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'));folder.mkdir(parents=True,exist_ok=True)
    image=io.BytesIO();Image.new('RGB',(40,40),'red').save(image,'PNG');raw=image.getvalue();digest=hashlib.sha256(raw).hexdigest();(folder/digest).write_bytes(raw)
    media=repo.media(digest,'fixture.png','image/png',len(raw),{'item_id':item},actor)
    with repo.connection() as db:
        ident=db.execute('SELECT id FROM studio_media WHERE digest=%s',(digest,)).fetchone()['id']
        db.execute('UPDATE studio_items SET primary_media_id=%s WHERE id=%s',(ident,item))
    return ident


def queue(repo,actor,item):
    plan=publishing.preview(repo,actor,'test',item_id=item)
    publishing.enqueue(repo,actor,plan['token'],'PUBLISH')
    return repo.query('SELECT * FROM studio_catalog_outbox WHERE item_id=%s ORDER BY id DESC',(item,))[0]


class Transport:
    def __init__(self):self.calls=[];self.next_id=100;self.failure=None
    async def send(self,kind,body,**kw):
        self.calls.append((kind,body,kw))
        if self.failure:
            exc=self.failure;self.failure=None;raise exc
        if kw['message_id']:return kw['message_id']
        self.next_id+=1;return self.next_id


def test_atomic_approval_outbox_and_no_installation_backfill(setup):
    repo,actor,_=setup
    item=approved(repo,actor,auto=True)
    assert repo.query('SELECT item_id,revision FROM studio_catalog_outbox')==[{'item_id':item,'revision':1}]
    with pytest.raises(RuntimeError):
        with repo.connection() as db:
            another=repo._put(db,dict(kind='book',title='Rolled back',attributes={'author':'A'}))
            db.execute("UPDATE studio_items SET lifecycle='approved',review_revision=revision,reviewed_by=%s WHERE id=%s",(actor,another))
            raise RuntimeError('rollback')
    repo.migrate()
    assert len(repo.query('SELECT * FROM studio_catalog_outbox'))==1
    with repo.connection() as db:db.execute("UPDATE studio_items SET lifecycle='published' WHERE id=%s",(item,))
    assert len(repo.query('SELECT * FROM studio_catalog_outbox'))==1


def test_destinations_topics_future_categories_and_configuration(setup):
    repo,actor,_=setup
    for value in (-100,-200,42,'-1000000000043'):
        with pytest.raises(PermissionError):publishing.destination(value)
    with pytest.raises(Exception):
        with repo.connection() as db:db.execute('UPDATE studio_catalog_publish_settings SET destination=42')
    assert all(publishing.topic(k) is None for k in TOPICS)  # No invented defaults.
    with repo.connection() as db:db.execute("INSERT INTO studio_types(name) VALUES('game')")
    with pytest.raises(ValueError,match='topic'):publishing.configure(repo,actor,{'policies':[dict(category='game',auto_enabled=True,topic_id=None)],'confirmation':'PUBLISH'})
    publishing.configure(repo,actor,{'policies':[dict(category='game',auto_enabled=True,topic_id=123)],'confirmation':'PUBLISH'})
    item=approved(repo,actor,'game')
    assert publishing.prepare(repo,repo.query('SELECT * FROM studio_catalog_outbox WHERE item_id=%s',(item,))[0])['topic_id']==123
    assert '#game' in publishing.prepare(repo,repo.query('SELECT * FROM studio_catalog_outbox WHERE item_id=%s',(item,))[0])['rendered']


async def test_publish_once_then_edit_existing_messages_after_new_approval(setup):
    repo,actor,_=setup;item=approved(repo,actor,auto=True)
    client=Transport()
    assert await publishing.publish_one(repo,client)
    assert not await publishing.publish_one(repo,client)
    assert len(client.calls)==1 and client.calls[0][2]['topic_id']==12
    assert repo.item(item)['lifecycle']=='published'
    old=repo.query('SELECT * FROM studio_catalog_publications WHERE item_id=%s',(item,))[0]
    with repo.connection() as db:db.execute("UPDATE studio_items SET title='Edited',revision=revision+1 WHERE id=%s",(item,))
    assert repo.item(item)['lifecycle']=='draft'
    assert not await publishing.publish_one(repo,client)
    with repo.connection() as db:db.execute("UPDATE studio_items SET lifecycle='approved',review_revision=revision,reviewed_by=%s WHERE id=%s",(actor,item))
    assert await publishing.publish_one(repo,client)
    assert client.calls[-1][2]['message_id']==old['messages'][0]['message_id']
    assert repo.query('SELECT revision FROM studio_catalog_publications WHERE item_id=%s',(item,))[0]['revision']==2


async def test_long_recipe_blocks_instead_of_sending_continuations(setup):
    repo,actor,folder=setup
    item=repo.put(dict(kind='recipe',title='Recipe',attributes={'ingredients':[{'name':'one','amount':1,'unit':'г'}],'steps':'Complete instructions. '*200}),actor)
    attach_photo(repo,actor,item)
    with repo.connection() as db:db.execute("UPDATE studio_items SET lifecycle='approved',review_revision=revision,reviewed_by=%s WHERE id=%s",(actor,item))
    preview=publishing.item_preview(repo,actor,item)
    assert 'NEEDS_CAPTION_REVIEW' in preview['blockers'] and len(preview['parts'])==1
    with pytest.raises(publishing.Rejected,match='NEEDS_CAPTION_REVIEW'):queue(repo,actor,item)
    assert not await publishing.publish_one(repo,Transport())
    assert not repo.query('SELECT * FROM studio_catalog_publications')


async def test_ambiguous_send_requires_evidence_and_never_automatically_repeats(setup):
    repo,actor,_=setup;item=approved(repo,actor);job=queue(repo,actor,item);client=Transport();client.failure=Uncertain()
    assert await publishing.publish_one(repo,client)
    assert repo.query('SELECT status FROM studio_catalog_outbox')[0]['status']=='uncertain'
    assert not await publishing.publish_one(repo,client)
    with pytest.raises(ValueError):publishing.retry(repo,actor,job['id'])
    publishing.reconcile(repo,actor,job['id'],{'confirmation':'RECONCILE','evidence':'Verified in the Telegram group','outcome':'delivered','message_id':777})
    assert await publishing.publish_one(repo,client)
    assert len(client.calls)==1
    assert repo.query('SELECT * FROM studio_catalog_publications')[0]['messages'][0]['message_id']==777


async def test_crash_recovery_and_global_lock_prevent_second_worker(setup):
    repo,actor,_=setup;item=approved(repo,actor);job=queue(repo,actor,item)
    with repo.connection() as db:db.execute("UPDATE studio_catalog_outbox SET status='sending',inflight='{\"editing\":false}' WHERE id=%s",(job['id'],))
    assert not await publishing.publish_one(repo,Transport())
    assert repo.query('SELECT status FROM studio_catalog_outbox')[0]['status']=='uncertain'
    with repo.connection() as db:db.execute("UPDATE studio_catalog_outbox SET status='queued',inflight=NULL WHERE id=%s",(job['id'],))
    started=asyncio.Event();finish=asyncio.Event();client=Transport();original=client.send
    async def blocked(*a,**kw):started.set();await finish.wait();return await original(*a,**kw)
    client.send=blocked
    task=asyncio.create_task(publishing.publish_one(repo,client));await started.wait()
    try:assert not await publishing.publish_one(repo,Transport())
    finally:finish.set();await task
    assert len(client.calls)==1


def test_bulk_preview_confirmation_replay_and_pause_default(setup):
    repo,actor,_=setup;approved(repo,actor,title='First');approved(repo,actor,title='Second')
    plan=publishing.preview(repo,actor,'all')
    with pytest.raises(ValueError):publishing.enqueue(repo,actor,plan['token'],'no')
    assert publishing.enqueue(repo,actor,plan['token'],'PUBLISH')['count']==2
    assert publishing.enqueue(repo,actor,plan['token'],'PUBLISH')['already_applied']
    assert publishing.preview(repo,actor,'all')['count']==0
    reader=repo.create_user('reader','strong reading password','viewer')
    with pytest.raises(PermissionError):publishing.status(repo,reader)
    with pytest.raises(PermissionError):publishing.configure(repo,reader,{'paused':False,'confirmation':'PUBLISH'})


def test_preview_staleness_and_message_adoption_conflicts(setup):
    repo,actor,_=setup;item=approved(repo,actor);other=approved(repo,actor,title='Other')
    plan=publishing.preview(repo,actor,'all')
    with repo.connection() as db:db.execute('UPDATE studio_items SET revision=revision+1 WHERE id=%s',(item,))
    with pytest.raises(ValueError):publishing.enqueue(repo,actor,plan['token'],'PUBLISH')
    assert not repo.query('SELECT * FROM studio_catalog_outbox')
    data=dict(item_id=other,topic_id=12,messages=[{'message_id':123,'kind':'text'}],confirmation='ADOPT',evidence='Verified existing group post')
    publishing.adopt(repo,actor,data)
    assert repo.query('SELECT * FROM studio_catalog_messages')[0]['message_id']==123
    another=approved(repo,actor,title='Third');data['item_id']=another
    with pytest.raises(ValueError):publishing.adopt(repo,actor,data)


async def test_legacy_linked_drafts_share_outbox_and_never_send_twice(setup):
    repo,actor,_=setup;item=approved(repo,actor,auto=True)
    post=repo.post(dict(item_id=item,channel='telegram',destination=str(DESTINATION),body='Legacy draft'),actor)
    with repo.connection() as db:db.execute("UPDATE studio_posts SET status='scheduled',scheduled_at=now() WHERE id=%s",(post,))
    assert repo.claim() is None
    assert len(repo.query('SELECT * FROM studio_catalog_outbox'))==1
    assert repo.query('SELECT status FROM studio_posts')[0]['status']=='cancelled'
    client=Transport();assert await publishing.publish_one(repo,client)
    assert repo.query('SELECT status,remote_id FROM studio_posts')[0]==dict(status='sent',remote_id='101')
    assert len(client.calls)==1
    wrong=repo.post(dict(item_id=item,channel='telegram',destination='-123',body='Forbidden'),actor)
    with repo.connection() as db:db.execute("UPDATE studio_posts SET status='scheduled',scheduled_at=now() WHERE id=%s",(wrong,))
    assert repo.claim() is None
    assert repo.query('SELECT error FROM studio_posts WHERE id=%s',(wrong,))[0]['error']=='catalog_destination_forbidden'


async def test_old_studio_publication_requires_verified_adoption(setup):
    repo,actor,_=setup;item=approved(repo,actor);job=queue(repo,actor,item)
    post=repo.post(dict(item_id=item,channel='telegram',destination=str(DESTINATION),body='Already sent'),actor)
    with repo.connection() as db:db.execute("UPDATE studio_posts SET status='sent',remote_id='900' WHERE id=%s",(post,))
    client=Transport();await publishing.publish_one(repo,client)
    assert not client.calls
    assert repo.query('SELECT error FROM studio_catalog_outbox')[0]['error']=='legacy_publication_requires_adoption'
    publishing.adopt(repo,actor,dict(item_id=item,topic_id=12,messages=[dict(message_id=900,kind='photo')],confirmation='ADOPT',evidence='Verified old message in designated group'))
    publishing.retry(repo,actor,job['id']);await publishing.publish_one(repo,client)
    assert client.calls[0][2]['message_id']==900


async def test_current_actor_permissions_pause_and_stale_revision_fail_closed(setup):
    repo,actor,_=setup;item=approved(repo,actor,auto=True);client=Transport()
    with repo.connection() as db:db.execute('UPDATE studio_users SET enabled=false WHERE id=%s',(actor,))
    assert not await publishing.publish_one(repo,client)
    assert not client.calls
    other=repo.create_user('replacement','replacement publisher password')
    job=repo.query('SELECT * FROM studio_catalog_outbox')[0]
    publishing.retry(repo,other,job['id'])
    publishing.configure(repo,other,dict(paused=True,confirmation='PUBLISH'))
    assert not await publishing.publish_one(repo,client)
    publishing.configure(repo,other,dict(paused=False,confirmation='PUBLISH'))
    with repo.connection() as db:db.execute('UPDATE studio_items SET revision=revision+1 WHERE id=%s',(item,))
    assert await publishing.publish_one(repo,client)
    assert not client.calls and repo.query('SELECT status FROM studio_catalog_outbox')[0]['status']=='stale'


async def test_known_single_photo_edits_recover_without_new_messages(setup):
    repo,actor,_=setup;item=approved(repo,actor,description='long description '*450,auto=True);client=Transport()
    await publishing.publish_one(repo,client)
    old=repo.query('SELECT messages FROM studio_catalog_publications')[0]['messages'];assert len(old)==1
    with repo.connection() as db:
        db.execute("UPDATE studio_items SET description='Short',revision=revision+1 WHERE id=%s",(item,))
        db.execute("UPDATE studio_items SET lifecycle='approved',review_revision=revision,reviewed_by=%s WHERE id=%s",(actor,item))
    client.failure=Uncertain();await publishing.publish_one(repo,client)
    job=repo.query('SELECT * FROM studio_catalog_outbox ORDER BY id DESC')[0];assert job['status']=='queued' and job['inflight'] is None
    with repo.connection() as db:db.execute('UPDATE studio_catalog_outbox SET next_at=now();UPDATE studio_catalog_publish_settings SET next_send_at=now()')
    await publishing.publish_one(repo,client)
    new=repo.query('SELECT messages FROM studio_catalog_publications')[0]['messages']
    assert [m['message_id'] for m in new]==[m['message_id'] for m in old]
    assert all(m['active'] is False for m in new[1:])
    assert all(call[2]['message_id'] is not None for call in client.calls[len(old):])


async def test_telegram_transport_pins_every_send_and_edit_and_handles_429():
    from aiogram.types import BufferedInputFile
    from aiogram.exceptions import TelegramRetryAfter,TelegramNetworkError,TelegramBadRequest
    from aiogram.methods import SendMessage
    bot=NS(send_message=AsyncMock(return_value=NS(message_id=17)),send_photo=AsyncMock(return_value=NS(message_id=18)),edit_message_text=AsyncMock(),edit_message_media=AsyncMock())
    transport=publishing.TelegramTransport(bot);photo=BufferedInputFile(b'fake','photo.png')
    with pytest.raises(publishing.Rejected):await transport.send('text','forbidden',topic_id=12)
    with pytest.raises(publishing.Rejected):await transport.send('photo','caption',topic_id=12,photo=photo,reply_to=17)
    assert await transport.send('photo','caption',topic_id=12,photo=photo)==18
    assert await transport.send('photo','edited',topic_id=12,message_id=18,photo=photo)==18
    assert not bot.send_message.called and not bot.edit_message_text.called
    for method in (bot.send_photo,bot.edit_message_media):
        assert method.call_args.kwargs['chat_id']==DESTINATION
    method=SendMessage(chat_id=DESTINATION,text='test')
    bot.send_photo.side_effect=TelegramRetryAfter(method=method,message='limited',retry_after=19)
    with pytest.raises(Retryable) as exc:await transport.send('photo','x',topic_id=12,photo=photo)
    assert exc.value.seconds==19
    bot.send_photo.side_effect=TelegramNetworkError(method=method,message='timeout')
    with pytest.raises(Uncertain):await transport.send('photo','x',topic_id=12,photo=photo)
    bot.edit_message_media.side_effect=TelegramBadRequest(method=method,message='message is not modified')
    assert await transport.send('photo','edited',topic_id=12,message_id=18,photo=photo)==18



async def test_http_permissions_csrf_stepup_and_destination_are_enforced(setup,monkeypatch):
    from aiohttp.test_utils import TestClient,TestServer
    from azella.studio.server import create_app
    repo,actor,_=setup;item=approved(repo,actor)
    async with TestClient(TestServer(create_app(repo))) as client:
        assert (await client.get('/api/catalog-publishing')).status==401
        login=await client.post('/api/login',json=dict(username='publisher',password='strong publishing password'))
        csrf=(await login.json())['csrf'];headers={'X-CSRF-Token':csrf}
        assert (await client.get('/api/catalog-publishing')).status==200
        assert (await client.post('/api/catalog-publishing/preview',json=dict(mode='test',item_id=item))).status==403
        with repo.connection() as db:db.execute("UPDATE studio_stepup SET expires_at=now()-interval '1 second'")
        assert (await client.post('/api/catalog-publishing/preview',json=dict(mode='test',item_id=item),headers=headers)).status==428
        assert (await client.post('/api/account/reauth',json=dict(password='strong publishing password'),headers=headers)).status==200
        assert (await client.post('/api/catalog-publishing/settings',json=dict(chat_id=-123),headers=headers)).status==400
        result=await client.post('/api/catalog-publishing/preview',json=dict(mode='test',item_id=item),headers=headers)
        assert result.status==200 and (await result.json())['destination']==DESTINATION
        with repo.connection() as db:db.execute("UPDATE studio_users SET role='viewer' WHERE id=%s",(actor,))
        assert (await client.get('/api/catalog-publishing')).status==403
        assert (await client.post('/api/catalog-publishing/apply',json={},headers=headers)).status in (403,428)


async def test_bot_commands_require_designated_group_current_admin_and_token_owner(setup,monkeypatch):
    from azella import publishing_ui
    repo,actor,_=setup;item=approved(repo,actor)
    monkeypatch.setenv('STUDIO_DATABASE_URL','test-only-dsn')
    monkeypatch.setattr('azella.studio.repository.Repository',lambda dsn:repo)
    with repo.connection() as db:db.execute('UPDATE studio_users SET telegram_id=42 WHERE id=%s',(actor,))
    handlers={}
    class Dispatcher:
        def message(self,*args):
            def register(fn):handlers['command']=fn;return fn
            return register
        def callback_query(self,*args):
            def register(fn):handlers['callback']=fn;return fn
            return register
    app=NS(dp=Dispatcher(),is_admin=AsyncMock(return_value=True));publishing_ui.install(app)
    message=NS(chat=NS(id=999),from_user=NS(id=42),text='/publish test '+str(item),bot=NS(),answer=AsyncMock(),edit_reply_markup=AsyncMock())
    await handlers['command'](message);message.answer.assert_not_awaited();app.is_admin.assert_not_awaited()
    message.chat.id=DESTINATION;app.is_admin.return_value=False
    await handlers['command'](message);message.answer.assert_not_awaited()
    app.is_admin.return_value=True;await handlers['command'](message)
    assert not repo.query('SELECT * FROM studio_catalog_outbox')
    data=message.answer.call_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data
    callback=NS(message=message,from_user=NS(id=43),bot=message.bot,data=data,answer=AsyncMock())
    await handlers['callback'](callback);assert not repo.query('SELECT * FROM studio_catalog_outbox')
    callback.from_user.id=42;await handlers['callback'](callback)
    assert len(repo.query('SELECT * FROM studio_catalog_outbox'))==1
    await handlers['callback'](callback);assert len(repo.query('SELECT * FROM studio_catalog_outbox'))==1
    message.text='/publish resume';await handlers['command'](message)
    # Informational confirmation must never start a transport or mutate queue receipts.
    assert not repo.query('SELECT * FROM studio_catalog_messages')


@pytest.mark.parametrize('kind,thread',[('recipe',1134),('place',10),('book',12),('movie',3),('series',3),('anime',3)])
async def test_every_supported_category_routes_and_keeps_tags(setup,kind,thread):
    repo,actor,_=setup
    item=approved(repo,actor,kind=kind,title='Approved '+kind,description='Preserved full facts')
    with repo.connection() as db:db.execute("INSERT INTO studio_tags(name) VALUES('unique_tag') ON CONFLICT DO NOTHING");db.execute("INSERT INTO studio_item_tags SELECT %s,id FROM studio_tags WHERE name='unique_tag' ON CONFLICT DO NOTHING",(item,))
    publishing.configure(repo,actor,dict(policies=[dict(category=kind,auto_enabled=True,topic_id=thread)],confirmation='PUBLISH'))
    with repo.connection() as db:db.execute("UPDATE studio_items SET lifecycle='approved',review_revision=revision,reviewed_by=%s WHERE id=%s",(actor,item))
    queue(repo,actor,item)
    client=Transport();assert await publishing.publish_one(repo,client)
    assert client.calls[0][2]['topic_id']==thread
    assert '#unique_tag' in client.calls[0][1]
    assert ('Mix completely.' if kind=='recipe' else 'Preserved full facts') in client.calls[0][1]


async def test_failed_receipt_is_uncertain_and_cannot_repeat_new_send(setup,monkeypatch):
    repo,actor,_=setup;item=approved(repo,actor,auto=True);client=Transport()
    def broken(*a):raise RuntimeError('simulated receipt commit failure')
    monkeypatch.setattr(publishing,'receipt',broken)
    await publishing.publish_one(repo,client)
    assert repo.query('SELECT status FROM studio_catalog_outbox')[0]['status']=='uncertain'
    assert not await publishing.publish_one(repo,client)
    assert len(client.calls)==1


def test_preserved_sqlite_bindings_and_legacy_ledger_are_not_rewritten(setup,monkeypatch):
    import sqlite3,json
    repo,actor,folder=setup;item=approved(repo,actor)
    path=folder/'legacy.sqlite';monkeypatch.setenv('DATABASE_PATH',str(path))
    with sqlite3.connect(path) as db:
        db.executescript('CREATE TABLE topic_bindings(category TEXT PRIMARY KEY,thread_id INTEGER);CREATE TABLE items(id INTEGER PRIMARY KEY,payload TEXT);CREATE TABLE publications(item_id INTEGER,chat_id INTEGER,message_id INTEGER,topic_id INTEGER,UNIQUE(item_id,chat_id,message_id));')
        db.execute('INSERT INTO topic_bindings VALUES(?,?)',('book',77))
        db.execute('INSERT INTO topic_bindings VALUES(?,?)',('media',99))
        db.execute('INSERT INTO items VALUES(?,?)',(51,json.dumps({'_studio_id':item,'title':'Original'})))
    assert publishing.topic('book')==77 and publishing.topic('anime') is None
    publishing.mirror_receipts(repo,dict(item_id=item),dict(topic_id=77),[dict(message_id=555)])
    publishing.mirror_receipts(repo,dict(item_id=item),dict(topic_id=77),[dict(message_id=555)])
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT count(*) FROM publications').fetchone()[0]==1
        assert json.loads(db.execute('SELECT payload FROM items').fetchone()[0])=={'_studio_id':item,'title':'Original'}
        assert db.execute('SELECT thread_id FROM topic_bindings WHERE category=?',('book',)).fetchone()[0]==77
    with pytest.raises(publishing.Rejected,match='adoption'):publishing.prepare(repo,dict(item_id=item,revision=1))


async def test_telegram_image_reference_is_preserved_and_image_edits_reuse_id(setup):
    repo,actor,_=setup
    item=repo.put(dict(kind='book',title='Image book',attributes={'author':'Author','file_id':'safe_telegram_file_id'},description='First'),actor)
    publishing.configure(repo,actor,dict(policies=[dict(category='book',auto_enabled=True,topic_id=12)],confirmation='PUBLISH'))
    with repo.connection() as db:db.execute("UPDATE studio_items SET lifecycle='approved',review_revision=revision,reviewed_by=%s WHERE id=%s",(actor,item))
    client=Transport();await publishing.publish_one(repo,client)
    assert not client.calls  # File IDs alone are not verified managed primary images.
    attach_photo(repo,actor,item)
    with repo.connection() as db:db.execute("UPDATE studio_items SET lifecycle='approved',review_revision=revision,reviewed_by=%s WHERE id=%s",(actor,item))
    with repo.connection() as db:db.execute("UPDATE studio_catalog_outbox SET status='cancelled' WHERE item_id=%s AND revision<>%s",(item,repo.item(item)['revision']))
    await publishing.publish_one(repo,client)
    assert len(client.calls)==1 and client.calls[0][0]=='photo'
    with repo.connection() as db:
        db.execute("UPDATE studio_items SET description='Changed',revision=revision+1 WHERE id=%s",(item,))
        db.execute("UPDATE studio_items SET lifecycle='approved',review_revision=revision,reviewed_by=%s WHERE id=%s",(actor,item))
    await publishing.publish_one(repo,client)
    assert client.calls[-1][0]=='photo' and client.calls[-1][2]['message_id']==101


async def test_installation_is_paused_and_policy_enable_never_backfills(repo,monkeypatch,tmp_path):
    monkeypatch.setenv('STUDIO_MEDIA_DIRECTORY', str(tmp_path / 'media'))
    monkeypatch.setenv('AZELLA_PRIVATE_ACCESS','false');monkeypatch.setenv('DATABASE_PATH',str(tmp_path/'missing.sqlite'))
    monkeypatch.setattr('azella.modules.enabled',lambda *a,**kw:True)
    actor=repo.create_user('defaultpublisher','safe default publishing password')
    item=approved(repo,actor)
    data=publishing.status(repo,actor)
    assert data['settings']['enabled'] is False and data['settings']['paused'] is True
    assert not any(p['auto_enabled'] for p in data['policies'])
    publishing.configure(repo,actor,dict(policies=[dict(category='book',auto_enabled=True,topic_id=12)],confirmation='PUBLISH'))
    with repo.connection() as db:db.execute('UPDATE studio_items SET reviewed_by=%s WHERE id=%s',(actor,item))
    assert not repo.query('SELECT * FROM studio_catalog_outbox')
    client=Transport();assert not await publishing.publish_one(repo,client);assert not client.calls


async def test_image_link_changes_require_new_approval_and_bridge_does_not_auto_send(setup):
    repo,actor,_=setup
    item=approved(repo,actor,auto=True)
    with repo.connection() as db:
        media=db.execute("INSERT INTO studio_media(digest,filename,mime,size) VALUES(%s,'test.png','image/png',10) RETURNING id",('f'*64,)).fetchone()['id']
        db.execute('INSERT INTO studio_item_media VALUES(%s,%s)',(item,media))
    current=repo.item(item);assert current['revision']==2 and current['lifecycle']=='draft'
    assert len(repo.query('SELECT * FROM studio_catalog_outbox'))==1
    with repo.connection() as db:db.execute("UPDATE studio_items SET lifecycle='approved',review_revision=revision,reviewed_by=%s WHERE id=%s",(actor,item))
    assert len(repo.query('SELECT * FROM studio_catalog_outbox'))==2
    with repo.connection() as db:db.execute('DELETE FROM studio_item_media WHERE item_id=%s',(item,))
    assert repo.item(item)['lifecycle']=='draft' and repo.item(item)['revision']==3
    # Bot/legacy sync approvals carry no Studio publisher; they must not echo
    # a card that publish_verified has already sent into a second outbox send.
    with repo.connection() as db:db.execute("UPDATE studio_items SET lifecycle='approved',review_revision=revision,reviewed_by=NULL WHERE id=%s",(item,))
    assert len(repo.query('SELECT * FROM studio_catalog_outbox'))==2


async def test_failed_unsent_job_can_use_corrected_topic_without_duplicate(setup):
    repo,actor,_=setup;item=approved(repo,actor,auto=True);client=Transport();client.failure=publishing.Rejected('telegram_rejected')
    await publishing.publish_one(repo,client)
    row=repo.query('SELECT * FROM studio_catalog_outbox')[0]
    assert row['status']=='failed' and not row['progress']
    publishing.configure(repo,actor,dict(policies=[dict(category='book',auto_enabled=True,topic_id=120)],confirmation='PUBLISH'))
    publishing.retry(repo,actor,row['id']);await publishing.publish_one(repo,client)
    assert client.calls[-1][2]['topic_id']==120
    assert repo.query('SELECT topic_id,revision FROM studio_catalog_publications')[0]==dict(topic_id=120,revision=1)
    assert len(repo.query('SELECT * FROM studio_catalog_messages'))==1


@pytest.mark.parametrize('value',[0,-1,2147483648,'general','0','-77','1.5',1.5,True,'😀','9'*100])
def test_invalid_topic_ids_never_route_to_general_or_raise(value):
    assert publishing.topic('book',value) is None


async def test_invalid_legacy_topic_blocks_preview_and_preserves_binding(setup,monkeypatch):
    import sqlite3
    repo,actor,folder=setup;ident=approved(repo,actor)
    path=folder/'invalid-bindings.sqlite';monkeypatch.setenv('DATABASE_PATH',str(path))
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE topic_bindings(category TEXT PRIMARY KEY,thread_id INTEGER)')
        db.execute("INSERT INTO topic_bindings VALUES('book','general')")
    with repo.connection() as db:db.execute("UPDATE studio_catalog_publish_policy SET topic_id=NULL WHERE category='book'")
    raw=path.read_bytes()
    result=publishing.caption_preview(repo,actor,ident)
    assert result['topic_id'] is None and 'missing_topic' in result['blockers'] and not result['eligible']
    assert path.read_bytes()==raw
    assert not repo.query('SELECT * FROM studio_catalog_outbox')
    assert publishing.topic('book',' 77 ')==77
