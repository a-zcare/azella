"""Synthetic PostgreSQL contracts. No Discord/Telegram/Gemini network calls."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from aiohttp.test_utils import TestClient,TestServer
from azella_core.api import auth,service,ai,delivery,studio
from azella.studio.server import create_app
from test_catalog_publishing import setup,approved

@pytest.fixture
def principal():return auth.Principal('discord-test','discord',frozenset({'library:read','guild:register','runtime:write','identity:link','ai:ask','delivery:work'}))

@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setenv('AZELLA_CORE_CREDENTIALS',json.dumps({'discord-test':{'platform':'discord','secret':'a'*40,'scopes':['library:read','guild:register','runtime:write','identity:link','ai:ask','delivery:work']}}))

def headers(body,path='/core/v1/library/search',nonce='a'*32,ts=None):
    ts=str(int(time.time())) if ts is None else str(ts)
    return {'X-Azella-Key':'discord-test','X-Azella-Time':ts,'X-Azella-Nonce':nonce,'X-Azella-Signature':auth.signature('a'*40,'POST',path,ts,nonce,body),'Content-Type':'application/json'}

def allow(repo,guild='123',commands=None):
    service.discover(repo,{'guild_id':guild,'name':'Synthetic guild'})
    with repo.connection() as db:
        db.execute("UPDATE azella_guilds SET state='approved',library_enabled=true,channels=%s::jsonb,commands=%s::jsonb WHERE id=%s",(json.dumps({'book':'456','recipe':'456'}),json.dumps(commands or ['search','random','library','ask']),guild))

def test_hmac_binding_replay_expiry_and_wrong_platform_claim(repo,keys):
    body=b'{}';h=headers(body)
    p=auth.verify(repo,h,'POST','/core/v1/library/search',body)
    assert p.platform=='discord'
    with pytest.raises(PermissionError):auth.verify(repo,h,'POST','/core/v1/library/search',body)
    for target,b in [('/core/v1/library/random',body),('/core/v1/library/search',b'{"platform":"telegram"}')]:
        with pytest.raises(PermissionError):auth.verify(repo,h,'POST',target,b)
    with pytest.raises(PermissionError):auth.verify(repo,headers(body,nonce='b'*32,ts=int(time.time())-61),'POST','/core/v1/library/search',body)
    assert len(repo.query('SELECT * FROM azella_core_nonces'))==1

def test_discovery_does_not_reset_owner_suspension(repo,principal):
    assert service.discover(repo,{'guild_id':'123','name':'First'})['state']=='pending'
    with pytest.raises(PermissionError):service.scope_access(repo,principal,{'user_id':'42','guild_id':'123'},'search',library=True)
    allow(repo)
    assert service.scope_access(repo,principal,{'user_id':'42','guild_id':'123'},'search',library=True)['id']=='123'
    with repo.connection() as db:db.execute("UPDATE azella_guilds SET state='suspended' WHERE id='123'")
    assert service.discover(repo,{'guild_id':'123','name':'Again'})['state']=='suspended'
    with pytest.raises(PermissionError):service.guild_access(repo,'123')

def test_library_projection_and_reviewed_only(setup,principal):
    repo,actor,_=setup;allow(repo)
    ident=approved(repo,actor)
    draft=repo.put({'kind':'book','title':'private draft','attributes':{'author':'A'}},actor)
    rows=service.library(repo,{'query':'','limit':10})['records']
    assert [r['id'] for r in rows]==[ident]
    assert service.record(repo,ident)['stable_id']==rows[0]['stable_id']
    assert 'sources' not in rows[0] and 'attributes' not in rows[0]
    with pytest.raises(LookupError):service.record(repo,draft)
    with pytest.raises(PermissionError):service.scope_access(repo,principal,{'user_id':'42','guild_id':None},'search',library=True)
    with pytest.raises(PermissionError):service.scope_access(repo,auth.Principal('t','telegram',frozenset()),{'user_id':'42','guild_id':'123'},'search',library=True)

def test_link_proves_two_namespaces_one_time(repo,principal):
    tg=auth.Principal('telegram','telegram',frozenset())
    token=service.link_start(repo,principal,{'user_id':'42'})['code']
    assert token not in str(repo.query('SELECT * FROM azella_link_challenges'))
    with pytest.raises(PermissionError):service.link_complete(repo,principal,{'user_id':'77','code':token})
    assert service.link_complete(repo,tg,{'user_id':'77','code':token})['permissions_shared'] is False
    with pytest.raises(PermissionError):service.link_complete(repo,tg,{'user_id':'88','code':token})
    assert repo.query('SELECT * FROM azella_account_links')[0]['discord_id']=='42'
    service.unlink(repo,principal,{'user_id':'42'});assert not repo.query('SELECT * FROM azella_account_links')

def enable_ai(repo):
    allow(repo)
    with repo.connection() as db:
        db.execute('UPDATE azella_ai_policy SET enabled=true')
        db.execute("INSERT INTO azella_ai_grants(platform,user_id,scope,enabled,daily_requests,daily_tokens) VALUES('discord','42','123',true,3,20000)")

def test_atomic_daily_quota_prevents_parallel_bypass(repo,principal):
    enable_ai(repo)
    with repo.connection() as db:
        db.execute('UPDATE azella_ai_policy SET concurrency=10,tpm=100000')
        db.execute('UPDATE azella_ai_grants SET daily_tokens=30000')
    def reserve(n):
        try:ai.reserve(repo,principal,{'user_id':'42','guild_id':'123','request_id':str(n)});return True
        except BlockingIOError:return False
    with ThreadPoolExecutor(max_workers=8) as pool:results=list(pool.map(reserve,range(10)))
    assert sum(results)==3
    assert len(repo.query("SELECT * FROM azella_ai_requests WHERE status='reserved'"))==3
    ai.finish(repo,principal,next(r['request_id'] for r in repo.query('SELECT request_id FROM azella_ai_requests')),'failed')
    assert reserve(20)

async def test_ai_errors_do_not_charge_success_and_context_is_not_stored(repo,principal):
    enable_ai(repo);provider=SimpleNamespace(generate=AsyncMock(side_effect=RuntimeError('provider secret')))
    gateway=ai.AIService(repo,provider)
    with pytest.raises(RuntimeError):await gateway.ask(principal,{'user_id':'42','guild_id':'123','request_id':'1','question':'private prompt'})
    assert repo.query('SELECT status FROM azella_ai_requests')[0]['status']=='failed'
    provider.generate=AsyncMock(return_value=SimpleNamespace(text='Answer',input_tokens=10,output_tokens=5))
    assert (await gateway.ask(principal,{'user_id':'42','guild_id':'123','request_id':'2','question':'another prompt'}))['memory']=='disabled'
    assert 'private prompt' not in str(repo.query('SELECT * FROM azella_ai_requests'))
    with pytest.raises(PermissionError):await gateway.ask(principal,{'user_id':'43','guild_id':'123','request_id':'3','question':'hi'})

async def test_core_http_rejects_unsigned_and_uses_signed_origin(setup,keys):
    repo,actor,_=setup;allow(repo);approved(repo,actor)
    app=create_app(repo)
    # Tests exercise handlers with synthetic migrated repository, no workers.
    app.on_startup.clear();app.on_cleanup.clear()
    async with TestClient(TestServer(app)) as client:
        unsigned=await client.post('/core/v1/library/search',json={'user_id':'42','guild_id':'123'})
        assert unsigned.status==403
        raw=b'{"user_id":"42","guild_id":"123","platform":"telegram"}'
        r=await client.post('/core/v1/library/search',data=raw,headers=headers(raw))
        assert r.status==200 and len((await r.json())['records'])==1
        r=await client.post('/core/v1/library/search',data=raw,headers=headers(raw))
        assert r.status==403
        raw=b'{"user_id":"42","guild_id":"999"}'
        r=await client.post('/core/v1/library/search',data=raw,headers=headers(raw,nonce='b'*32))
        assert r.status==403

def test_delivery_isolated_receipts_and_uncertain_no_retry(setup,monkeypatch):
    repo,actor,_=setup;allow(repo);ident=approved(repo,actor)
    monkeypatch.setattr(studio,'owner',lambda *a:None)
    r=service.record(repo,ident)
    job=delivery.enqueue(repo,{'id':actor},{'item_id':ident,'revision':r['revision'],'guild_id':'123','channel_id':'456','confirmation':'QUEUE_DISCORD'})
    assert delivery.claim(repo) is None
    with repo.connection() as db:db.execute('UPDATE azella_discord_delivery_policy SET enabled=true,paused=false')
    claim=delivery.claim(repo);assert claim['id']==job['id']
    delivery.receipt(repo,{'id':job['id'],'claim_token':claim['claim_token'],'state':'sent','message_id':'789'})
    assert delivery.enqueue(repo,{'id':actor},{'item_id':ident,'revision':r['revision'],'guild_id':'123','channel_id':'456','confirmation':'QUEUE_DISCORD'})['id']==job['id']
    assert delivery.claim(repo) is None
    assert repo.query('SELECT * FROM studio_catalog_publications')==[]
    assert repo.query('SELECT state FROM azella_platform_deliveries')[0]['state']=='sent'
    with pytest.raises(PermissionError):delivery.receipt(repo,{'id':job['id'],'claim_token':'wrong','state':'sent','message_id':'789'})

def test_repeat_migration_preserves_records_and_admission(setup):
    repo,actor,_=setup;allow(repo);ident=approved(repo,actor);before=repo.item(ident)
    repo.migrate();repo.migrate()
    assert repo.item(ident)==before
    assert service.guild_access(repo,'123')['state']=='approved'
    assert repo.query('SELECT * FROM azella_discord_delivery_policy')[0]['enabled'] is False

def test_owner_cannot_be_claimed_by_discord_admin(repo,principal):
    with pytest.raises(PermissionError):studio.overview(repo,{'id':1,'role':'admin','telegram_id':None,'discord_admin':True})

@pytest.mark.parametrize('mobile',[False,True])
@pytest.mark.skipif(__import__('os').getenv('STUDIO_BROWSER_TESTS')!='1',reason='Explicit browser opt-in')
async def test_platform_studio_approval_browser(setup,monkeypatch,mobile):
    from playwright.async_api import async_playwright,expect
    repo,actor,_=setup
    monkeypatch.setenv('OWNER_ID','12345')
    with repo.connection() as db:db.execute('UPDATE studio_users SET telegram_id=12345 WHERE id=%s',(actor,))
    service.discover(repo,{'guild_id':'123','name':'Synthetic Discord server'})
    approved(repo,actor)
    app=create_app(repo);app.on_startup.clear();app.on_cleanup.clear()
    async with TestServer(app) as server,async_playwright() as pw:
        browser=await pw.chromium.launch();page=await browser.new_page(viewport={'width':390 if mobile else 1280,'height':844})
        errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
        await page.goto(str(server.make_url('/#platforms')))
        await page.locator('#login-form [name=username]').fill('publisher')
        await page.locator('#login-form [name=password]').fill('strong publishing password')
        await page.locator('#login-form button').click()
        await expect(page.locator('#guild-list')).to_contain_text('Synthetic Discord server')
        await page.locator('#guild-list details summary').click()
        form=page.locator('[data-guild="123"]')
        await form.locator('[name=library_enabled]').check()
        await form.locator('[name=channel_book]').fill('456')
        await form.locator('button').click()
        await expect(page.locator('[data-guild="123"] small')).to_contain_text('approved')
        await page.locator('#platform-selector').select_option('telegram')
        await expect(page.locator('[data-platform="discord"]').first).to_be_hidden()
        await page.locator('#platform-selector').select_option('discord')
        await expect(page.locator('[data-platform="discord"]').first).to_be_visible()
        assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        assert not errors
        assert service.guild_access(repo,'123',library=True)['channels']=={'book':'456'}
        await browser.close()

def test_core_rate_limit_is_durable(repo,keys):
    with repo.connection() as db:
        for n in range(120):db.execute('INSERT INTO azella_core_nonces(key_id,nonce) VALUES(%s,%s)',('discord-test','seed-'+str(n)))
    with pytest.raises(BlockingIOError):auth.verify(repo,headers(b'{}'),'POST','/core/v1/library/search',b'{}')

def test_uncertain_delivery_never_reclaims_and_suspension_cancels(setup,monkeypatch):
    repo,actor,_=setup;allow(repo);ident=approved(repo,actor);monkeypatch.setattr(studio,'owner',lambda *a:None)
    r=service.record(repo,ident)
    job=delivery.enqueue(repo,{'id':actor},{'item_id':ident,'revision':r['revision'],'guild_id':'123','channel_id':'456','confirmation':'QUEUE_DISCORD'})
    with repo.connection() as db:db.execute('UPDATE azella_discord_delivery_policy SET enabled=true,paused=false')
    claim=delivery.claim(repo)
    delivery.receipt(repo,{'id':job['id'],'claim_token':claim['claim_token'],'state':'uncertain','message_id':None})
    with repo.connection() as db:db.execute("UPDATE azella_discord_delivery_policy SET next_at=now()-interval '1 minute'")
    assert delivery.claim(repo) is None
    assert repo.query('SELECT attempts FROM azella_platform_deliveries')[0]['attempts']==1

def test_core_credentials_redacted_even_as_nested_json(monkeypatch):
    import logging
    from azella.runtime import PrivateLogFilter
    monkeypatch.setenv('AZELLA_CORE_CREDENTIALS',json.dumps({'discord':{'secret':'do-not-leak-this-service-key'}}))
    record=logging.LogRecord('x',20,'x',1,'failure do-not-leak-this-service-key',(),None)
    assert PrivateLogFilter().filter(record)
    assert 'do-not-leak' not in record.getMessage()
