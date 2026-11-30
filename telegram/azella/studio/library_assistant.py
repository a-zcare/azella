"""Deterministic, non-executing natural-language library plans.

Imported record text never becomes executable instructions. Paid AI remains in
existing consent/budget-guarded endpoints; local operations need no vendor key.
"""
import re
import json

def json_key(value):return json.dumps(value,sort_keys=True)
from azella.studio.accounts import allows
from azella.studio.library_transfers import accessible_libraries
from azella.studio.unified_search import search


def plan(question):
    if not isinstance(question,str) or not 1<=len(question.strip())<=500:raise ValueError('Question: 1..500 characters')
    text=question.casefold();kind=''
    for category,pattern in [('anime',r'аниме|anime'),('recipe',r'рецепт|recipe'),('book',r'книг|книгу|book'),('series',r'сериал|series'),('movie',r'фильм|movies?|films?'),('place',r'мест|places?|places'),('article',r'стать|разное|articles?')]:
        if re.search(pattern,text):kind=category;break
    operation='search';filters={};query='';limit=30
    if re.search(r'дублик|duplicate',text):operation='duplicates'
    elif re.search(r'публика|telegram|publish',text):operation='publication_preview'
    elif re.search(r'облож|картин|cover|image|poster',text):operation='cover_suggestions';filters={'field':'has_image','op':'eq','value':False}
    elif re.search(r'неполн|незаполн|incomplete|missing metadata',text):operation='quality'
    if re.search(r'без описан|нет описан|without descriptions?|missing descriptions?',text):filters={'field':'description','op':'eq','value':''}
    if re.search(r'дополни|обогат|enrich|suggest missing',text):operation='enrichment_suggestions'
    if re.search(r'summari[sz]e|кратк.*опис|перескаж',text):operation='summary'
    elif re.search(r'suggest tags|предлож.*тег',text):operation='tags'
    elif re.search(r'classify|классифиц',text):operation='classification'
    match=re.search(r'(?:содерж\w*|containing|contains)\s+(.+?)[.!?]?$',text)
    if match:query=match.group(1).strip()[:200]
    if not kind and not filters and operation=='search':query=question.strip()[:200]
    quoted=re.search(r'[«\"]([^»\"]{1,200})[»\"]',question)
    if quoted:query=quoted[1]
    count=re.search(r'\b([1-9][0-9]?)\b',text)
    if count:limit=min(50,int(count.group(1)))
    return dict(operation=operation,kind=kind,filters=filters,query=query,limit=limit)


def answer(repo,root,user,question,libraries=None):
    p=plan(question)
    if p['operation'] in ('summary','tags','classification'):
        from azella.studio.platform_completion import proposals
        from azella.studio.library_transfers import resolve_library,read_source
        result=search(repo,root,user,p['query'],kind=p['kind'],libraries=libraries,limit=p['limit'])
        proposal=None
        if result['total']==1:
            row=result['rows'][0];source=resolve_library(root,user,row['library']);record=read_source(repo,root,source,row['id'])
            proposal=proposals(repo,root,user,dict(tool=p['operation'],library=row['library'],id=row['id'],revision=record['revision']))
        return dict(plan=p,result=result,proposal=proposal,requires_confirmation=True,next='library2',notice='Local proposal only. Select one record if ambiguous; apply through its revision-checked editor.')
    if p['operation']=='publication_preview':
        if not allows(user,'publish'):raise PermissionError('Publishing permission required')
        from azella.studio.library_transfers import resolve_library
        resolve_library(root,user,{'kind':'global'})
        # Only reviewed records; this is a selection preview, never an enqueue/send.
        result=search(repo,root,user,kind=p['kind'],libraries=[{'kind':'global'}],filters={'field':'status','op':'in','value':['approved','published']},limit=p['limit'])
        return dict(plan=p,result=result,requires_confirmation=True,next='catalog-publishing',notice='Selection only. Use the publishing preview and explicit approval; no queue job was created.')
    if p['operation'] in ('duplicates','quality'):
        from azella.studio.quality import inspect_item,quality_score
        from azella.studio.duplicates import candidates
        from azella.studio.library_transfers import resolve_library,read_source
        result=search(repo,root,user,kind=p['kind'],libraries=libraries,limit=p['limit'])
        detailed=[];diagnostics=[];pairs=[];seen=set()
        for row in result['rows']:
            library=resolve_library(root,user,row['library'])
            source=read_source(repo,root,library,row['id']);payload=source['payload']
            item=dict(id=row['id'],kind=payload.get('_studio_kind',row['category']),title=row['title'],description=payload.get('description',''),attributes=payload,sources=payload.get('sources',[]),tags=payload.get('tags',[]),has_image=bool(source.get('media')))
            key=json_key(row['library'])
            issues=inspect_item(item)
            diagnostics.append(dict(id=row['id'],library=row['library'],score=quality_score(item,issues),issues=issues))
            for hint in candidates(item,[old for old_key,old in detailed if old_key==key]):
                pair=tuple(sorted([row['id'],hint['id']]))
                if (key,pair) not in seen:pairs.append(dict(first=pair[0],second=pair[1],library=row['library'],score=hint['score'],reasons=hint['reasons'],automatic=False));seen.add((key,pair))
            detailed.append((key,item))
        return dict(plan=p,result=result,diagnostics=diagnostics,duplicates=pairs,next='library-quality',requires_confirmation=True,notice='Read-only analysis of this accessible result page. Counts and duplicate hints are bounded by the displayed selection; use the full scoped scan before repair. No merge was executed.')
    result=search(repo,root,user,p['query'],kind=p['kind'],libraries=libraries,filters=p['filters'],limit=p['limit'])
    return dict(plan=p,result=result,requires_confirmation=p['operation']!='search',next='automation-center' if p['operation']!='search' else 'library2',notice='Local search/plan only; external lookup, changes and publishing require their own controls.')
