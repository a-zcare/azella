"""Opt-in, rate-limited missing-cover lookup through existing metadata providers."""
import asyncio
import logging
import os
import re
from urllib.parse import urlsplit

import httpx

from azella.studio.accounts import allows
from azella.studio.content_tools import snapshot, write_snapshot
from azella.studio.media import store, validate

MAX_COVER = 2 * 1024 * 1024
LOG = logging.getLogger('studio')


class CoverUnavailable(ValueError):
    def __init__(self, status, note):
        self.status = status
        super().__init__(note)


def allowed_cover_url(url):
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or parsed.username or parsed.password
                or parsed.port not in (None, 443) or parsed.fragment):
            return False
        if parsed.hostname == 'image.tmdb.org':
            return not parsed.query and bool(re.fullmatch(r'/t/p/w(?:342|500)/[A-Za-z0-9_-]+\.(?:jpg|png)', parsed.path))
        if parsed.hostname == 'covers.openlibrary.org':
            return parsed.query in ('', 'default=false') and bool(re.fullmatch(r'/b/id/[0-9]+-[MLS]\.jpg', parsed.path))
    except (ValueError, TypeError):
        pass
    return False


async def find_cover(item):
    from azella_core.providers import enrich
    kind = item['kind']
    attributes = item.get('attributes', {})
    payload = dict(attributes, title=item['title'])
    if kind == 'book':
        if not str(attributes.get('author', '')).strip():
            raise CoverUnavailable('needs_info', 'Укажи автора для точного поиска книги')
        categories = ['book']
    elif kind in ('movie', 'series', 'anime'):
        if not os.getenv('TMDB_API_KEY', '').strip():
            raise CoverUnavailable('needs_setup', 'На сервере не настроен TMDB_API_KEY')
        if not re.fullmatch(r'(18|19|20|21)[0-9]{2}', str(attributes.get('year', ''))):
            raise CoverUnavailable('needs_info', 'Нужен точный год для поиска обложки')
        categories = ['movie', 'series'] if kind == 'anime' else [kind]
    else:
        raise CoverUnavailable('skipped', 'Для этого типа нет источника обложек')
    matches = []
    for category in categories:
        result, confident, note = await enrich(category, payload)
        if confident and result.get('image_url'):
            url = result['image_url']
            if allowed_cover_url(url):
                external = result.get('external_id', '')
                work_url = ''
                if re.fullmatch(r'tmdb:(movie|tv):[0-9]+', external):
                    _, media_kind, ident = external.split(':')
                    work_url = f'https://www.themoviedb.org/{media_kind}/{ident}'
                elif re.fullmatch(r'openlibrary:/works/OL[0-9]+W', external):
                    work_url = 'https://openlibrary.org' + external.split(':', 1)[1]
                if work_url:
                    matches.append(dict(url=url, source_url=work_url, provider=str(note)[:100]))
        elif 'недоступен' in str(note).lower():
            raise RuntimeError('Metadata provider unavailable')
    unique = {row['url']: row for row in matches}
    if len(unique) != 1:
        raise CoverUnavailable('unmatched', 'Нет единственной подтверждённой обложки; проверь название, год или автора')
    return next(iter(unique.values()))


async def download_cover(url, client=None):
    if not allowed_cover_url(url):
        raise ValueError('Источник обложки не разрешён')
    if client is None:
        async with httpx.AsyncClient(timeout=12, follow_redirects=False,
                                     headers={'User-Agent': 'AzellaStudio/1.0 (local-library)'}) as owned:
            return await download_cover(url, owned)
    async with client.stream('GET', url) as response:
        # Redirects are deliberately not followed, including redirects to private hosts.
        if response.status_code != 200:
            raise ValueError('Источник не вернул изображение')
        if not response.headers.get('content-type', '').lower().startswith('image/'):
            raise ValueError('Ответ источника не является изображением')
        if int(response.headers.get('content-length', '0')) > MAX_COVER:
            raise ValueError('Обложка превышает 2 МБ')
        data = bytearray()
        async for chunk in response.aiter_bytes(65536):
            data.extend(chunk)
            if len(data) > MAX_COVER:
                raise ValueError('Обложка превышает 2 МБ')
    return validate('cover.jpg', bytes(data))


def active_settings(db):
    if os.getenv('STUDIO_COVERS_ENABLED', 'true').lower() != 'true':
        return None
    row = db.execute('''SELECT s.*,u.role,u.enabled AS user_enabled,u.capabilities
        FROM studio_cover_settings s LEFT JOIN studio_users u ON u.id=s.user_id WHERE s.id=1''').fetchone()
    if not row or not row['rights_confirmed'] or not row['rights_basis'].strip() or not row['enabled'] or not row['user_enabled'] or row['role'] != 'admin' or not allows(row, 'library'):
        return None
    return row


def configure(repo, actor, enabled, retry=False, rights_confirmed=False, rights_basis=''):
    if type(enabled) is not bool:
        raise ValueError('Укажи включить или выключить автопоиск')
    if enabled and (rights_confirmed is not True or not isinstance(rights_basis,str) or not 1<=len(rights_basis.strip())<=500):raise ValueError('Подтверди права на использование изображений и укажи основание разрешения')
    with repo.connection() as db:
        db.execute('UPDATE studio_cover_settings SET enabled=%s,user_id=%s,rights_confirmed=%s,rights_basis=%s,updated_at=now() WHERE id=1', (enabled, actor,rights_confirmed is True,rights_basis[:500]))
        if retry:
            db.execute("UPDATE studio_cover_jobs SET status='queued',attempts=0,next_at=now(),updated_at=now() WHERE status IN ('unmatched','needs_info','needs_setup','error','stale','skipped')")
        repo.audit(db, actor, 'cover_search_configured', {'enabled': enabled, 'retry': bool(retry)})


def report(repo):
    with repo.connection() as db:
        settings = db.execute('SELECT enabled,rights_confirmed,rights_basis FROM studio_cover_settings WHERE id=1').fetchone()
        counts = db.execute('SELECT status,count(*) AS count FROM studio_cover_jobs GROUP BY status').fetchall()
        rows = db.execute('''SELECT j.*,i.title,i.kind FROM studio_cover_jobs j JOIN studio_items i ON i.id=j.item_id
            ORDER BY j.updated_at DESC LIMIT 100''').fetchall()
        return dict(enabled=bool(settings and settings['enabled']),rights_confirmed=bool(settings and settings['rights_confirmed']),rights_basis=settings['rights_basis'] if settings else '', counts=counts, rows=rows,
                    runtime_enabled=os.getenv('STUDIO_COVERS_ENABLED', 'true').lower() == 'true',
                    tmdb_configured=bool(os.getenv('TMDB_API_KEY', '').strip()))


def claim(repo):
    with repo.connection() as db:
        settings = active_settings(db)
        if not settings:
            return None
        # New cards and changed missing-cover cards are discovered after committed writes.
        db.execute('''INSERT INTO studio_cover_jobs(item_id,revision)
            SELECT i.id,i.revision FROM studio_items i WHERE NOT i.archived
            AND i.kind IN ('movie','series','anime','book') AND NOT EXISTS(
                SELECT 1 FROM studio_item_media im JOIN studio_media m ON m.id=im.media_id
                WHERE im.item_id=i.id AND m.mime IN ('image/jpeg','image/png','image/webp'))
            ON CONFLICT(item_id) DO UPDATE SET revision=excluded.revision,status='queued',
                attempts=0,next_at=now(),updated_at=now()
            WHERE studio_cover_jobs.revision!=excluded.revision AND studio_cover_jobs.status!='processing' ''')
        job = db.execute("""SELECT * FROM studio_cover_jobs WHERE
            NOT paused AND ((status='queued' AND next_at<=now()) OR (status='processing' AND updated_at<now()-interval '3 minutes'))
            ORDER BY next_at,item_id FOR UPDATE SKIP LOCKED LIMIT 1""").fetchone()
        if not job:
            return None
        item = snapshot(db, job['item_id'])
        if item['has_image'] or item['archived'] or item['revision'] != job['revision']:
            db.execute("UPDATE studio_cover_jobs SET status='skipped',note='Карточка уже с обложкой, изменена или в архиве',updated_at=now() WHERE item_id=%s", (item['id'],))
            return None
        if job['attempts'] >= 3:
            db.execute("UPDATE studio_cover_jobs SET status='error',note='Попытки исчерпаны',updated_at=now() WHERE item_id=%s", (item['id'],))
            return None
        db.execute("UPDATE studio_cover_jobs SET status='processing',attempts=attempts+1,generation=generation+1,updated_at=now() WHERE item_id=%s", (item['id'],))
        return dict(job, item=item, user_id=settings['user_id'],generation=job['generation']+1)


def finish(repo, job, cover, asset, folder):
    from azella.studio.operations import user_work_allowed
    if not user_work_allowed(repo,job['user_id'],'enrichment'):return
    name, data, mime = asset
    digest = store(folder, name, data)
    with repo.connection() as db:
        current = db.execute('SELECT * FROM studio_cover_jobs WHERE item_id=%s FOR UPDATE', (job['item_id'],)).fetchone()
        if not current or current['status']!='processing' or current['generation']!=job['generation']:return
        settings = active_settings(db)
        if not settings:
            db.execute("UPDATE studio_cover_jobs SET status='queued',updated_at=now() WHERE item_id=%s", (job['item_id'],))
            return
        item = snapshot(db, job['item_id'], lock=True)
        if current and current['paused']:
            db.execute("UPDATE studio_cover_jobs SET status='queued',updated_at=now() WHERE item_id=%s",(item['id'],));return
        if not current or current['status'] != 'processing':
            return
        if item['has_image'] or item['archived'] or item['revision'] != job['revision']:
            db.execute("UPDATE studio_cover_jobs SET status='stale',note='Карточка изменилась; обложка не заменена',updated_at=now() WHERE item_id=%s", (item['id'],))
            return
        attribution = cover['provider'] + ' · ' + cover['source_url'] + ' · права на изображение не подтверждены'
        media = db.execute('''INSERT INTO studio_media(digest,filename,mime,size,attribution,license,source_url,item_id)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(digest) DO NOTHING RETURNING id''',
            (digest, name, mime, len(data), attribution,settings['rights_basis'], cover['url'], item['id'])).fetchone()
        if not media:
            media = db.execute('SELECT id FROM studio_media WHERE digest=%s', (digest,)).fetchone()
        db.execute('INSERT INTO studio_item_media(item_id,media_id) VALUES(%s,%s) ON CONFLICT DO NOTHING', (item['id'], media['id']))
        candidate = dict(item, sources=list(item['sources']), editorial_state='needs_info')
        source = dict(url=cover['source_url'], provider=cover['provider'], attribution=attribution)
        if source not in candidate['sources']:
            candidate['sources'].append(source)
        write_snapshot(repo, db, item, candidate, settings['user_id'], exact_state=True)
        db.execute("UPDATE studio_cover_jobs SET status='added',note='Обложка найдена; источник и подтверждённое оператором основание использования сохранены',updated_at=now() WHERE item_id=%s", (item['id'],))
        repo.audit(db, settings['user_id'], 'cover_added', {'item_id': item['id'], 'media_id': media['id'], 'provider': cover['provider']})


def failed(repo, job, exc):
    with repo.connection() as db:
        if isinstance(exc, CoverUnavailable):
            db.execute("UPDATE studio_cover_jobs SET status=%s,note=%s,updated_at=now() WHERE item_id=%s AND generation=%s AND status='processing'", (exc.status, str(exc)[:500], job['item_id'],job['generation']))
        else:
            db.execute("""UPDATE studio_cover_jobs SET status=CASE WHEN attempts>=3 THEN 'error' ELSE 'queued' END,
                note='Источник недоступен или изображение не прошло проверку',next_at=now()+interval '5 minutes',
                updated_at=now() WHERE item_id=%s AND generation=%s AND status='processing'""", (job['item_id'],job['generation']))


async def process_one(repo):
    from azella.studio.operations import work_paused,user_work_allowed
    if await asyncio.to_thread(work_paused):return False
    job = await asyncio.to_thread(claim, repo)
    if not job:
        return False
    if not await asyncio.to_thread(user_work_allowed,repo,job['user_id'],'enrichment'):
        with repo.connection() as db:db.execute("UPDATE studio_cover_jobs SET status='queued',attempts=GREATEST(0,attempts-1),next_at=now()+interval '1 minute',updated_at=now() WHERE item_id=%s AND generation=%s AND status='processing'",(job['item_id'],job['generation']))
        return False
    try:
        provider='openlibrary' if job['item']['kind']=='book' else 'tmdb'
        config=await asyncio.to_thread(repo.query,'SELECT enabled,terms_acknowledged FROM studio_metadata_providers WHERE name=%s',(provider,))
        if not config or not config[0]['enabled'] or not config[0]['terms_acknowledged']:raise CoverUnavailable('needs_setup','Provider disabled')
        cover = await asyncio.wait_for(find_cover(job['item']), timeout=50)
        if not await asyncio.to_thread(user_work_allowed,repo,job['user_id'],'enrichment'):return False
        asset = await download_cover(cover['url'])
        from azella.quota_context import reserve
        from azella.modules import database
        import hashlib
        users=await asyncio.to_thread(repo.query,'SELECT telegram_id FROM studio_users WHERE id=%s',(job['user_id'],))
        reservation=await asyncio.to_thread(reserve,database(),int(users[0].get('telegram_id') or 0),'studio_add','cover:'+str(job['item_id'])+':'+str(job['revision']),media=1,storage_bytes=len(asset[1]),object_key='global:'+hashlib.sha256(asset[1]).hexdigest(),module='media')
        try:
            await asyncio.to_thread(finish,repo,job,cover,asset,os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'))
        except ValueError:
            from pathlib import Path
            if not (Path(os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'))/hashlib.sha256(asset[1]).hexdigest()).exists():await asyncio.to_thread(reservation.complete,success=False)
            raise
        else:await asyncio.to_thread(reservation.complete,success=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await asyncio.to_thread(failed, repo, job, exc)
    return True


async def worker(repo):
    while True:
        try:
            from azella.modules import enabled
            active=await asyncio.to_thread(enabled,'covers')
            processed =await process_one(repo) if active else False
            from azella.studio.operations import heartbeat
            await asyncio.to_thread(heartbeat,repo,'covers')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOG.warning('cover_worker_failed %s', type(exc).__name__)
            processed = False
        await asyncio.sleep(5 if processed else 15)
