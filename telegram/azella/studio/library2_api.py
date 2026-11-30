"""Authenticated library workspace routes with current underlying-library checks."""
import asyncio
import json
from aiohttp import web
from azella import modules
from azella.studio import library2 as lib
from azella.studio.smart_filters import validate
from azella.studio.unified_search import search


def install(app,repo,response):
    async def call(fn,*args,**kw):
        try:return await asyncio.to_thread(fn,*args,**kw)
        except PermissionError:raise web.HTTPForbidden(reason='Library or collection unavailable') from None
    def root():return modules.database()
    def search_data(user,data):
        fields={'query','kind','year','tag','source','sort','order','libraries','filters','include_archived','offset','limit'}
        if not isinstance(data,dict) or set(data)-fields:raise ValueError('Unsupported search field')
        validate(data.get('filters',{}))
        if len(json.dumps(data,ensure_ascii=False))>32768:raise ValueError('Search definition: at most 32 KB')
        for field in ('query','kind','tag','source'):
            if field in data and (not isinstance(data[field],str) or len(data[field])>200):raise ValueError('Invalid '+field)
        if 'year' in data and (type(data['year']) not in (str,int) or len(str(data['year']))>200):raise ValueError('Invalid year')
        if data.get('sort','title') not in ('title','newest'):raise ValueError('Invalid sorting')
        if 'include_archived' in data and type(data['include_archived']) is not bool:raise ValueError('Archive selection requires boolean')
        for field,maximum in (('offset',1000),('limit',100)):
            if field in data and (type(data[field]) is not int or not (1 if field=='limit' else 0)<=data[field]<=maximum):raise ValueError('Invalid page')
        selectors=data.get('libraries')
        if selectors is not None and (not isinstance(selectors,list) or not 1<=len(selectors)<=30):raise ValueError('Select 1..30 libraries')
        for selector in selectors or []:lib.resolve(root(),user,selector)
        return data
    async def profiles(request):
        if request.method=='GET':return response(await call(lib.profiles,repo,root(),request['user']))
        return response(await call(lib.profile_save,repo,root(),request['user'],await request.json()))
    async def collections(request):
        if request.method=='GET':return response(await call(lib.collections,repo,root(),request['user']))
        return response(await call(lib.configure_collection,repo,root(),request['user'],await request.json()))
    async def collection(request):
        ident=int(request.match_info['id'])
        if request.method=='GET':return response(await call(lib.collection_records,repo,root(),request['user'],ident,int(request.query.get('offset',0)),int(request.query.get('limit',60))))
        data=await request.json()
        if data.get('operation')=='member':return response(await call(lib.membership,repo,root(),request['user'],ident,data))
        return response(await call(lib.add_records,repo,root(),request['user'],ident,data))
    async def find(request):
        data=await request.json()
        if not isinstance(data,dict):raise ValueError('Search definition must be an object')
        remember=data.pop('remember',False)
        data=await call(search_data,request['user'],data)
        result=await call(search,repo,root(),request['user'],**data)
        if remember is True and data.get('query'):
            def save():
                with repo.connection() as db:
                    db.execute('INSERT INTO studio_search_history(user_id,query) VALUES(%s,%s) ON CONFLICT(user_id,query) DO UPDATE SET updated_at=now()',(request['user']['id'],data['query']))
                    db.execute('DELETE FROM studio_search_history WHERE user_id=%s AND query NOT IN(SELECT query FROM studio_search_history WHERE user_id=%s ORDER BY updated_at DESC LIMIT 20)',(request['user']['id'],request['user']['id']))
            await call(save)
        return response(result)
    async def saved(request):
        user=request['user']['id']
        if not await call(lib.accessible_libraries,root(),request['user']):raise web.HTTPForbidden()
        if request.method=='GET':return response({'saved':await call(repo.query,'SELECT * FROM studio_saved_searches WHERE user_id=%s ORDER BY name',(user,)),'recent':await call(repo.query,'SELECT query,updated_at FROM studio_search_history WHERE user_id=%s ORDER BY updated_at DESC LIMIT 20',(user,))})
        data=await request.json();query=await call(search_data,request['user'],data.get('query',{}))
        from azella.studio.domain import text
        def save():
            with repo.connection() as db:
                db.execute('SELECT pg_advisory_xact_lock(%s)',(user,))
                if data.get('id'):
                    row=db.execute('UPDATE studio_saved_searches SET name=%s,query=%s::jsonb,revision=revision+1 WHERE id=%s AND user_id=%s AND revision=%s RETURNING id',(text(data.get('name'),100),json.dumps(query),int(data['id']),user,data.get('revision'))).fetchone()
                    if not row:raise ValueError('Saved search changed or unavailable')
                else:
                    if db.execute('SELECT count(*) AS n FROM studio_saved_searches WHERE user_id=%s',(user,)).fetchone()['n']>=100:raise ValueError('At most 100 saved searches')
                    row=db.execute('INSERT INTO studio_saved_searches(user_id,name,query) VALUES(%s,%s,%s::jsonb) RETURNING id',(user,text(data.get('name'),100),json.dumps(query))).fetchone()
                return row
        return response(await call(save))
    async def personal(request):
        if request.method=='GET':data=dict(library=json.loads(request.query['library']),id=int(request.query['id']));changes=None
        else:data=await request.json();changes=data.get('personal',{})
        return response(await call(lib.personal,repo,root(),request['user'],data.get('library'),int(data['id']),changes))
    async def record(request):
        from azella.studio.library_transfers import read_source
        from azella.catalog_publishing import rendered_card
        from azella.media import plain_card
        library=await call(lib.resolve,root(),request['user'],json.loads(request.query['library']))
        row=await call(read_source,repo,root(),library,int(request.query['id']))
        p=row['payload'];kind=p.get('_studio_kind',row['category'])
        item={'kind':kind,'title':p['title'],'description':p.get('description',''),'attributes':p,'sources':p.get('sources',[])}
        return response({'revision':row['revision'],'id':row['id'],'title':p['title'],'category':kind,'text':plain_card(rendered_card(item,p.get('tags',[]))),'images':len(row.get('media',[])) if modules.enabled('media',root(),library.get('group_id',0)) else 0})
    async def image(request):
        from azella.studio.library_transfers import read_source,source_images
        library=await call(lib.resolve,root(),request['user'],json.loads(request.query['library']))
        if not modules.enabled('media',root(),library.get('group_id',0)):raise web.HTTPForbidden()
        row=await call(read_source,repo,root(),library,int(request.query['id']))
        index=int(request.query.get('index',0))
        if not 0<=index<len(row.get('media',[])):raise web.HTTPNotFound()
        images=await call(source_images,root(),library,dict(row,media=[row['media'][index]]))
        return web.Response(body=images[0]['content'],content_type='image/webp',headers={'Cache-Control':'private, no-store'})
    async def archive(request):
        from azella.studio.library_archive import export_archive
        data=await request.json()
        content=await call(export_archive,repo,root(),request['user'],data.get('library'),data.get('ids'),with_images=data.get('with_images') is True,include_sources=data.get('include_sources') is True)
        return web.Response(body=content,content_type='application/zip',headers={'Content-Disposition':'attachment; filename="azella-library.zip"','Cache-Control':'private, no-store'})
    app.router.add_get('/api/library2/record',record);app.router.add_get('/api/library2/image',image)
    app.router.add_post('/api/library2/archive',archive)
    app.router.add_get('/api/library2/profiles',profiles);app.router.add_post('/api/library2/profiles',profiles)
    app.router.add_get('/api/library2/collections',collections);app.router.add_post('/api/library2/collections',collections)
    app.router.add_get(r'/api/library2/collections/{id:\d+}',collection);app.router.add_post(r'/api/library2/collections/{id:\d+}',collection)
    app.router.add_post('/api/library2/search',find)
    app.router.add_get('/api/library2/searches',saved);app.router.add_post('/api/library2/searches',saved)
    app.router.add_get('/api/library2/personal',personal);app.router.add_post('/api/library2/personal',personal)
