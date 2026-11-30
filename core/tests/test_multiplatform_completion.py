"""Security and recovery contracts for the completed platform integration."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import pytest
from cryptography.fernet import Fernet
from azella_core.api import ai,conversations,delivery,identity,orchestration,policies,service,studio
from azella_core.api.auth import Principal
from azella.platform_access import AccessEngine
from test_catalog_publishing import setup,approved
from test_multiplatform_core import principal,allow,enable_ai,keys,headers


def grant(repo,user='42',platform='discord',scope='123'):
    with repo.connection() as db:
        db.execute("INSERT INTO azella_ai_grants(platform,user_id,scope,enabled,daily_requests,daily_tokens) VALUES(%s,%s,%s,true,3,30000) ON CONFLICT DO NOTHING",(platform,user,scope))


def test_subscription_namespaces_preserve_large_discord_ids(tmp_path):
    (tmp_path/'root.sqlite').touch();e=AccessEngine(tmp_path/'root.sqlite',1);e.initialize();discord='18446744073709551614'
    e.grant(1,'discord_user',discord,amount=1,unit='days')
    assert e.external_entitlement('discord_user',discord,'ask')['subject']=='discord:'+discord
    assert e.external_entitlement('discord_guild',discord,'ask',required=False) is None
    with pytest.raises(PermissionError):e.external_entitlement('discord_guild',discord,'ask')
    assert e.subscriptions('user',123)==[]
    sub=e.subscriptions('discord_user',discord)[0]
    e.subscription_action(1,sub['id'],'suspend')
    with pytest.raises(PermissionError):e.external_entitlement('discord_user',discord,'ask')


def test_shared_provider_concurrency_spans_service_instances(repo,principal):
    enable_ai(repo);grant(repo,'43')
    ai.reserve(repo,principal,{'user_id':'42','guild_id':'123','request_id':'a'})
    with pytest.raises(BlockingIOError):ai.reserve(repo,principal,{'user_id':'43','guild_id':'123','request_id':'b'})
    ai.finish(repo,principal,'a','failed',error='validation')
    ai.reserve(repo,principal,{'user_id':'43','guild_id':'123','request_id':'c'})


async def test_prepared_reservation_is_one_use_and_cannot_change_actor(repo,principal):
    enable_ai(repo)
    d={'user_id':'42','guild_id':'123','request_id':'one','question':'hello'}
    token=ai.prepare(repo,principal,d)['reservation_token'];provider=NS(generate=AsyncMock(return_value=NS(text='ok',input_tokens=1,output_tokens=1)))
    with pytest.raises(PermissionError):await ai.AIService(repo,provider).ask(principal,{**d,'user_id':'43','reservation_token':token})
    assert (await ai.AIService(repo,provider).ask(principal,{**d,'reservation_token':token}))['text']=='ok'
    with pytest.raises(PermissionError):await ai.AIService(repo,provider).ask(principal,{**d,'reservation_token':token})
    assert provider.generate.await_count==1


async def test_grant_revoked_after_prepare_blocks_provider(repo,principal):
    enable_ai(repo);d={'user_id':'42','guild_id':'123','request_id':'one','question':'hello'}
    token=ai.prepare(repo,principal,d)['reservation_token']
    with repo.connection() as db:db.execute('UPDATE azella_ai_grants SET enabled=false')
    provider=NS(generate=AsyncMock())
    with pytest.raises(PermissionError):await ai.AIService(repo,provider).ask(principal,{**d,'reservation_token':token})
    provider.generate.assert_not_awaited()


def test_scope_limits_and_user_daily_limit_cannot_be_reset_by_changing_guild(repo,principal):
    enable_ai(repo);allow(repo,'124');grant(repo,scope='124')
    for n,g in enumerate(['123','124','123']):
        data={'user_id':'42','guild_id':g,'request_id':str(n)};ai.reserve(repo,principal,data);ai.finish(repo,principal,str(n),'success',2)
    with pytest.raises(BlockingIOError):ai.reserve(repo,principal,{'user_id':'42','guild_id':'124','request_id':'four'})


def test_circuit_breaker_is_durable_and_validation_failures_do_not_trip(repo,principal):
    enable_ai(repo)
    with repo.connection() as db:db.execute('UPDATE azella_ai_policy SET tpm=100000')
    for n in range(3):
        ai.reserve(repo,principal,{'user_id':'42','guild_id':'123','request_id':str(n)});ai.finish(repo,principal,str(n),'failed',error='provider_error')
    assert repo.query('SELECT failures,open_until>now() AS open FROM azella_ai_provider_state')[0]=={'failures':3,'open':True}
    with pytest.raises(BlockingIOError):ai.reserve(repo,principal,{'user_id':'42','guild_id':'123','request_id':'blocked'})


def test_memory_encrypted_isolated_bounded_and_clear_fences_inflight(repo,principal,monkeypatch):
    monkeypatch.setenv('AZELLA_CONVERSATION_KEY',Fernet.generate_key().decode())
    a={'user_id':'42','guild_id':'123','channel_id':'456','enabled':True,'max_turns':2}
    conversations.configure(repo,principal,a)
    epoch,_=conversations.load(repo,principal,a)
    for n in range(3):conversations.save(repo,principal,a,epoch,'secret '+str(n),'answer')
    rows=repo.query('SELECT encrypted_text FROM azella_conversation_turns');assert len(rows)==2 and 'secret' not in str(rows)
    assert conversations.load(repo,principal,{**a,'user_id':'43'})==(None,[])
    assert conversations.load(repo,Principal('t','telegram',frozenset()),{**a,'guild_id':'-123'})==(None,[])
    conversations.clear(repo,principal,a);conversations.save(repo,principal,a,epoch,'stale','answer')
    assert conversations.load(repo,principal,a)[1]==[]


def test_discord_roles_never_grant_global_capabilities(setup,principal):
    repo,actor,_=setup;allow(repo)
    g=service.guild_access(repo,'123');g['role_mappings']={'99':'guild_admin'}
    assert policies.require_role(repo,principal,{'user_id':'42','guild_id':'123','role_ids':['99']},'guild_admin',g)=='guild_admin'
    with pytest.raises(PermissionError):policies.capability(repo,principal,'42','library_write')
    with pytest.raises(PermissionError):studio.owner(repo,{'id':actor,'role':'admin','telegram_id':None,'discord_administrator':True})


def test_authorized_library_writes_stay_drafts_and_revisions_are_checked(setup,principal):
    repo,actor,_=setup
    data={'user_id':'42','item':{'kind':'book','title':'New Discord draft','attributes':{'author':'Author'}}}
    with pytest.raises(PermissionError):service.write_record(repo,principal,data)
    with repo.connection() as db:db.execute("INSERT INTO azella_core_capabilities(platform,user_id,capability,studio_user_id,enabled) VALUES('discord','42','library_write',%s,true)",(actor,))
    row=service.write_record(repo,principal,data);ident=row['id'];stored=repo.item(ident)
    with pytest.raises(LookupError):service.record(repo,ident)
    service.write_record(repo,principal,{**data,'id':ident,'revision':stored['revision'],'item':{**data['item'],'title':'Changed'}})
    with pytest.raises(ValueError):service.write_record(repo,principal,{**data,'id':ident,'revision':stored['revision']})


def test_native_validation_blocks_oversize_before_enqueue(setup,monkeypatch):
    repo,actor,_=setup;allow(repo);ident=approved(repo,actor,description='x'*4097);monkeypatch.setattr(studio,'owner',lambda *a:None)
    with pytest.raises(ValueError):delivery.preview(repo,{'id':actor},{'item_id':ident,'guild_id':'123'})
    assert repo.query('SELECT * FROM azella_platform_deliveries')==[]


def test_atomic_both_platform_queue_rolls_back_when_telegram_preview_is_invalid(setup,monkeypatch):
    repo,actor,_=setup;allow(repo);ident=approved(repo,actor);monkeypatch.setattr(studio,'owner',lambda *a:None)
    plan=orchestration.preview(repo,{'id':actor},{'item_id':ident,'guild_id':'123','platforms':['telegram','discord']})
    with pytest.raises(ValueError):orchestration.enqueue(repo,{'id':actor},{'platforms':['telegram','discord'],'discord_token':plan['discord']['token'],'telegram_token':'invalid','confirmation':'QUEUE_SELECTED_PLATFORMS'})
    assert repo.query('SELECT * FROM azella_platform_deliveries')==[] and repo.query('SELECT * FROM studio_catalog_outbox')==[]
    done=orchestration.enqueue(repo,{'id':actor},{'platforms':['telegram','discord'],'discord_token':plan['discord']['token'],'telegram_token':plan['telegram']['token'],'confirmation':'QUEUE_SELECTED_PLATFORMS'})
    assert done['discord']['state']=='queued' and done['telegram']['count']==1


def test_uncertain_reconciliation_and_immutable_receipt(setup,monkeypatch):
    repo,actor,_=setup;allow(repo);ident=approved(repo,actor);monkeypatch.setattr(studio,'owner',lambda *a:None)
    row=delivery.enqueue(repo,{'id':actor},{'item_id':ident,'revision':repo.item(ident)['revision'],'guild_id':'123','channel_id':'456','confirmation':'QUEUE_DISCORD'})
    with repo.connection() as db:db.execute('UPDATE azella_discord_delivery_policy SET enabled=true,paused=false')
    job=delivery.claim(repo);delivery.receipt(repo,{'id':row['id'],'claim_token':job['claim_token'],'state':'uncertain','message_id':None})
    with pytest.raises(ValueError):delivery.control(repo,{'id':actor},{'operation':'retry','id':row['id']})
    delivery.control(repo,{'id':actor},{'operation':'reconcile','id':row['id'],'message_id':'789','confirmation':'RECONCILE_DISCORD','evidence':'Verified synthetic remote message'})
    for sql in ['DELETE FROM azella_delivery_receipts','UPDATE azella_delivery_receipts SET message_id=message_id','TRUNCATE azella_delivery_receipts']:
        with pytest.raises(Exception,match='immutable'):repo.query(sql)
    assert repo.query('SELECT * FROM studio_catalog_publications')==[]


def test_publication_route_or_image_change_revokes_last_mile_authorization(setup,monkeypatch):
    repo,actor,_=setup;allow(repo);ident=approved(repo,actor);monkeypatch.setattr(studio,'owner',lambda *a:None)
    job=delivery.enqueue(repo,{'id':actor},{'item_id':ident,'revision':repo.item(ident)['revision'],'guild_id':'123','channel_id':'456','confirmation':'QUEUE_DISCORD'})
    with repo.connection() as db:db.execute('UPDATE azella_discord_delivery_policy SET enabled=true,paused=false')
    lease=delivery.claim(repo);assert delivery.authorize(repo,lease)['authorized']
    with repo.connection() as db:db.execute("UPDATE azella_guilds SET state='suspended' WHERE id='123'")
    with pytest.raises(PermissionError):delivery.authorize(repo,lease)


def test_privacy_export_and_erasure_preserve_budget_totals(setup,principal,monkeypatch):
    repo,actor,_=setup;enable_ai(repo);monkeypatch.setenv('AZELLA_PRIVACY_KEY','p'*40)
    ai.reserve(repo,principal,{'user_id':'42','guild_id':'123','request_id':'request'});ai.finish(repo,principal,'request','success',12)
    with repo.connection() as db:db.execute("INSERT INTO azella_account_links(telegram_id,discord_id) VALUES('11','42')")
    result=identity.export(repo,principal,{'user_id':'42'});assert result['usage'][0]['actual_tokens']==12
    identity.erase(repo,principal,{'user_id':'42','confirmation':'DELETE MY PLATFORM DATA'})
    assert not repo.query('SELECT * FROM azella_account_links') and not repo.query('SELECT * FROM azella_ai_grants')
    row=repo.query('SELECT user_id,actual_tokens FROM azella_ai_requests')[0]
    assert row['user_id'].startswith('deleted:') and row['actual_tokens']==12


async def test_telegram_real_gemini_uses_core_and_never_falls_back(monkeypatch):
    from azella_core.ai_providers import GeminiProvider
    from azella.ai_runtime import call_ai
    monkeypatch.setattr('azella.modules.enabled',lambda *a:True)
    monkeypatch.setattr('azella_core.api.client.configured',lambda:True)
    mock=AsyncMock(side_effect=[{'reservation_token':'proof'},{'text':'from core'}]);monkeypatch.setattr('azella_core.api.client.request',mock)
    store=NS(setting=AsyncMock(return_value='true'),path='unused')
    result=await call_ai(store,12,'request-key','hello',provider=GeminiProvider('never-used','model'))
    assert result.text=='from core' and mock.await_count==2
    assert mock.call_args.args[1]['user_id']=='12'
    mock.side_effect=ConnectionError('offline')
    assert (await call_ai(store,12,'other-key','hello',provider=GeminiProvider('never-used','model'))).blocked=='provider_error'


def test_verified_link_requires_opt_in_and_private_scope_for_personal_content(setup,principal):
    import sqlite3
    from azella.personal_libraries import PersonalLibrary
    repo,actor,folder=setup;root=folder/'no-bot.sqlite';sqlite3.connect(root).close()
    library=PersonalLibrary(root,11);library.initialize()
    with sqlite3.connect(library.path) as db:
        db.execute("INSERT INTO items(category,title,payload,created_at,updated_at) VALUES('book','Private owner book',?,0,0)",(json.dumps({'title':'Private owner book','author':'A'}),))
    with repo.connection() as db:db.execute("INSERT INTO azella_account_links(telegram_id,discord_id) VALUES('11','42')")
    with pytest.raises(PermissionError):service.private_library(repo,principal,{'user_id':'42'})
    identity.consent(repo,Principal('s','telegram',frozenset()),{'user_id':'11','share_personal':True})
    records=service.private_library(repo,principal,{'user_id':'42'})['records']
    assert records[0]['title']=='Private owner book'
    with pytest.raises(PermissionError):service.private_library(repo,principal,{'user_id':'42','guild_id':'123'})
    with pytest.raises(PermissionError):service.private_library(repo,principal,{'user_id':'43'})


def test_read_only_tools_reject_writes_and_only_return_reviewed_shared_content(setup,principal):
    from azella_core.api import tools
    repo,actor,_=setup;allow(repo);ident=approved(repo,actor)
    with pytest.raises(ValueError):tools.execute(repo,principal,{'user_id':'42','guild_id':'123'},{'name':'execute_code'})
    with pytest.raises(PermissionError):tools.execute(repo,principal,{'user_id':'42','guild_id':'123'},{'name':'library_search','query':''})
    with repo.connection() as db:db.execute('UPDATE azella_guilds SET ai_library_tools=true')
    rows=tools.execute(repo,principal,{'user_id':'42','guild_id':'123'},{'name':'record_lookup','id':ident})
    assert [r['id'] for r in rows]==[ident] and 'sources' not in rows[0]


def test_cancel_unused_media_reservation_releases_slot_but_used_token_cannot_cancel(repo,principal):
    enable_ai(repo);d={'user_id':'42','guild_id':'123','request_id':'a'};prepared=ai.prepare(repo,principal,d)
    assert ai.cancel(repo,principal,{**d,**prepared})['cancelled']
    second={**d,'request_id':'b'};token=ai.prepare(repo,principal,second)
    ai.start(repo,principal,{**second,**token})
    with pytest.raises(PermissionError):ai.cancel(repo,principal,{**second,**token})


def test_transport_user_limit_is_shared_and_other_users_are_independent(repo,principal):
    from azella_core.api.auth import user_rate
    for _ in range(30):user_rate(repo,principal,'42')
    with pytest.raises(BlockingIOError):user_rate(repo,principal,'42')
    user_rate(repo,principal,'43')


def test_scope_budget_is_atomic_and_independent_from_individual_grant(repo,principal):
    enable_ai(repo)
    with repo.connection() as db:db.execute("INSERT INTO azella_ai_budgets(platform,scope,enabled,daily_requests,daily_tokens) VALUES('discord','123',true,1,30000)")
    ai.reserve(repo,principal,{'user_id':'42','guild_id':'123','request_id':'first'});ai.finish(repo,principal,'first','success',2)
    grant(repo,'43')
    with pytest.raises(BlockingIOError):ai.reserve(repo,principal,{'user_id':'43','guild_id':'123','request_id':'second'})


def test_retention_runs_without_ai_traffic(repo,principal,monkeypatch):
    monkeypatch.setenv('AZELLA_CONVERSATION_KEY',Fernet.generate_key().decode());d={'user_id':'42','enabled':True}
    conversations.configure(repo,principal,d);epoch,_=conversations.load(repo,principal,d);conversations.save(repo,principal,d,epoch,'old private','answer')
    with repo.connection() as db:db.execute("UPDATE azella_conversation_turns SET created_at=now()-interval '2 days'")
    conversations.retention(repo);assert not repo.query('SELECT * FROM azella_conversation_turns')


def test_populated_migration_preserves_core_and_catalog_data(setup):
    repo,actor,_=setup;allow(repo);ident=approved(repo,actor)
    before=repo.item(ident)
    with repo.connection() as db:db.execute("INSERT INTO azella_account_links(telegram_id,discord_id) VALUES('11','42')")
    repo.migrate();repo.migrate()
    assert repo.item(ident)==before and repo.query('SELECT telegram_id,discord_id FROM azella_account_links')==[{'telegram_id':'11','discord_id':'42'}]
    assert repo.query('SELECT max(version) AS version FROM studio_migrations')[0]['version']==28


async def test_scope_suspended_after_prepare_blocks_provider(repo,principal):
    enable_ai(repo);d={'user_id':'42','guild_id':'123','request_id':'suspended','question':'hello'}
    prepared=ai.prepare(repo,principal,d)
    with repo.connection() as db:db.execute("INSERT INTO azella_ai_budgets(platform,scope,enabled,daily_requests,daily_tokens) VALUES('discord','*',false,100,100000)")
    provider=NS(generate=AsyncMock())
    with pytest.raises(PermissionError):await ai.AIService(repo,provider).ask(principal,{**d,**prepared})
    provider.generate.assert_not_awaited()


def test_erasure_and_regrant_do_not_reset_personal_daily_allowance(repo,principal,monkeypatch):
    enable_ai(repo);monkeypatch.setenv('AZELLA_PRIVACY_KEY','p'*40)
    for n in range(3):
        ai.reserve(repo,principal,{'user_id':'42','guild_id':'123','request_id':str(n)})
        ai.finish(repo,principal,str(n),'success',2)
    identity.erase(repo,principal,{'user_id':'42','confirmation':'DELETE MY PLATFORM DATA'})
    grant(repo)
    with pytest.raises(BlockingIOError):ai.reserve(repo,principal,{'user_id':'42','guild_id':'123','request_id':'after-erasure'})


async def test_provider_transport_timeout_retains_uncertain_reservation(repo,principal):
    import httpx
    enable_ai(repo);provider=NS(generate=AsyncMock(side_effect=httpx.ReadTimeout('synthetic timeout')))
    with pytest.raises(httpx.ReadTimeout):
        await ai.AIService(repo,provider).ask(principal,{'user_id':'42','guild_id':'123','request_id':'timeout','question':'hello'})
    assert repo.query('SELECT status,reserved_tokens FROM azella_ai_requests')[0]=={'status':'uncertain','reserved_tokens':ai.RESERVE}


@pytest.mark.parametrize('wrapper',['image','audio'])
async def test_real_gemini_media_uses_core_before_download(monkeypatch,wrapper):
    from azella_core.ai_providers import GeminiProvider
    from azella.ai_runtime import call_ai
    from azella.image_ui import ImageRequest
    from azella.voice_ui import VoiceRequest
    monkeypatch.setattr('azella.modules.enabled',lambda *a:True)
    monkeypatch.setattr('azella_core.api.client.configured',lambda:True)
    events=[]
    async def request(path,data):
        events.append(path)
        return {'reservation_token':'proof'} if path.endswith('prepare') else {'text':'Core media answer'}
    monkeypatch.setattr('azella_core.api.client.request',request)
    model=GeminiProvider('never-used','model')
    wrapped=ImageRequest(None,'unused','image',model) if wrapper=='image' else VoiceRequest(None,'unused',model)
    async def payload(*args):events.append('download');return {'mode':wrapper}
    wrapped.core_payload=payload
    store=NS(setting=AsyncMock(return_value='true'),path='unused')
    assert (await call_ai(store,12,'media-key','hello',provider=wrapped)).text=='Core media answer'
    assert events==['/core/v1/ai/prepare','download','/core/v1/ai/ask']


@pytest.mark.parametrize('mobile',[False,True])
@pytest.mark.skipif(__import__('os').getenv('STUDIO_BROWSER_TESTS')!='1',reason='Explicit browser opt-in')
async def test_native_preview_queue_and_recovery_browser(setup,monkeypatch,mobile):
    from aiohttp.test_utils import TestServer
    from playwright.async_api import async_playwright,expect
    from azella.studio.server import create_app
    repo,actor,_=setup
    monkeypatch.setenv('OWNER_ID','12345')
    with repo.connection() as db:db.execute('UPDATE studio_users SET telegram_id=12345 WHERE id=%s',(actor,))
    allow(repo);ident=approved(repo,actor,title='Native preview fixture')
    app=create_app(repo);app.on_startup.clear();app.on_cleanup.clear()
    async with TestServer(app) as server,async_playwright() as pw:
        browser=await pw.chromium.launch();page=await browser.new_page(viewport={'width':390 if mobile else 1280,'height':844})
        errors=[];page.on('pageerror',lambda e:errors.append(str(e)));page.on('dialog',lambda d:d.accept())
        await page.goto(str(server.make_url('/#platforms')))
        await page.locator('#login-form [name=username]').fill('publisher')
        await page.locator('#login-form [name=password]').fill('strong publishing password')
        await page.locator('#login-form button').click()
        await expect(page.locator('#discord-preview')).to_be_visible()
        form=page.locator('#discord-preview')
        await form.locator('[name=item_id]').fill(str(ident))
        await form.locator('[name=guild_id]').select_option('123')
        await form.locator('[name=target]').select_option('both')
        await form.locator('button').click()
        await expect(page.locator('.discord-preview')).to_contain_text('Native preview fixture')
        await expect(page.locator('#discord-preview-result')).to_contain_text('Telegram · одно фото')
        await page.locator('#queue-discord').click()
        await expect(page.locator('#discord-deliveries')).to_contain_text('queued')
        await page.locator('#discord-resume').click()
        await expect(page.locator('#page')).to_contain_text('Доставка Discord: разрешена')
        job=delivery.claim(repo)
        delivery.receipt(repo,{'id':job['id'],'claim_token':job['claim_token'],'state':'uncertain','message_id':None})
        assert repo.query('SELECT state FROM azella_platform_deliveries')[0]['state']=='uncertain'
        await page.reload()
        try:await expect(page.locator('[data-delivery-reconcile]')).to_be_visible()
        except AssertionError:
            raise AssertionError({'url':page.url,'errors':errors,'body':await page.locator('body').inner_text()}) from None
        form=page.locator('[data-delivery-reconcile]')
        await form.locator('[name=message_id]').fill('789')
        await form.locator('[name=evidence]').fill('Verified synthetic message fixture')
        await form.locator('button').click()
        await expect(page.locator('#discord-deliveries')).to_contain_text('sent 789')
        await page.locator('#discord-pause').click()
        await expect(page.locator('#page')).to_contain_text('Доставка Discord: приостановлена')
        assert repo.query('SELECT count(*) AS n FROM studio_catalog_outbox')[0]['n']==1
        assert repo.query('SELECT outcome FROM azella_delivery_receipts')[0]['outcome']=='reconciled'
        assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        assert not errors
        await browser.close()
