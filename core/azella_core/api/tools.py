"""Explicitly selected read-only tools. No arbitrary code, URLs, SQL or writes."""
import json
from . import service

NAMES={'library_search','random_recommendation','record_lookup','category_browse'}

def execute(repo,p,data,tool):
    if not isinstance(tool,dict) or set(tool)-{'name','query','category','id'} or tool.get('name') not in NAMES:raise ValueError('Unsupported read-only tool')
    guild=service.scope_access(repo,p,data,library=True)
    if not guild.get('ai_library_tools'):raise PermissionError('Library-to-AI transfer disabled')
    query={k:v for k,v in tool.items() if k!='name'};query['limit']=3
    mode={'library_search':'search','random_recommendation':'random','record_lookup':'record','category_browse':'search'}[tool['name']]
    result=service.library(repo,query,mode)
    # Only reviewed shared records, no private context, sources or external secrets.
    records=result.get('records',[result])
    safe=[{'id':r['id'],'title':r['title'],'category':r['category'],'description':r['description'][:300]} for r in records]
    while safe and len(json.dumps(safe,ensure_ascii=False).encode())>1600:safe.pop()
    return safe
