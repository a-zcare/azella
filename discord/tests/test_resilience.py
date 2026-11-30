"""Failure recovery using real SDK serialization and fake transports only."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import httpx
import pytest
from discord.http import handle_message_parameters

from azella_discord.core import CoreClient, CoreError, Settings
from azella_discord.components import ChannelModal
from azella_discord.delivery import deliver_once, worker
from azella_discord.runtime import Azella
from test_discord import record


@pytest.mark.parametrize('body', [b'[]', b'null', b'"ok"', b'42', b'{broken'])
async def test_invalid_core_response_becomes_controlled_error(body):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, content=body)
    )) as transport:
        client = CoreClient(Settings('http://127.0.0.1:8080', 'test', 's'*40), transport)
        with pytest.raises(CoreError):
            await client.request('/core/v1/runtime/heartbeat', {'connected': True})


async def test_registration_recovers_without_gateway_reconnect():
    core = NS(request=AsyncMock(side_effect=CoreError(503)), close=AsyncMock())
    bot = Azella(core)
    guild = NS(id=123, name='Test', text_channels=[])
    bot._connection._guilds = {123: guild}
    await bot.on_ready()
    assert list(bot.pending_guilds) == [123]
    core.request.side_effect = None
    core.request.return_value = {}
    bot._ready = asyncio.Event()
    bot._ready.set()
    await bot.retry_registration()
    assert not bot.pending_guilds
    assert core.request.call_args.args[0] == '/core/v1/guilds/discover'


async def test_failing_guild_does_not_starve_other_pending_guilds():
    core = NS(request=AsyncMock(side_effect=CoreError(503)), close=AsyncMock())
    bot = Azella(core)
    bot._connection._guilds = {n: NS(id=n, name='Test', text_channels=[]) for n in (123, 456)}
    bot._ready = asyncio.Event()
    bot._ready.set()
    await bot.on_ready()
    core.request.reset_mock()
    await bot.retry_registration()
    await bot.retry_registration()
    assert [c.args[1]['guild_id'] for c in core.request.call_args_list] == ['123', '456']
    bot.guild_config_cache['123'] = (0, {})
    await bot.on_guild_remove(bot.get_guild(123))
    assert 123 not in bot.pending_guilds and '123' not in bot.guild_config_cache


async def test_shutdown_before_gateway_ready_does_not_wait_or_claim():
    bot = NS(wait_until_ready=AsyncMock(side_effect=lambda: None),
             stop_event=asyncio.Event(), core=NS(request=AsyncMock()))
    async def never_ready():
        await asyncio.Event().wait()
    bot.wait_until_ready = never_ready
    task = asyncio.create_task(worker(bot))
    await asyncio.sleep(0)
    bot.stop_event.set()
    await asyncio.wait_for(task, 0.5)
    bot.core.request.assert_not_awaited()


@pytest.mark.parametrize('channels', [{'recipe': None}, {'recipe': []}, {'recipe': True},
                                     {'recipe': 123}, {'recipe': '0'}, {'recipe': '１２３'}])
async def test_invalid_channel_modal_never_writes_core(channels):
    core = NS(request=AsyncMock())
    bot = NS(core=core, context=lambda i: {})
    modal = ChannelModal(bot, {'channels': {}, 'revision': 1})
    modal.mapping._value = json.dumps(channels)
    i = NS(guild=NS(get_channel_or_thread=lambda _: None), guild_id=123,
           response=NS(defer=AsyncMock()), followup=NS(send=AsyncMock()))
    await modal.on_submit(i)
    core.request.assert_not_awaited()
    i.followup.send.assert_awaited_once()


@pytest.mark.parametrize('has_image', [False, True])
async def test_delivery_nonce_is_stable_and_enforced_by_sdk(monkeypatch, has_image):
    import azella_discord.delivery as module
    r = record()
    r['has_image'] = has_image
    job = {'id': 123, 'guild_id': '123', 'channel_id': '456',
           'claim_token': 'proof', 'record': r}
    class Channel:
        guild = NS(id=123)
        send = AsyncMock(return_value=NS(id=789))
    channel = Channel()
    monkeypatch.setattr(module.discord, 'TextChannel', Channel)
    async def request(path, data, **kwargs):
        if path.endswith('claim'):return {'job': job}
        if path.endswith('image'):return b'image'
        return {'ok': True}
    bot = NS(core=NS(request=request), get_channel=lambda _: channel)
    await deliver_once(bot)
    kwargs = channel.send.call_args.kwargs
    assert kwargs['nonce'] == 'azella:123'
    with handle_message_parameters(**kwargs) as params:
        payload = json.loads(params.multipart[0]['value']) if has_image else params.payload
        assert payload['nonce'] == 'azella:123' and payload['enforce_nonce'] is True
        assert payload['allowed_mentions']['parse'] == []
