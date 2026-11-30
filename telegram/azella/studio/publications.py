"""Official API adapters. Ambiguous delivery is never retried automatically."""
import asyncio
import os
import json
import hashlib
import httpx


class Retryable(Exception):
    def __init__(self, seconds=60):
        self.seconds = max(1, min(int(seconds), 86400))


class Rejected(Exception):
    pass


class Uncertain(Exception):
    pass


def allowed_destination(post):
    variable = 'STUDIO_TELEGRAM_DESTINATIONS' if post['channel'] == 'telegram' else 'META_PAGE_ID'
    return post['destination'] in {x.strip() for x in os.getenv(variable, '').split(',') if x.strip()}


def post_key(channel,destination,thread_id,media_id,body,album=()):
    media=str(media_id) if not album else 'album:'+','.join(map(str,album))
    return hashlib.sha256(f'{channel}\0{destination}\0{thread_id}\0{media}\0{body}'.encode()).hexdigest()


async def media_bytes(media):
    from pathlib import Path
    key=media['digest']
    if not isinstance(key,str) or len(key)!=64 or any(c not in '0123456789abcdef' for c in key):
        raise Rejected('invalid_media_digest')
    path=Path(os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'))/key
    try:
        if path.is_symlink() or path.parent.is_symlink():raise Rejected('unsafe_media_path')
        if path.stat().st_size>(10 if media['mime'] in ('image/jpeg', 'image/png', 'image/webp') else 12)*1024*1024:raise Rejected('media_too_large')
        content=await asyncio.to_thread(path.read_bytes)
    except OSError:raise Rejected('media_missing') from None
    if hashlib.sha256(content).hexdigest()!=key:raise Rejected('media_checksum_mismatch')
    return content


async def deliver(post, client=None):
    if not allowed_destination(post):
        raise Rejected('destination_not_allowed')
    channel, files = post['channel'], None
    if channel == 'telegram':
        token = os.getenv('BOT_TOKEN', '')
        if not token:
            raise Rejected('telegram_not_configured')
        url = f'https://api.telegram.org/bot{token}/sendMessage'
        payload = {'chat_id': post['destination'], 'text': post['body']}
        if post.get('thread_id'):
            payload['message_thread_id'] = post['thread_id']
        headers = {}
        album=post.get('album') or []
        if album:
            if not 2<=len(album)<=10 or any(m['mime'] not in ('image/jpeg', 'image/png', 'image/webp') for m in album):raise Rejected('invalid_album')
            files={};group=[];total=0
            for index,media in enumerate(album):
                content=await media_bytes(media);total+=len(content)
                if total>30*1024*1024:raise Rejected('album_too_large')
                field='photo'+str(index)
                files[field]=(media['filename'],content,media['mime'])
                entry=dict(type='photo',media='attach://'+field)
                if index==0:entry['caption']=post['body']
                group.append(entry)
            payload.pop('text')
            payload['media']=json.dumps(group,ensure_ascii=False)
            url=f'https://api.telegram.org/bot{token}/sendMediaGroup'
        elif post.get('media_digest'):
            media=dict(digest=post['media_digest'],mime=post['media_mime'],filename=post.get('media_filename','azella-file'))
            content=await media_bytes(media)
            photo=media['mime'] in ('image/jpeg', 'image/png', 'image/webp')
            method,field=('sendPhoto','photo') if photo else ('sendDocument','document')
            url=f'https://api.telegram.org/bot{token}/{method}'
            payload['caption']=payload.pop('text')
            files={field:(media['filename'],content,media['mime'])}

    else:
        # Explicit version and page token configured by the operator after Meta review.
        version, token = os.getenv('META_GRAPH_VERSION', ''), os.getenv('META_PAGE_ACCESS_TOKEN', '')
        import re
        if not re.fullmatch(r'v\d+\.\d+', version) or not token or not post['destination'].isdigit():
            raise Rejected('facebook_not_configured')
        url = f'https://graph.facebook.com/{version}/{post["destination"]}/feed'
        payload, headers = {'message': post['body']}, {'Authorization': 'Bearer ' + token}
    own = client is None
    client = client or httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False)
    try:
        try:
            response = await client.post(url, **({'data':payload, 'files':files} if files else {'json':payload}), headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise Retryable(60) from None
        except (httpx.HTTPError, TimeoutError):
            raise Uncertain('transport_uncertain') from None
        if response.status_code == 429:
            try:
                seconds = response.json().get('parameters', {}).get('retry_after', 60)
            except ValueError:
                seconds = 60
            raise Retryable(seconds)
        if response.status_code >= 500 or response.status_code in (408, 425):
            raise Uncertain('upstream_uncertain')
        if not 200 <= response.status_code < 300:
            raise Rejected('api_rejected_' + str(response.status_code))
        try:
            data = response.json()
            if channel=='telegram' and post.get('album'):
                messages=data['result']
                if not data.get('ok') or not isinstance(messages,list) or len(messages)!=len(post['album']) or any(type(m.get('message_id'))is not int for m in messages):
                    raise Uncertain('album_response_uncertain')
                return ','.join(str(m['message_id']) for m in messages)
            ident = data['result']['message_id'] if channel == 'telegram' and data.get('ok') else data['id']
            return str(ident)
        except (ValueError, KeyError, TypeError):
            raise Uncertain('response_uncertain') from None
    finally:
        if own:
            await client.aclose()


async def publish_one(repo, send=deliver):
    from azella.studio.operations import work_paused,user_work_allowed
    if await asyncio.to_thread(work_paused):return False
    row = await asyncio.to_thread(repo.claim)
    if not row:
        return False
    try:
        destination=str(row.get('destination',''))
        group=int(destination) if row.get('channel')=='telegram' and destination.startswith('-') and destination[1:].isdigit() else None
        if not await asyncio.to_thread(user_work_allowed,repo,row.get('created_by'),'publishing',group):
            await asyncio.to_thread(repo.finish,row['id'],'scheduled',error='access_paused',retry_after=60)
            return False
        remote_id = await send(row)
        await asyncio.to_thread(repo.finish, row['id'], 'sent', remote_id)
    except Retryable as exc:
        await asyncio.to_thread(repo.finish, row['id'], 'scheduled' if row['attempts'] < 5 else 'failed',
                                error='retryable', retry_after=max(exc.seconds, 2 ** row['attempts'] * 15))
    except Rejected as exc:
        await asyncio.to_thread(repo.finish, row['id'], 'failed', error=str(exc)[:100])
    except Exception:
        await asyncio.to_thread(repo.finish, row['id'], 'uncertain', error='delivery_uncertain')
    # A killed worker leaves status=sending, which cannot be reclaimed automatically.
    return True


async def worker(repo):
    import logging
    while True:
        try:
            from azella.modules import enabled
            active=await asyncio.to_thread(enabled,'publishing')
            from azella.catalog_publishing import publish_one as catalog_publish_one
            catalog_worked=await catalog_publish_one(repo) if active else False
            worked=await publish_one(repo) if active else False
            worked=worked or catalog_worked
            from azella.studio.operations import heartbeat
            await asyncio.to_thread(heartbeat,repo,'publications')
            await asyncio.sleep(1 if worked else 10)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger('studio').error('publication_worker_error')
            await asyncio.sleep(10)
