"""Real signed Discord client -> local Core HTTP -> disposable PostgreSQL.

Install the matching Discord candidate wheel for this optional cross-repo suite.
No Gateway, provider, production data, or external Discord sends are used.
"""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import pytest
from aiohttp.test_utils import TestServer
from azella.studio.server import create_app
from azella_core.api import service, studio, delivery
from test_catalog_publishing import setup, approved
from test_multiplatform_core import keys, allow

core_module = pytest.importorskip('azella_discord.core')
from azella_discord.runtime import Azella
from azella_discord.delivery import deliver_once


def application(repo):
    app=create_app(repo)
    app.on_startup.clear();app.on_cleanup.clear()
    return app


def interaction():
    return NS(user=NS(id=42,roles=[]),guild_id=123,channel_id=456,
              response=NS(defer=AsyncMock()),followup=NS(send=AsyncMock()))


async def test_real_adapter_register_search_media_and_revocation(setup,keys):
    repo,actor,_=setup;ident=approved(repo,actor)
    async with TestServer(application(repo)) as server:
        client=core_module.CoreClient(core_module.Settings(str(server.make_url('/')),'discord-test','a'*40))
        try:
            bot=Azella(client)
            guild=NS(id=123,name='Integration test',text_channels=[NS(id=456,name='books')])
            await bot.register(guild)
            assert repo.query("SELECT state,known_channels FROM azella_guilds WHERE id='123'")[0]=={
                'state':'pending','known_channels':[{'id':'456','name':'books'}]}
            denied=interaction();await bot.execute(denied,'search',query='')
            assert 'embed' not in denied.followup.send.call_args.kwargs
            assert 'Доступ закрыт' in denied.followup.send.call_args.args[0]
            allow(repo)
            allowed=interaction();await bot.execute(allowed,'record',id=ident)
            kwargs=allowed.followup.send.call_args.kwargs
            assert kwargs['ephemeral'] is True and kwargs['embed'].title==repo.item(ident)['title']
            assert kwargs['file'].fp.getvalue()==service.media(repo,ident)[0]
            nonces=repo.query('SELECT nonce FROM azella_core_nonces')
            assert len(nonces)==5 and len({row['nonce'] for row in nonces})==5
            with repo.connection() as db:db.execute("UPDATE azella_guilds SET state='suspended' WHERE id='123'")
            revoked=interaction();await bot.execute(revoked,'record',id=ident)
            assert 'embed' not in revoked.followup.send.call_args.kwargs
            assert bot.active==0
        finally:await client.close()


async def test_real_delivery_claim_image_authorization_and_receipt(setup,keys,monkeypatch):
    import azella_discord.delivery as adapter
    repo,actor,_=setup;ident=approved(repo,actor);allow(repo)
    monkeypatch.setattr(studio,'owner',lambda *a:None)
    r=service.record(repo,ident)
    job=delivery.enqueue(repo,{'id':actor},{'item_id':ident,'revision':r['revision'],
        'guild_id':'123','channel_id':'456','confirmation':'QUEUE_DISCORD'})
    with repo.connection() as db:db.execute('UPDATE azella_discord_delivery_policy SET enabled=true,paused=false')
    class Channel:
        guild=NS(id=123)
        send=AsyncMock(return_value=NS(id=789))
    channel=Channel();monkeypatch.setattr(adapter.discord,'TextChannel',Channel)
    async with TestServer(application(repo)) as server:
        client=core_module.CoreClient(core_module.Settings(str(server.make_url('/')),'discord-test','a'*40))
        try:
            bot=NS(core=client,get_channel=lambda _:channel)
            assert await deliver_once(bot)
            assert not await deliver_once(bot)
            channel.send.assert_awaited_once()
            assert channel.send.call_args.kwargs['nonce']=='azella:'+str(job['id'])
            stored=repo.query('SELECT state,receipt FROM azella_platform_deliveries WHERE id=%s',(job['id'],))[0]
            assert stored=={'state':'sent','receipt':'789'}
            assert repo.query('SELECT message_id FROM azella_delivery_receipts WHERE delivery_id=%s',(job['id'],))==[{'message_id':'789'}]
            assert repo.query('SELECT * FROM studio_catalog_publications')==[]
        finally:await client.close()
