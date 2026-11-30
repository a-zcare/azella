"""Explicit metadata search and selection against fixed official provider endpoints."""
import os
import re
import httpx
from azella.studio.domain import normalize_attributes, text, validate_item


async def lookup(item, selection=None, client=None):
    item = validate_item(item)
    kind, attrs = item['kind'], item['attributes']
    if kind in ('article','place','recipe'):
        return await source_lookup(item,selection)
    if kind not in ('movie', 'series', 'anime', 'book'):
        raise ValueError('Поиск поддерживает фильмы, сериалы, аниме и книги')
    if client is None:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as owned:
            return await lookup(item, selection, owned)
    async def get(url, params=None):
        try:
            response = await client.get(url, params=params)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError):
            raise ValueError('Источник метаданных временно недоступен. Попробуй позже.') from None
    if kind == 'book':
        author = text(attrs.get('author'), 300)
        if selection is None:
            data = await get('https://openlibrary.org/search.json', {'title': item['title'], 'author': author, 'limit': 20})
            choices = []
            for row in data.get('docs', [])[:20]:
                key = row.get('key', '')
                if re.fullmatch(r'/works/OL[0-9]+W', key):
                    choices.append(dict(id=key, provider='openlibrary', title=row.get('title', ''),
                                        image_url=('https://covers.openlibrary.org/b/id/'+str(row['cover_i'])+'-L.jpg') if type(row.get('cover_i')) is int and row['cover_i']>0 else '',
                                        year=row.get('first_publish_year'), author=', '.join(row.get('author_name', [])[:5]), kind='book'))
            return {'candidates': choices, 'provider': 'Open Library','truncated':data.get('numFound',0)>20}
        key = selection.get('id', '')
        if selection.get('provider') != 'openlibrary' or not isinstance(key, str) or not re.fullmatch(r'/works/OL[0-9]+W', key):
            raise ValueError('Некорректный идентификатор книги')
        data = await get('https://openlibrary.org' + key + '.json')
        description = data.get('description', '')
        if isinstance(description, dict): description = description.get('value', '')
        facts = {'external_id': 'openlibrary:' + key}
        title = data.get('title') or item['title']
        url, provider = 'https://openlibrary.org' + key, 'Open Library'
    else:
        token = os.getenv('TMDB_API_KEY', '').strip()
        if not token: raise ValueError('Настрой TMDB_API_KEY на сервере')
        categories = ['movie', 'tv'] if kind == 'anime' else ['movie' if kind == 'movie' else 'tv']
        if selection is None:
            choices = [];truncated=False
            for category in categories:
                params = {'api_key': token, 'query': item['title'], 'language': 'ru-RU', 'include_adult': 'false'}
                if attrs.get('year'): params['year' if category == 'movie' else 'first_air_date_year'] = str(attrs['year'])
                data = await get('https://api.themoviedb.org/3/search/' + category, params)
                truncated=truncated or data.get('total_pages',1)>1 or len(data.get('results',[]))>10
                for row in data.get('results', [])[:10]:
                    if type(row.get('id')) is not int or row['id'] <= 0: continue
                    date = str(row.get('release_date' if category == 'movie' else 'first_air_date', ''))
                    choices.append(dict(id=str(row['id']), provider='tmdb', media_kind=category, kind=kind,
                                        title=str(row.get('title' if category == 'movie' else 'name', ''))[:300],
                                        original_title=str(row.get('original_title' if category == 'movie' else 'original_name', ''))[:300],
                                        year=int(date[:4]) if re.fullmatch(r'[0-9]{4}', date[:4]) else None,
                                        image_url=('https://image.tmdb.org/t/p/w500'+row['poster_path']) if isinstance(row.get('poster_path'),str) and re.fullmatch(r'/[A-Za-z0-9_-]+\.(jpg|png)',row['poster_path']) else '',
                                        description=str(row.get('overview', ''))[:700]))
            return {'candidates': choices, 'provider': 'TMDB','truncated':truncated}
        ident, category = str(selection.get('id', '')), selection.get('media_kind')
        if selection.get('provider') != 'tmdb' or not re.fullmatch(r'[1-9][0-9]{0,11}', ident) or category not in categories:
            raise ValueError('Некорректный идентификатор фильма или сериала')
        data = await get('https://api.themoviedb.org/3/' + category + '/' + ident, {'api_key': token, 'language': 'ru-RU'})
        date = str(data.get('release_date' if category == 'movie' else 'first_air_date', ''))
        facts = dict(external_id=f'tmdb:{category}:{ident}', genres=[x['name'] for x in data.get('genres', []) if isinstance(x.get('name'), str)])
        if re.fullmatch(r'[0-9]{4}', date[:4]): facts['year'] = int(date[:4])
        if category == 'movie' and type(data.get('runtime')) is int and data['runtime'] > 0: facts['runtime_minutes'] = data['runtime']
        if category == 'tv' and type(data.get('number_of_seasons')) is int: facts['seasons'] = data['number_of_seasons']
        title = data.get('title' if category == 'movie' else 'name') or item['title']
        description = data.get('overview', '')
        url, provider = f'https://www.themoviedb.org/{category}/{ident}', 'TMDB'
    candidate = dict(item)
    candidate['title'] = item['title']
    candidate['description'] = item['description'] or str(description)[:10000]
    candidate['attributes'] = normalize_attributes(dict(attrs))
    for key, value in facts.items():
        if candidate['attributes'].get(key) in (None, '', [], {}):
            candidate['attributes'][key] = value
    source = {'url': url, 'provider': provider, 'attribution': 'Источник метаданных: ' + provider}
    candidate['sources'] = list(item['sources'])
    if not any(x.get('url') == url for x in candidate['sources']): candidate['sources'].append(source)
    image_urls=[]
    if kind=='book':
        image_urls=['https://covers.openlibrary.org/b/id/'+str(v)+'-L.jpg' for v in data.get('covers',[])[:5] if type(v) is int and v>0]
    elif isinstance(data.get('poster_path'),str) and re.fullmatch(r'/[A-Za-z0-9_-]+\.(jpg|png)',data['poster_path']):image_urls=['https://image.tmdb.org/t/p/w500'+data['poster_path']]
    return {'image_urls':image_urls,'candidate': validate_item(candidate), 'note': provider + ': выбранное произведение. Проверь форму перед сохранением.'}

def structured_document(body, url, kind):
    """Read declared JSON-LD/OpenGraph facts; never fabricate title-based matches."""
    import json
    from html.parser import HTMLParser
    from azella.studio.source_import import plain
    class Document(HTMLParser):
        def __init__(self):super().__init__(convert_charrefs=True);self.meta={};self.jsons=[];self.buffer=None
        def handle_starttag(self,tag,attrs):
            attrs=dict(attrs)
            if tag=='meta':self.meta[attrs.get('property',attrs.get('name','')).lower()]=attrs.get('content','')[:10000]
            if tag=='script' and attrs.get('type','').lower()=='application/ld+json':self.buffer=''
        def handle_data(self,data):
            if self.buffer is not None and len(self.buffer)<200000:self.buffer+=data
        def handle_endtag(self,tag):
            if tag=='script' and self.buffer is not None:
                try:self.jsons.append(json.loads(self.buffer))
                except (ValueError,RecursionError):pass
                self.buffer=None
    document=Document();document.feed(body.decode('utf-8',errors='replace'))
    desired={'article':{'Article','NewsArticle','BlogPosting'},'recipe':{'Recipe'},'place':{'Place','TouristAttraction','LocalBusiness','Restaurant','Park','Museum'}}[kind]
    pending=list(document.jsons);found=None;count=0
    while pending and count<500:
        value=pending.pop();count+=1
        if isinstance(value,list):pending.extend(value[:100]);continue
        if not isinstance(value,dict):continue
        types=value.get('@type',[]);types=[types] if isinstance(types,str) else types
        if isinstance(types,list) and desired.intersection(types):found=value;break
        graph=value.get('@graph')
        if isinstance(graph,list):pending.extend(graph[:100])
    value=found or {};facts={'url':url}
    def label(v):
        if isinstance(v,dict):v=v.get('name','')
        if isinstance(v,list):return ', '.join(filter(None,[label(x) for x in v[:10]]))
        return plain(v)[:300] if isinstance(v,str) else ''
    if kind=='article':
        if label(value.get('author')):facts['author']=label(value['author'])
        if isinstance(value.get('datePublished'),str):facts['published_at']=value['datePublished'][:100]
    elif kind=='recipe':
        ingredients=value.get('recipeIngredient')
        if isinstance(ingredients,list):facts['ingredients']=[plain(v)[:1000] for v in ingredients[:100] if isinstance(v,str)]
        def steps_of(node,depth=0):
            if depth>8:return []
            if isinstance(node,str):return [plain(node)[:10000]]
            if isinstance(node,list):return [text for child in node[:100] for text in steps_of(child,depth+1)][:100]
            if isinstance(node,dict):return steps_of(node.get('itemListElement',node.get('text','')),depth+1)
            return []
        steps=steps_of(value.get('recipeInstructions'))
        if steps:facts['steps']=steps
        duration=value.get('totalTime') or value.get('cookTime')
        if isinstance(duration,str):
            match=re.fullmatch(r'PT(?:(\d+)H)?(?:(\d+)M)?',duration)
            if match and any(match.groups()):
                minutes=int(match[1] or 0)*60+int(match[2] or 0)
                if 0<minutes<=10080:facts['preparation_minutes']=minutes
        servings=value.get('recipeYield')
        if isinstance(servings,(str,int)) and re.fullmatch(r'[1-9]\d{0,2}',str(servings).strip()):facts['servings']=int(servings)
    else:
        geo=value.get('geo',{})
        if isinstance(geo,dict):
            try:
                lat,lon=float(geo['latitude']),float(geo['longitude'])
                if -90<=lat<=90 and -180<=lon<=180:facts['coordinates']={'lat':lat,'lon':lon}
            except (KeyError,ValueError,TypeError,OverflowError):pass
        address=value.get('address',{})
        if isinstance(address,dict):
            if label(address.get('addressCountry')):facts['country']=label(address['addressCountry'])
            if label(address.get('addressRegion')):facts['region']=label(address['addressRegion'])
    return dict(title=label(value.get('headline',value.get('name'))) or document.meta.get('og:title','')[:300],description=plain(value.get('description') or document.meta.get('og:description') or document.meta.get('description','')),
        attributes=facts,confidence='source_declared' if found else 'page_metadata',attribution='Метаданные указанной страницы; проверь перед сохранением')


async def source_lookup(item,selection=None):
    import asyncio
    from azella.studio.source_import import fetch
    url=item['attributes'].get('url') or next((s.get('url') for s in item['sources'] if s.get('url')),None)
    if not url:raise ValueError('Для этого типа нужна ссылка на разрешённый источник; поиск по названию не используется')
    body,mime=await asyncio.to_thread(fetch,url)
    if mime!='text/html':raise ValueError('Для метаданных нужна HTML-страница источника')
    facts=structured_document(body,url,item['kind'])
    candidate=dict(item,attributes=dict(item['attributes']),sources=list(item['sources']))
    if not candidate['description']:candidate['description']=facts['description']
    for key,value in facts['attributes'].items():
        if candidate['attributes'].get(key) in (None,'',[],{}):candidate['attributes'][key]=value
    source={'url':url,'provider':'source_metadata','attribution':facts['attribution']}
    if not any(s.get('url')==url for s in candidate['sources']):candidate['sources'].append(source)
    return dict(candidate=validate_item(candidate),confidence=facts['confidence'],note=facts['attribution'])
