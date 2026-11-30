"""Fill-only metadata previews reuse canonical batches and scoped repair receipts."""
import copy
import json
import secrets
from azella.studio.content_tools import fill_missing,changes,save_plan,snapshot
from azella.studio.domain import validate_item
from azella.studio.library_transfers import resolve_library,read_source,public_selector

FACT_FIELDS={'year','genres','author','director','original_title','alternative_titles','episodes','seasons','runtime_minutes','isbn','country','city','region','address','coordinates','url','map_url','ingredients','steps','preparation_minutes','servings','tips','language','external_id','published_at'}


def factual(candidate):
    value=validate_item(candidate)
    value['attributes']={k:v for k,v in value['attributes'].items() if k in FACT_FIELDS}
    return value


def preview(repo,root,user,data):
    library=resolve_library(root,user,data.get('library',{'kind':'global'}),write=True)
    candidate=factual(data.get('candidate',{}));ident=int(data['id'])
    if library['kind']=='global':
        with repo.connection() as db:
            before=snapshot(db,ident)
            if before['revision']!=data.get('revision') or candidate['kind']!=before['kind']:raise ValueError('Record changed or category mismatch')
            after=fill_missing(before,candidate)
            if not changes(before,after):raise ValueError('No empty fields can be filled')
            after['editorial_state']='draft'
            result=save_plan(repo,db,user['id'],'metadata_manual',[dict(before=before,after=after)])
            return dict(result,scope='global')
    before=read_source(repo,root,library,ident)
    kind=before['payload'].get('_studio_kind',before['category'])
    if before['revision']!=data.get('revision') or candidate['kind']!=kind:raise ValueError('Record changed or category mismatch')
    after=copy.deepcopy(before['payload'])
    if after.get('description') in (None,''):after['description']=candidate['description']
    for field,value in candidate['attributes'].items():
        if after.get(field) in (None,'',[],{}):after[field]=value
    if after==before['payload']:raise ValueError('No empty fields can be filled')
    sources=list(after.get('sources') or [])
    for value in candidate['sources']:
        if value not in sources:sources.append(value)
    after['sources']=sources
    from azella.personal_libraries import PersonalLibrary
    reserved={k:v for k,v in before['payload'].items() if k.startswith('_')}
    checked=PersonalLibrary.validate(kind,{k:v for k,v in after.items() if not k.startswith('_')})
    after=dict(checked,**reserved)
    token=secrets.token_urlsafe(24)
    actions=[dict(before=before,after=after,archive=False)]
    with repo.connection() as db:
        db.execute("INSERT INTO studio_library_repairs(token,user_id,selector,actions,purpose) VALUES(%s,%s,%s::jsonb,%s::jsonb,'metadata')",(token,user['id'],json.dumps(public_selector(library)),json.dumps(actions)))
        repo.audit(db,user['id'],'metadata.private_preview',{'record_id':ident,'kind':library['kind']})
    return dict(scope=library['kind'],token=token,rows=[dict(id=ident,before=before['payload'],after=after)])


def apply(repo,root,user,token):
    if not repo.query("SELECT 1 FROM studio_library_repairs WHERE token=%s AND user_id=%s AND purpose='metadata'",(token,user['id'])):raise PermissionError('Metadata preview unavailable')
    from azella.studio.library_audit import apply as apply_repair
    return apply_repair(repo,root,user,token)
