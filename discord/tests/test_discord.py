import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
import httpx
from azella_discord.core import Settings,CoreClient,CoreError
from azella_discord.cards import render,CardLimitError
from azella_discord.runtime import Azella

def record(**kw):return dict(id=1,revision=2,title='Azella',category='recipe',description='Описание',metadata={'ingredients':[{'name':'Salt','amount':'1 g'}],'steps':'Mix everything.'},tags=['Test'],has_image=True,**kw)

def test_one_embed_preserves_recipe():
    r=record();e=render(r,image=True)
    assert len(e)<=6000 and len(e.fields)<=25 and e.image.url=='attachment://azella.webp'
    assert 'Salt' in e.fields[0].value and 'Mix everything.' in e.fields[1].value
    assert e.footer.text.endswith('r2')

def test_block_oversize_instead_of_silent_truncation():
    r=record();r['metadata']['steps']='essential text'*1000
    with pytest.raises(CardLimitError):render(r)
    r=record();r['title']='x'*257
    with pytest.raises(CardLimitError):render(r)

@pytest.mark.parametrize('url',['http://core.example','https://u:p@example.com','https://example.com/x','file:///tmp/core'])
def test_tls_and_url_validation(url):
    with pytest.raises(ValueError):Settings(url,'d','s'*40)

async def test_core_client_contract_signature_and_no_redirect():
    seen=[]
    async def handler(r):
        seen.append(r)
        assert r.headers['X-Azella-Key']=='d' and len(r.headers['X-Azella-Signature'])==64
        return httpx.Response(200,json={'ok':True})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        c=CoreClient(Settings('http://127.0.0.1:8080','d','s'*40),transport)
        assert await c.request('/core/v1/runtime/heartbeat',{'connected':True})=={'ok':True}
        assert json.loads(seen[0].content)=={'connected':True}
        assert 's'*40 not in repr(c.settings)

async def test_interaction_ack_permission_failure_and_no_public_leak():
    core=SimpleNamespace(request=AsyncMock(side_effect=CoreError(403)),close=AsyncMock())
    bot=Azella(core);i=SimpleNamespace(user=SimpleNamespace(id=42),guild_id=123,response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
    await bot.execute(i,'search',query='private')
    i.response.defer.assert_awaited_once_with(ephemeral=True,thinking=True)
    assert i.followup.send.call_args.kwargs['ephemeral'] is True
    assert bot.active==0 and bot.intents.message_content is False
    assert {c.name for c in bot.tree.get_commands()}=={'help','menu','search','random','library','ask','settings','link','unlink','personal','memory','privacy','favorite'}

async def test_bounded_interactions_do_not_call_core_when_busy():
    core=SimpleNamespace(request=AsyncMock(),close=AsyncMock());bot=Azella(core);bot.active=4
    i=SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
    await bot.execute(i,'ask',question='hello')
    core.request.assert_not_awaited()

async def test_delivery_unknown_claim_not_retried():
    from azella_discord.delivery import deliver_once
    core=SimpleNamespace(request=AsyncMock(side_effect=[{'job':{'id':1,'guild_id':'123','channel_id':'456','claim_token':'x','record':record()}},{'ok':True}]))
    bot=SimpleNamespace(core=core,get_channel=lambda _:None)
    assert await deliver_once(bot)
    assert core.request.call_args.args[0]=='/core/v1/delivery/receipt'
    assert core.request.call_args.args[1]['state']=='failed'

def test_utf16_limits_and_recipe_split_preserves_text():
    r=record();r['title']='😀'*129
    with pytest.raises(CardLimitError):render(r)
    r=record();r['metadata']['steps']='😀'*700
    e=render(r)
    from azella_discord.cards import units
    assert all(units(f.value)<=1024 for f in e.fields)
    assert ''.join(f.value for f in e.fields if f.name.startswith('Steps'))==r['metadata']['steps']

async def test_shutdown_is_idempotent():
    core=SimpleNamespace(request=AsyncMock(return_value={'ok':True}),close=AsyncMock())
    bot=Azella(core)
    async with bot:
        await bot.close()
        await bot.close()
    core.close.assert_awaited_once()
    assert core.request.await_count==1
