"""Current-grant provider lookup, image review and automation orchestration."""
import asyncio
import hashlib
import json
from aiohttp import web
from azella import modules
from azella.studio import platform_automation as automation
from azella.studio.accounts import allows
from azella.studio.library_transfers import resolve_library,read_source
from azella.studio.domain import validate_item


def install(app,repo,response,quota_media_store):
    async def call(fn,*args,**kwargs):
        try:return await asyncio.to_thread(fn,*args,**kwargs)
        except PermissionError:raise web.HTTPForbidden(reason='Permission or source library unavailable') from None
    def root():return modules.database()
    async def global_editor(request):
        if not allows(request['user'],'library'):raise web.HTTPForbidden()
        return await call(resolve_library,root(),request['user'],{'kind':'global'},write=True)
    async def overview(request):
        await global_editor(request)
        return response(await call(automation.overview,repo,request['user']))
    async def providers(request):
        await global_editor(request)
        if request.method=='GET':return response(await call(automation.settings,repo,request['user']))
        return response(await call(automation.configure_provider,repo,request['user'],await request.json()))
    async def policies(request):
        await global_editor(request)
        return response(await call(automation.configure_policy,repo,request['user'],await request.json()))
    async def lookup(request):
        from azella.studio.metadata_discovery import lookup as discover
        data=await request.json()
        if data.get('consent') is not True:raise ValueError('Confirm disclosure of title/year/author or source URL to the selected provider')
        library=await call(resolve_library,root(),request['user'],data.get('library',{'kind':'global'}),write=True)
        record=None
        if not modules.enabled('enrichment',root(),library.get('group_id',0)):raise web.HTTPForbidden()
        if data.get('id'):
            row=await call(read_source,repo,root(),library,int(data['id']));p=row['payload']
            record=dict(id=row['id'],revision=row['revision'],library=data.get('library',{'kind':'global'}))
            item=dict(kind=p.get('_studio_kind',row['category']),title=p['title'],description=p.get('description',''),attributes=p,sources=p.get('sources',[]))
        else:item=validate_item(data.get('item',{}))
        try:
            result=await discover(item,data.get('selection'),provider=data.get('provider'),repo=repo)
            if record:result['record']=record
            return response(result)
        except (ValueError,KeyError,TypeError):raise ValueError('Provider unavailable, disabled or selection invalid; check setup and retry') from None
        except Exception:raise ValueError('Metadata lookup failed; no changes were applied') from None
    async def proposal(request):
        from azella.studio.metadata_proposals import preview
        return response(await call(preview,repo,root(),request['user'],await request.json()))
    async def apply_metadata(request):
        from azella.studio.metadata_proposals import apply
        return response(await call(apply,repo,root(),request['user'],(await request.json()).get('token')))
    async def catalog(request):
        library=await call(resolve_library,root(),request['user'],json.loads(request.query.get('library','{"kind":"global"}')),write=True)
        if not modules.enabled('enrichment',root(),library.get('group_id',0)):raise web.HTTPForbidden()
        from azella.studio.metadata_discovery import PROVIDERS
        rows=await call(repo.query,'SELECT name,enabled FROM studio_metadata_providers')
        return response([dict(name=r['name'],enabled=r['enabled'],kinds=PROVIDERS[r['name']]['kinds'],automatic=PROVIDERS[r['name']]['automatic']) for r in rows if r['name'] in PROVIDERS])
    async def attach(request):
        from azella.studio.metadata_discovery import image,PROVIDERS
        from azella.studio.media import download_image
        from azella.studio.quality import safe_url
        from azella.studio.item_media import attach_discovered
        data=await request.json()
        library=await call(resolve_library,root(),request['user'],data.get('library',{'kind':'global'}),write=True)
        if data.get('rights_confirmed') is not True or not isinstance(data.get('license'),str) or not data['license'].strip():raise ValueError('Confirm image usage rights and specify the license/permission basis')
        source=data.get('source_url','');attribution=data.get('attribution','')
        if not safe_url(source) or not isinstance(attribution,str) or not attribution.strip() or any(len(v)>2000 or '\x00' in v for v in (source,attribution,data['license'])):raise ValueError('Provide safe source and attribution up to 2000 characters')
        provider=data.get('provider')
        if provider not in PROVIDERS or not image(data.get('url'),source,provider):raise ValueError('Unapproved provider image URL')
        config=await call(repo.query,'SELECT enabled,terms_acknowledged FROM studio_metadata_providers WHERE name=%s',(provider,))
        if not config or not config[0]['enabled'] or not config[0]['terms_acknowledged']:raise ValueError('Provider disabled')
        ident=int(data['id'])
        if library['kind']!='global':
            current=await call(read_source,repo,root(),library,ident)
            if current['revision']!=data.get('revision'):raise ValueError('Record changed')
            name,content,mime=await call(download_image,data['url'])
            from azella.studio.scoped_images import attach
            return response(await call(attach,repo,root(),request['user'],data,name,content))
        current=await call(repo.item,ident)
        if not current or current['revision']!=data.get('revision'):raise ValueError('Record changed; reload before downloading')
        name,content,mime=await call(download_image,data['url'])
        digest,reservation=await quota_media_store(request,name,content,event_key='discovered:'+str(request['user']['id'])+':'+str(ident)+':'+hashlib.sha256(content).hexdigest())
        await call(reservation.complete,success=True)
        result=await call(attach_discovered,repo,request['user']['id'],ident,data['revision'],dict(digest=digest,filename=name,size=len(content),mime=mime,source_url=source,license=data['license'],attribution=attribution))
        from azella.studio.scoped_images import properties
        return response(dict(result,properties=properties(content)))
    async def jobs(request):
        await global_editor(request)
        return response(await call(automation.control,repo,request['user'],request.match_info['kind'],request.match_info['id'],await request.json()))
    async def assistant(request):
        from azella.studio.library_assistant import answer
        data=await request.json()
        return response(await call(answer,repo,root(),request['user'],data.get('question'),data.get('libraries')))
    async def scoped_jobs(request):
        from azella.studio import scoped_enrichment as scoped
        if request.method=='GET':return response(await call(scoped.listing,repo,root(),request['user']))
        return response(await call(scoped.enqueue,repo,root(),request['user'],await request.json()))
    async def scoped_policy(request):
        from azella.studio.scoped_enrichment import policy
        return response(await call(policy,repo,root(),request['user'],await request.json()))
    async def scoped_control(request):
        from azella.studio.scoped_enrichment import control
        return response(await call(control,repo,root(),request['user'],int(request.match_info['id']),(await request.json()).get('operation')))
    async def media_info(request):
        from azella.studio.scoped_images import info
        return response(await call(info,repo,root(),request['user'],json.loads(request.query['library']),int(request.query['id'])))
    app.router.add_get('/api/automation/media-info',media_info)
    async def scoped_primary(request):
        from azella.studio.scoped_images import primary
        return response(await call(primary,repo,root(),request['user'],await request.json()))
    app.router.add_post('/api/automation/scoped-primary',scoped_primary)
    app.router.add_get('/api/automation/scoped-jobs',scoped_jobs)
    app.router.add_post('/api/automation/scoped-jobs',scoped_jobs)
    app.router.add_post('/api/automation/scoped-policy',scoped_policy)
    app.router.add_post(r'/api/automation/scoped-jobs/{id:\d+}',scoped_control)
    async def completion(request):
        from azella.studio import platform_completion as service
        name=request.match_info['service'];user=request['user']
        if name=='views':result=await call(service.views,repo,user,await request.json() if request.method=='POST' else None)
        elif name=='preferences':result=await call(service.preferences,repo,user,await request.json() if request.method=='POST' else None)
        elif name=='recommendations':result=await call(service.recommendations,repo,root(),user)
        elif name=='alerts':result=await call(service.alerts,repo,root(),user)
        elif name=='typed-proposal':result=await call(service.proposals,repo,root(),user,await request.json())
        else:result=await call(service.operations,repo,root(),user)
        return response(result)
    app.router.add_get(r'/api/automation/{service:views|preferences|recommendations|alerts|operations}',completion)
    app.router.add_post(r'/api/automation/{service:views|preferences|typed-proposal}',completion)
    app.router.add_get('/api/automation/catalog',catalog)
    app.router.add_get('/api/automation/overview',overview)
    app.router.add_get('/api/automation/providers',providers);app.router.add_post('/api/automation/providers',providers)
    app.router.add_post('/api/automation/policies',policies)
    app.router.add_post('/api/automation/lookup',lookup)
    app.router.add_post('/api/automation/images',attach)
    app.router.add_post('/api/automation/proposal',proposal)
    app.router.add_post('/api/automation/apply',apply_metadata)
    app.router.add_post('/api/automation/assistant',assistant)
    app.router.add_post(r'/api/automation/jobs/{kind:enrichment|covers}/{id:\d+}',jobs)
