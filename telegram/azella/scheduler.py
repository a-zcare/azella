"""Conservative scheduled publication: reserve once, never retry uncertain sends."""
import json
from datetime import datetime, timezone

from azella.media import send_card,MediaError


def parse_when(value):
    when = datetime.fromisoformat(value)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc)


async def run_due(store, bot, chat_id, topics):
    for job in await store.due_posts():
        scope = topics.get(job['thread_id'])
        category = job['category']
        if (not chat_id or job['chat_id'] != chat_id or
                scope != ('media' if category in ('movie', 'series') else category)):
            continue
        from azella.modules import configuration_path,enabled
        from azella.platform_access import background_allowed
        root,configured=configuration_path(store.path)
        if not enabled('publishing',root,chat_id) or not background_allowed(root,'publishing',job.get('created_by'),chat_id):continue
        if not await store.claim_post(job['id']):
            continue
        try:
            item = await store.random(0, category)
            if item:
                await send_card(
                    lambda text, **kw: bot.send_message(job['chat_id'], text, **kw),
                    lambda photo, **kw: bot.send_photo(job['chat_id'], photo, **kw),
                    item['category'], json.loads(item['payload']),
                    message_thread_id=job['thread_id'], message_type='permanent_catalog')
            await store.finish_post(job['id'])
            await store.audit('schedule_completed', None, {'id': job['id'], 'published': bool(item)})
        except MediaError:
            await store.audit('schedule_needs_review',None,{'id':job['id'],'reason':'single_photo_catalog_review_required'})
        except Exception as exc:
            # No exception messages: Telegram/provider errors may contain private text.
            await store.audit('schedule_uncertain', None, {'id': job['id'], 'error': type(exc).__name__})
