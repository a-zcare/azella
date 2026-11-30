"""Optional metadata providers. No scraping or user-provided arbitrary HTTP fetches."""
import os
import re
import unicodedata
import httpx
from urllib.parse import urlparse, unquote, parse_qs

TMDB_API = 'https://api.themoviedb.org/3'
OPEN_LIBRARY = 'https://openlibrary.org'
GOOGLE_SHORT = {'maps.app.goo.gl', 'goo.gl'}
GOOGLE_MAPS = {'maps.google.com', 'www.google.com', 'google.com'}


def exact_name(value):
    return ' '.join(''.join(ch for ch in unicodedata.normalize('NFKC', str(value).casefold().replace('ё', 'е'))
                            if ch.isalnum() or ch.isspace()).split())


def map_identity(url):
    """Stable identity when a Google place ID exists, otherwise normalized URL."""
    p = urlparse(url)
    if p.scheme != 'https' or (p.hostname or '').lower() not in GOOGLE_SHORT | GOOGLE_MAPS:
        raise ValueError('Not a Google Maps URL')
    qs = parse_qs(p.query)
    place = qs.get('query_place_id', qs.get('place_id', []))
    if place: return 'google:' + place[0]
    return 'maps:' + p.netloc.lower() + p.path.rstrip('/') + ('?' + p.query if p.query else '')


def map_name(url):
    p = urlparse(url)
    m = re.search(r'/place/([^/]+)', p.path)
    if m: return unquote(m.group(1)).replace('+', ' ')
    qs = parse_qs(p.query)
    return qs.get('query', qs.get('q', ['']))[0]


async def expand_google_short(url):
    """Follow only HTTPS redirects to known Google Maps hosts; no arbitrary-site fetching."""
    parsed = urlparse(url)
    if parsed.hostname not in GOOGLE_SHORT: return url
    async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
        current = url
        for _ in range(5):
            parsed = urlparse(current)
            if parsed.scheme != 'https' or parsed.hostname not in GOOGLE_SHORT | GOOGLE_MAPS:
                raise ValueError('Unexpected map redirect destination')
            response = await client.get(current)
            if response.status_code not in (301, 302, 303, 307, 308): return current
            nxt = response.headers.get('location', '')
            nxt = str(httpx.URL(current).join(nxt))
            current = nxt
        return current


async def enrich(category, payload):
    """Return (enriched_payload, confidence, note); low confidence requires manual review."""
    result = dict(payload)
    if category in ('movie', 'series'):
        token = os.getenv('TMDB_API_KEY', '').strip()
        if not token: return result, False, 'TMDB_API_KEY не задан'
        kind = 'movie' if category == 'movie' else 'tv'
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(f'{TMDB_API}/search/{kind}', params={'api_key':token,'query':payload['title'],'language':'ru-RU'})
                response.raise_for_status()
                matches = response.json().get('results', [])
                year = str(payload.get('year', ''))
                if not re.fullmatch(r'(18|19|20|21)\d{2}', year):
                    return result, False, 'Нужен точный год для подтверждения совпадения'
                requested = exact_name(payload['title'])
                matches = [x for x in matches
                           if str(x.get('release_date' if kind=='movie' else 'first_air_date',''))[:4] == year
                           and requested in {exact_name(x.get('title' if kind=='movie' else 'name', '')),
                                             exact_name(x.get('original_title' if kind=='movie' else 'original_name', ''))}]
                if len(matches) != 1: return result, False, f'Найдено совпадений по названию и году: {len(matches)}'
                found = matches[0]
                result['external_id'] = f'tmdb:{kind}:{found["id"]}'
                result['title'] = found.get('title' if kind=='movie' else 'name') or result['title']
                result['original_title'] = found.get('original_title' if kind=='movie' else 'original_name','')
                result['description'] = found.get('overview','')
                result['rating'] = f"TMDB {found['vote_average']:.1f}/10" if found.get('vote_count',0) >= 10 else ''
                if found.get('poster_path'): result['image_url'] = 'https://image.tmdb.org/t/p/w500'+found['poster_path']
                detail = await client.get(f'{TMDB_API}/{kind}/{found["id"]}', params={'api_key':token,'language':'ru-RU'})
                detail.raise_for_status()
                info = detail.json()
                result['genres'] = ', '.join(x['name'] for x in info.get('genres', []))
                if kind == 'movie': result['runtime'] = str(info.get('runtime') or '') + ' мин' if info.get('runtime') else ''
                else:
                    result['seasons'] = info.get('number_of_seasons')
                    result['status'] = info.get('status','')
                result['tags'] = [x['name'] for x in info.get('genres', [])]
                return result, True, 'TMDB'
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            return result, False, f'TMDB недоступен: {type(exc).__name__}'
    if category == 'book':
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(f'{OPEN_LIBRARY}/search.json',params={'title':payload['title'],'author':payload['author'],'limit':5})
                response.raise_for_status()
                docs = response.json().get('docs',[])
                norm = lambda s: ' '.join(''.join(ch for ch in unicodedata.normalize('NFKC', str(s).casefold().replace('ё','е')) if ch.isalnum() or ch.isspace()).split())
                docs = [d for d in docs if norm(d.get('title',''))==norm(payload['title']) and any(norm(a)==norm(payload['author']) for a in d.get('author_name',[]))]
                if not docs: return result,False,'Книга с точным названием и автором не найдена'
                if len({d.get('key') for d in docs}) != 1:
                    return result, False, 'Несколько разных произведений: требуется проверка'
                # Prefer a cover only among editions of the same verified work.
                docs.sort(key=lambda d: (bool(d.get('cover_i')), bool(d.get('first_publish_year'))), reverse=True)
                d=docs[0]
                result['external_id'] = 'openlibrary:'+d['key']
                result['year'] = d.get('first_publish_year')
                if d.get('cover_i'): result['image_url'] = f'https://covers.openlibrary.org/b/id/{d["cover_i"]}-L.jpg'
                result['genres'] = ', '.join(d.get('subject',[])[:3])
                result['tags'] = d.get('subject',[])[:3]
                return result,True,'Open Library'
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            return result,False,f'Open Library недоступен: {type(exc).__name__}'
    if category == 'place':
        try:
            if not payload.get('map_url'):
                return result, False, 'Нет проверенной ссылки на карту'
            result['map_url'] = await expand_google_short(payload['map_url'])
            result['external_id'] = map_identity(result['map_url'])
            name = map_name(result['map_url'])
            if name: result['title'] = name
            return result,False,('Название извлечено из ссылки; адрес, описание и фото проверь вручную' if name else 'Короткая ссылка раскрыта, но название не найдено: добавь название вручную')
        except (httpx.HTTPError, ValueError) as exc:
            return result,False,f'Не удалось проверить ссылку: {type(exc).__name__}'
    return result,False,'Неизвестная категория'
