"""Synthetic Gateway/components/send failures; no token or remote message."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import pytest
from azella_discord.core import CoreError
from azella_discord.runtime import Azella
from azella_discord.components import ResultPicker,SettingsView
from azella_discord.delivery import deliver_once
from test_discord import record


async def test_components_reject_other_actor_and_guild():
    bot=Azella(NS(request=AsyncMock(),close=AsyncMock()))
    context={'user_id':'42','guild_id':'123'}
    for view in (ResultPicker(bot,context,[record()]),SettingsView(bot,context,{})):
        for user,guild in ((43,123),(42,124)):
            i=NS(user=NS(id=user),guild_id=guild,response=NS(send_message=AsyncMock()))
            assert not await view.interaction_check(i)
            i.response.send_message.assert_awaited_once()
    bot.core.request.assert_not_awaited()


async def test_reconnect_registration_does_not_spawn_extra_workers():
    core=NS(request=AsyncMock(return_value={}),close=AsyncMock());bot=Azella(core)
    guild=NS(id=123,name='Synthetic',text_channels=[NS(id=456,name='books')])
    bot._connection._guilds={123:guild}
    await bot.on_ready();await bot.on_ready()
    assert [c.args[0] for c in core.request.call_args_list]==['/core/v1/guilds/discover','/core/v1/guilds/observe']*2
    assert bot.delivery_task is None and bot.heartbeat_task is None


@pytest.mark.parametrize('failure',['preflight','timeout','cancelled','receipt'])
async def test_delivery_failure_boundaries_never_resend(monkeypatch,failure):
    import azella_discord.delivery as module
    job={'id':1,'guild_id':'123','channel_id':'456','claim_token':'proof','record':record()}
    job['record']['has_image']=False
    class Channel:
        guild=NS(id=123)
        send=AsyncMock(return_value=NS(id=789))
    channel=Channel()
    if failure=='timeout':channel.send.side_effect=TimeoutError()
    if failure=='cancelled':channel.send.side_effect=asyncio.CancelledError()
    monkeypatch.setattr(module.discord,'TextChannel',Channel)
    calls=[]
    async def request(path,data):
        calls.append((path,data))
        if path.endswith('claim'):return {'job':job}
        if failure=='preflight' and path.endswith('authorize'):raise CoreError(403)
        if failure=='receipt' and path.endswith('receipt'):raise CoreError(503)
        return {'ok':True}
    bot=NS(core=NS(request=request),get_channel=lambda _:channel)
    if failure=='cancelled':
        with pytest.raises(asyncio.CancelledError):await deliver_once(bot)
    elif failure=='receipt':
        with pytest.raises(CoreError):await deliver_once(bot)
    else:assert await deliver_once(bot)
    assert channel.send.await_count==(0 if failure=='preflight' else 1)
    receipt=calls[-1][1]
    assert receipt['state']=={'preflight':'failed','timeout':'uncertain','cancelled':'uncertain','receipt':'sent'}[failure]
    assert receipt['message_id']==('789' if failure=='receipt' else None)
    assert sum(path.endswith('claim') for path,_ in calls)==1


async def test_selected_record_rechecks_current_identity():
    core=NS(request=AsyncMock(side_effect=CoreError(403)),close=AsyncMock());bot=Azella(core)
    i=NS(user=NS(id=42,roles=[]),guild_id=123,channel_id=456,response=NS(defer=AsyncMock()),followup=NS(send=AsyncMock()))
    await bot.execute(i,'record',id=1)
    assert core.request.call_args.args==('/core/v1/library/record',{'user_id':'42','guild_id':'123','channel_id':'456','role_ids':[],'id':1,'limit':10})
    assert 'embed' not in i.followup.send.call_args.kwargs
