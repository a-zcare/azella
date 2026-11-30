"""One bounded delivery at a time. Uncertain sends are never retried locally."""
import asyncio
import io
import logging
import discord
from .cards import render,CardLimitError
from .core import CoreError

LOG=logging.getLogger('azella.discord.delivery')

async def deliver_once(bot):
    result=await bot.core.request('/core/v1/delivery/claim',{})
    job=result.get('job')
    if not job:return False
    state='failed';message=None;cancelled=False;send_started=False
    try:
        channel=bot.get_channel(int(job['channel_id']))
        if not isinstance(channel,(discord.TextChannel,discord.Thread)) or str(channel.guild.id)!=job['guild_id']:
            state='failed';return True
        r=job['record'];embed=render(r,image=r['has_image']);kwargs={}
        if r['has_image']:
            image=await bot.core.request('/core/v1/delivery/image',{'id':job['id'],'claim_token':job['claim_token']},binary=True)
            kwargs['file']=discord.File(io.BytesIO(image),filename='azella.webp')
        await bot.core.request('/core/v1/delivery/authorize',{'id':job['id'],'claim_token':job['claim_token']})
        # Keep the same Discord deduplication key throughout SDK transport retries.
        # The Core ledger, not Discord's short nonce window, governs later retries.
        nonce='azella:'+str(job['id'])
        if len(nonce)>25:raise ValueError('Invalid delivery identity')
        send_started=True;state='uncertain'
        sent=await channel.send(embed=embed,nonce=nonce,allowed_mentions=discord.AllowedMentions.none(),**kwargs)
        message=str(sent.id);state='sent'
    except asyncio.CancelledError:cancelled=True
    except (CardLimitError,discord.Forbidden,discord.NotFound):state='failed'
    except Exception:LOG.error('delivery_outcome_uncertain' if send_started else 'delivery_preflight_failed')
    finally:
        # Failure to persist a confirmed receipt leaves the Core job uncertain;
        # no resend/repost or delete occurs. Owner reconciliation is required.
        async def persist():
            async with asyncio.timeout(10):await bot.core.request('/core/v1/delivery/receipt',{'id':job['id'],'claim_token':job['claim_token'],'state':state,'message_id':message})
        pending=asyncio.create_task(persist())
        try:await asyncio.shield(pending)
        except asyncio.CancelledError:
            cancelled=True;await pending
    if cancelled:raise asyncio.CancelledError
    return True

async def worker(bot):
    ready=asyncio.create_task(bot.wait_until_ready())
    stopped=asyncio.create_task(bot.stop_event.wait())
    try:
        await asyncio.wait((ready,stopped),return_when=asyncio.FIRST_COMPLETED)
        if bot.stop_event.is_set():return
        await ready
    finally:
        for task in (ready,stopped):
            if not task.done():task.cancel()
        await asyncio.gather(ready,stopped,return_exceptions=True)
    while not bot.is_closed() and not bot.stop_event.is_set():
        try:await deliver_once(bot)
        except CoreError:LOG.warning('delivery_core_unavailable')
        except Exception:LOG.error('delivery_worker_error')
        try:await asyncio.wait_for(bot.stop_event.wait(),3)
        except asyncio.TimeoutError:pass
