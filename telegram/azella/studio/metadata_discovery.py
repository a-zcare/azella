"""Provider registry, conservative matching and public-response caching.

Existing TMDB/Open Library and source parsers stay authoritative. New adapters
use fixed endpoints and explicit consent/configuration; provider content is data.
"""
import asyncio
from datetime import datetime,timezone
import hashlib
import json
import os
import re
from difflib import SequenceMatcher
from urllib.parse import urlsplit
import httpx
from azella_core.providers import exact_name
from azella.studio.domain import validate_item

PROVIDERS={
 'tmdb':dict(kinds=['movie','series','anime'],seconds=1,key='TMDB_API_KEY',automatic=True),
 'openlibrary':dict(kinds=['book'],seconds=1,key=None,automatic=True),
 'anilist':dict(kinds=['anime'],seconds=3,key=None,automatic=True),
 'googlebooks':dict(kinds=['book'],seconds=2,key='GOOGLE_BOOKS_API_KEY',automatic=True),
 'nominatim':dict(kinds=['place'],seconds=1.1,key='AZELLA_GEODATA_USER_AGENT',automatic=False),
 'source':dict(kinds=['recipe','article','place'],seconds=2,key=None,automatic=False),
}


ADAPTERS={}
HOSTS={'tmdb':{'api.themoviedb.org'},'openlibrary':{'openlibrary.org'},'anilist':{'graphql.anilist.co'},'googlebooks':{'www.googleapis.com'},'nominatim':{'nominatim.openstreetmap.org'},'source':set()}


def register_provider(name,kinds,handler,*,hosts,automatic=False,seconds=3,credential=None):
    """Trusted server code extension only; HTTP clients cannot register code/URLs."""
    if not re.fullmatch(r'[a-z][a-z0-9_]{0,40}',name) or name in PROVIDERS or not callable(handler):raise ValueError('Invalid provider registration')
    if not isinstance(kinds,list) or not kinds or any(not re.fullmatch(r'[a-z][a-z0-9_-]{0,63}',k) for k in kinds):raise ValueError('Invalid category registration')
    if not isinstance(hosts,(list,set,tuple)) or not hosts or any(not re.fullmatch(r'[a-z0-9.-]+',h) for h in hosts):raise ValueError('Fixed provider hosts required')
    if type(seconds) not in (int,float) or not 1<=seconds<=3600:raise ValueError('Provider rate interval required')
    PROVIDERS[name]=dict(kinds=kinds,seconds=seconds,key=credential,automatic=automatic)
    ADAPTERS[name]=handler;HOSTS[name]=set(hosts)


def confidence(item,row):
    attrs=item.get('attributes',{})
    if attrs.get('external_id') and attrs['external_id']==row.get('external_id'):return 1.0
    def titles_of(title,values):
        aliases=values.get('alternative_titles',[])
        if not isinstance(aliases,list):aliases=[]
        return [v[:300] for v in [title,values.get('original_title',''),*aliases[:8]] if isinstance(v,str) and v]
    titles=titles_of(item['title'],attrs)
    theirs=titles_of(row.get('title',''),row)
    exact=bool({exact_name(v) for v in titles if v}&{exact_name(v) for v in theirs if v})
    similarity=max((SequenceMatcher(None,exact_name(a),exact_name(b)).ratio() for a in titles if a for b in theirs if b),default=0)
    if item['kind']=='book':
        author=exact_name(attrs.get('author',''));authors=row.get('authors') or [row.get('author','')]
        if not isinstance(authors,list):authors=[]
        authors=[v[:300] for v in authors[:20] if isinstance(v,str)]
        def isbn(value):
            value=re.sub(r'[-\s]','',str(value)).upper()
            if len(value)==13 and value.startswith(('978','979')) and value.isascii() and value.isdecimal() and sum(int(c)*(1 if i%2==0 else 3) for i,c in enumerate(value))%10==0:return value
            if len(value)==10 and value[:9].isascii() and value[:9].isdecimal() and value[-1] in '0123456789X' and sum((10-i)*(10 if c=='X' else int(c)) for i,c in enumerate(value))%11==0:return value
            return None
        wanted=isbn(attrs.get('isbn',''));offered=isbn(row.get('isbn',''))
        if wanted and wanted==offered and (not author or not authors or author in {exact_name(a) for a in authors}):return 1.0
        return round((.65 if exact else .5*similarity)+(.35 if author and author in {exact_name(a) for a in authors} else 0),3)
    if item['kind'] in ('movie','series','anime'):
        year=attrs.get('year');same=year is not None and str(year)==str(row.get('year'))
        if year and row.get('year') and not same:return round(.4*similarity,3)
        return round((.7 if exact else .5*similarity)+(.3 if same else 0),3)
    return .75 if exact else round(.5*similarity,3)


def choices(item,rows):
    result=[]
    for row in rows[:20]:
        row=dict(row);row['confidence']=confidence(item,row);row['requires_confirmation']=True;result.append(row)
    result.sort(key=lambda r:r['confidence'],reverse=True)
    if result and result[0]['confidence']>=.95 and (len(result)==1 or result[1]['confidence']<.95):result[0]['requires_confirmation']=False
    return result


class ProviderClient:
    def __init__(self,repo,provider,client):self.repo=repo;self.provider=provider;self.client=client
    async def request(self,method,url,**kwargs):
        parts=urlsplit(url)
        if parts.scheme!='https' or parts.hostname not in HOSTS[self.provider] or parts.username or parts.password or parts.port not in (None,443) or parts.fragment:raise ValueError('Fixed HTTPS provider endpoint required')
        key=hashlib.sha256(json.dumps([self.provider,method,url,kwargs],sort_keys=True).encode()).hexdigest()
        def reserve():
            with self.repo.connection() as db:
                cfg=db.execute('SELECT * FROM studio_metadata_providers WHERE name=%s FOR UPDATE',(self.provider,)).fetchone()
                if not cfg or not cfg['enabled'] or not cfg['terms_acknowledged']:raise ValueError('Provider disabled or terms not acknowledged')
                cached=db.execute('SELECT document FROM studio_metadata_cache WHERE key=%s AND expires_at>now()',(key,)).fetchone()
                if cached:return cached['document'],0
                wait=max(0,(cfg['next_request_at']-datetime.now(timezone.utc)).total_seconds())
                if wait>5:raise ValueError('Provider rate limit; retry later')
                db.execute("UPDATE studio_metadata_providers SET next_request_at=greatest(next_request_at,now())+(%s * interval '1 second') WHERE name=%s",(PROVIDERS[self.provider]['seconds'],self.provider))
                return None,wait
        cached,wait=await asyncio.to_thread(reserve)
        if cached is not None:return httpx.Response(200,json=cached,request=httpx.Request(method,url))
        if wait:await asyncio.sleep(wait)
        headers={'Accept':'application/json','User-Agent':os.getenv('AZELLA_GEODATA_USER_AGENT','AzellaStudio/1.0 (metadata)')}
        if self.provider=='nominatim' and not os.getenv('AZELLA_GEODATA_USER_AGENT'):raise ValueError('Configure identifying AZELLA_GEODATA_USER_AGENT')
        async with self.client.stream(method,url,headers=headers,**kwargs) as response:
            if response.status_code==429:
                try:seconds=max(60,min(86400,int(response.headers.get('Retry-After','60'))))
                except ValueError:seconds=60
                def cooldown():
                    with self.repo.connection() as db:db.execute("UPDATE studio_metadata_providers SET next_request_at=greatest(next_request_at,now()+(%s*interval '1 second')) WHERE name=%s",(seconds,self.provider))
                await asyncio.to_thread(cooldown);raise ValueError('Provider rate limit; retry later')
            response.raise_for_status();data=bytearray()
            async for chunk in response.aiter_bytes(65536):
                data.extend(chunk)
                if len(data)>1024**2:raise ValueError('Provider response too large')
        document=json.loads(data)
        if not isinstance(document,(dict,list)):raise ValueError('Invalid provider document')
        def save():
            with self.repo.connection() as db:
                db.execute('DELETE FROM studio_metadata_cache WHERE key IN(SELECT key FROM studio_metadata_cache WHERE expires_at<now() LIMIT 100)')
                if db.execute('SELECT count(*) AS n,coalesce(sum(pg_column_size(document)),0) AS bytes FROM studio_metadata_cache').fetchone()['bytes']+len(data)>32*1024**2:return
                db.execute("INSERT INTO studio_metadata_cache(key,provider,document,expires_at) VALUES(%s,%s,%s::jsonb,now()+interval '24 hours') ON CONFLICT(key) DO UPDATE SET document=excluded.document,expires_at=excluded.expires_at",(key,self.provider,json.dumps(document)))
        await asyncio.to_thread(save)
        return httpx.Response(200,json=document,request=httpx.Request(method,url))
    async def get(self,url,params=None):return await self.request('GET',url,params=params)
    async def post(self,url,json=None):return await self.request('POST',url,json=json)


def image(url,source,provider):
    provider={'TMDB':'tmdb','Open Library':'openlibrary','Google Books':'googlebooks','AniList':'anilist'}.get(provider,provider)
    from azella.studio.covers import allowed_cover_url
    if not isinstance(url,str) or not isinstance(source,str):return None
    try:
        p=urlsplit(url);origin=urlsplit(source)
        if p.port not in (None,443) or origin.scheme!='https' or not origin.hostname or origin.username or origin.password:return None
    except (ValueError,TypeError):return None
    extra=(p.hostname=='s4.anilist.co' and p.path.startswith('/file/anilistcdn/media/anime/cover/')) or (p.hostname in ('books.google.com','books.googleusercontent.com') and p.path.startswith('/books/'))
    if p.scheme!='https' or p.username or p.password or p.port not in (None,443) or p.fragment or not (allowed_cover_url(url) or extra):return None
    return dict(url=url,source_url=source,provider=provider,license='',attribution=provider+' · '+source,rights_confirmed=False)


async def lookup(item,selection=None,*,provider=None,client=None,repo=None):
    item=validate_item(item)
    provider=provider or (selection or {}).get('provider') or {'movie':'tmdb','series':'tmdb','anime':'tmdb','book':'openlibrary'}.get(item['kind'],'source')
    if provider not in PROVIDERS or item['kind'] not in PROVIDERS[provider]['kinds']:raise ValueError('Provider unsupported for this category')
    if client is None:
        async with httpx.AsyncClient(timeout=15,follow_redirects=False,trust_env=False) as owned:return await lookup(item,selection,provider=provider,client=owned,repo=repo)
    if repo:
        cfg=await asyncio.to_thread(repo.query,'SELECT enabled,terms_acknowledged FROM studio_metadata_providers WHERE name=%s',(provider,))
        if not cfg or not cfg[0]['enabled'] or not cfg[0]['terms_acknowledged']:raise ValueError('Provider disabled or terms not acknowledged')
        client=ProviderClient(repo,provider,client)
        if provider=='source':
            def reserve_source():
                with repo.connection() as db:
                    row=db.execute("SELECT next_request_at FROM studio_metadata_providers WHERE name='source' FOR UPDATE").fetchone()
                    wait=max(0,(row['next_request_at']-datetime.now(timezone.utc)).total_seconds())
                    if wait>5:raise ValueError('Source lookup rate limited')
                    db.execute("UPDATE studio_metadata_providers SET next_request_at=greatest(next_request_at,now())+interval '2 seconds' WHERE name='source'")
                    return wait
            wait=await asyncio.to_thread(reserve_source)
            if wait:await asyncio.sleep(wait)
    actual=None
    async def fetch(selected):
        if provider in ('tmdb','openlibrary','source'):
            from azella.studio.metadata import lookup as legacy
            return await legacy(item,selected,client) if provider!='source' else await legacy(item,selected)
        if provider in ADAPTERS:return await ADAPTERS[provider](item,selected,client)
        return await extra(item,selected,provider,client)
    if selection is not None and provider!='source':
        search=await fetch(None)
        ranked=choices(item,search.get('candidates',[]))
        if search.get('truncated'):
            for row in ranked:row['requires_confirmation']=True
        actual=next((r for r in ranked if str(r.get('id'))==str(selection.get('id')) and r.get('media_kind')==selection.get('media_kind')),None)
        if actual is None:raise ValueError('Selection was not returned for this record; search again')
        selection=actual
    if provider in ('tmdb','openlibrary','source'):
        from azella.studio.metadata import lookup as legacy
        result=await legacy(item,selection,client) if provider!='source' else await legacy(item,selection)
    elif provider=='nominatim' and actual:
        candidate=dict(item,attributes=dict(item['attributes']),sources=list(item['sources']))
        if candidate['attributes'].get('coordinates') in (None,'',{},[]):candidate['attributes']['coordinates']=actual['coordinates']
        if not candidate['description']:candidate['description']=actual['description']
        provenance=dict(url=actual['source_url'],provider='OpenStreetMap',license='ODbL',attribution=actual['attribution'])
        if provenance not in candidate['sources']:candidate['sources'].append(provenance)
        result=dict(candidate=validate_item(candidate),note='OpenStreetMap: manual selection; verify address')
    elif provider in ADAPTERS:result=await ADAPTERS[provider](item,selection,client)
    else:result=await extra(item,selection,provider,client)
    result['provider_id']=provider
    if 'candidates' in result:
        result['candidates']=choices(item,result['candidates'])
        if result.get('truncated'):
            for row in result['candidates']:row['requires_confirmation']=True
    if 'candidate' in result:
        result['candidate']['title']=item['title']
        result['confidence']=actual['confidence'] if actual else 0
        result['confident']=bool(actual and not actual['requires_confirmation'])
        images=[value for v in result.get('images',[]) if isinstance(v,dict) and (value:=image(v.get('url'),v.get('source_url',''),v.get('provider',provider)))]
        source=next((s.get('url') for s in reversed(result['candidate']['sources']) if s.get('provider','').lower().replace(' ','')==provider),'')
        for url in result.pop('image_urls',[]):
            value=image(url,source,provider)
            if value and value not in images:images.append(value)
        if actual and actual.get('image_url'):
            value=image(actual['image_url'],source,provider)
            if value and value not in images:images.append(value)
        result['images']=images[:5]
    return result


async def extra(item,selection,provider,client):
    attrs=item['attributes'];facts={};images=[];description='';source=''
    if provider=='googlebooks':
        params={'q':'intitle:'+item['title']+(' inauthor:'+str(attrs['author']) if attrs.get('author') else ''),'maxResults':20,'printType':'books'}
        if os.getenv('GOOGLE_BOOKS_API_KEY'):params['key']=os.environ['GOOGLE_BOOKS_API_KEY']
        ident=(selection or {}).get('id')
        if ident and not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',str(ident)):raise ValueError('Invalid volume ID')
        response=await client.get('https://www.googleapis.com/books/v1/volumes'+('/'+ident if ident else ''),params=params if not ident else ({'key':params['key']} if 'key' in params else None));response.raise_for_status();data=response.json()
        def row(v):
            a=v.get('volumeInfo',{});date=str(a.get('publishedDate',''))
            return dict(id=v.get('id'),provider=provider,title=str(a.get('title',''))[:300],authors=a.get('authors',[])[:5],author=', '.join(a.get('authors',[])[:5]),year=int(date[:4]) if date[:4].isdigit() else None,description=str(a.get('description',''))[:1000])
        if not ident:return dict(candidates=[row(v) for v in data.get('items',[])[:20] if isinstance(v.get('id'),str)],truncated=data.get('totalItems',0)>20)
        info=data.get('volumeInfo',{});r=row(data);source='https://books.google.com/books?id='+ident;description=str(info.get('description',''))
        facts=dict(external_id='googlebooks:'+ident,year=r['year'],genres=info.get('categories',[])[:10])
        for v in info.get('industryIdentifiers',[]):
            if v.get('type')=='ISBN_13' and re.fullmatch(r'[0-9]{13}',str(v.get('identifier',''))):facts['isbn']=v['identifier']
        for url in list(info.get('imageLinks',{}).values())[:5]:
            if isinstance(url,str):
                candidate=image(url.replace('http://','https://',1),source,'Google Books')
                if candidate and candidate not in images:images.append(candidate)
    elif provider=='anilist':
        ident=(selection or {}).get('id')
        if ident and not re.fullmatch(r'[1-9][0-9]{0,9}',str(ident)):raise ValueError('Invalid anime ID')
        fields='id title { romaji english native } startDate { year } description(asHtml:false) genres episodes coverImage { large extraLarge } siteUrl isAdult'
        query=('query($id:Int){Media(id:$id,type:ANIME){'+fields+'}}') if ident else ('query($search:String){Page(perPage:20){pageInfo { hasNextPage } media(search:$search,type:ANIME,isAdult:false){'+fields+'}}}')
        response=await client.post('https://graphql.anilist.co',json={'query':query,'variables':{'id':int(ident)} if ident else {'search':item['title']}});response.raise_for_status();data=response.json()
        if data.get('errors'):raise ValueError('Anime provider unavailable')
        def row(v):
            titles=v.get('title') or {};names=[x for x in titles.values() if isinstance(x,str)]
            return dict(id=str(v['id']),provider=provider,title=titles.get('english') or titles.get('romaji') or titles.get('native') or '',alternative_titles=names,original_title=titles.get('native') or '',year=(v.get('startDate') or {}).get('year'))
        if not ident:return dict(candidates=[row(v) for v in data.get('data',{}).get('Page',{}).get('media',[])[:20] if type(v.get('id')) is int and not v.get('isAdult')],truncated=bool(data.get('data',{}).get('Page',{}).get('pageInfo',{}).get('hasNextPage')))
        info=data.get('data',{}).get('Media') or {}
        if not info or info.get('isAdult'):raise ValueError('Anime not available')
        r=row(info);source='https://anilist.co/anime/'+str(info['id']);description=info.get('description') or ''
        facts=dict(external_id='anilist:'+str(info['id']),original_title=r['original_title'],alternative_titles=r['alternative_titles'],year=r['year'],genres=info.get('genres',[])[:15])
        if type(info.get('episodes')) is int and info['episodes']>0:facts['episodes']=info['episodes']
        for url in (info.get('coverImage') or {}).values():
            candidate=image(url,source,'AniList')
            if candidate and candidate not in images:images.append(candidate)
    elif provider=='nominatim':
        if selection is not None:raise ValueError('Choose a returned geographic candidate explicitly in the editor')
        if not os.getenv('AZELLA_GEODATA_USER_AGENT'):raise ValueError('Configure identifying AZELLA_GEODATA_USER_AGENT')
        query=' '.join(str(x) for x in [item['title'],attrs.get('city'),attrs.get('country')] if x)
        response=await client.get('https://nominatim.openstreetmap.org/search',params={'q':query,'format':'jsonv2','addressdetails':1,'limit':5});response.raise_for_status();data=response.json();rows=[]
        for v in data[:5]:
            try:lat,lon=float(v['lat']),float(v['lon'])
            except (KeyError,ValueError,TypeError):continue
            if not -90<=lat<=90 or not -180<=lon<=180:continue
            rows.append(dict(id=str(v.get('place_id')),provider=provider,title=str(v.get('name') or v.get('display_name',''))[:300],description=str(v.get('display_name',''))[:1000],coordinates={'lat':lat,'lon':lon},source_url='https://www.openstreetmap.org/?mlat='+str(lat)+'&mlon='+str(lon),attribution='© OpenStreetMap contributors; ODbL',requires_confirmation=True))
        return dict(candidates=rows,notice='Manual geocoding only; no public-service bulk polling. No image rights are inferred.')
    else:raise ValueError('Unsupported provider')
    from azella.studio.source_import import plain
    candidate=dict(item,attributes=dict(attrs),sources=list(item['sources']))
    if not candidate['description']:candidate['description']=plain(str(description))[:10000]
    for key,value in facts.items():
        if candidate['attributes'].get(key) in (None,'',[],{}) and value not in (None,'',[],{}):candidate['attributes'][key]=value
    source_row=dict(url=source,provider=provider,attribution='Metadata: '+provider)
    if source_row not in candidate['sources']:candidate['sources'].append(source_row)
    return dict(candidate=validate_item(candidate),images=images,note=provider+': verify the selected work and image rights')
