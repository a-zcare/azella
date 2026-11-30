"""A bounded filter AST compiled to parameterized SQL for each catalog dialect."""
import math
import re
from datetime import datetime

COMMON={'title','description','category','year','author','director','genres','tags','country','language','rating','status','source','created','modified','has_image','personal.status','personal.rating','personal.progress','personal.viewed'}


def validate(node,depth=0,budget=None):
    budget=budget if budget is not None else [0];budget[0]+=1
    if depth>4 or budget[0]>40 or not isinstance(node,dict):raise ValueError('Filter: at most 40 nodes, depth 4')
    if not node:return {}
    if set(node) in ({'all'},{'any'}):
        values=next(iter(node.values()))
        if not isinstance(values,list) or not 1<=len(values)<=20:raise ValueError('Filter groups: 1..20 conditions')
        for value in values:validate(value,depth+1,budget)
        return node
    if set(node)!={'field','op','value'}:raise ValueError('Invalid filter condition')
    field,op,value=node['field'],node['op'],node['value']
    if not isinstance(field,str) or field not in COMMON and not re.fullmatch(r'attributes\.[a-z][a-z0-9_]{0,63}',field):raise ValueError('Unsupported filter field')
    if op not in ('eq','contains','gte','lte','in'):raise ValueError('Unsupported filter operator')
    values=value if op=='in' else [value]
    if not isinstance(values,list) or not 1<=len(values)<=30:raise ValueError('Filter values: 1..30')
    for v in values:
        if not isinstance(v,(str,int,float,bool)) or isinstance(v,str) and (len(v)>500 or '\x00' in v) or isinstance(v,float) and not math.isfinite(v):raise ValueError('Invalid filter value')
    if field=='has_image' and (op!='eq' or type(value) is not bool):raise ValueError('Image filter requires boolean equality')
    if field in ('personal.rating','personal.progress') and op!='contains':
        if any(type(v) not in (int,float) for v in values):raise ValueError('Personal numeric filters require numbers')
    if field in ('created','modified','personal.viewed'):
        if op=='contains':raise ValueError('Date filters require equality or a range')
        for value in values:
            if not isinstance(value,str):raise ValueError('Date filter requires ISO date')
            try:datetime.fromisoformat(value.replace('Z','+00:00'))
            except ValueError:raise ValueError('Invalid ISO date') from None
    return node


def compile_filter(node,*,postgres=True,personal=False,media_table=None,personal_ids=None):
    validate(node)
    placeholder='%s' if postgres else '?'
    def field(key):
        if key=='category':return 'i.kind' if postgres else "coalesce(json_extract(i.payload,'$._studio_kind'),i.category)"
        if key=='title':return 'i.title'
        if key=='description':return 'i.description' if postgres else "coalesce(json_extract(i.payload,'$.description'),'')"
        if key=='status':return "CASE WHEN i.archived THEN 'archived' ELSE i.lifecycle END" if postgres else ('i.state' if personal else "CASE WHEN coalesce(json_extract(i.payload,'$._studio_archived'),0)=1 THEN 'archived' ELSE 'approved' END")
        if key in ('created','modified'):return 'i.'+('created_at' if key=='created' else 'updated_at' if postgres or personal else 'created_at')
        if key=='tags' and postgres:return "(SELECT string_agg(t.name,',') FROM studio_item_tags it JOIN studio_tags t ON t.id=it.tag_id WHERE it.item_id=i.id)"
        if key=='source':return "i.sources::text" if postgres else "coalesce(json_extract(i.payload,'$.source'),json_extract(i.payload,'$.sources'),'')"
        if key=='has_image':
            if postgres:return "EXISTS(SELECT 1 FROM studio_item_media im JOIN studio_media m ON m.id=im.media_id WHERE im.item_id=i.id AND m.mime IN ('image/jpeg','image/png','image/webp'))"
            return 'EXISTS(SELECT 1 FROM '+media_table+' im WHERE im.item_id=i.id)' if media_table else '0'
        attr=key.removeprefix('attributes.')
        if postgres:return "i.attributes->>'"+attr+"'"
        return "json_extract(i.payload,'$."+attr+"')"
    def walk(n):
        if not n:return 'true',[]
        if 'all' in n or 'any' in n:
            mode='all' if 'all' in n else 'any';values=[walk(v) for v in n[mode]]
            return '('+(' AND ' if mode=='all' else ' OR ').join(v[0] for v in values)+')',[p for v in values for p in v[1]]
        key,op,value=n['field'],n['op'],n['value']
        if key.startswith('personal.'):
            if personal_ids is None:raise ValueError('Personal filter context required')
            ids=personal_ids(n)
            return ('i.id IN ('+','.join(placeholder for _ in ids)+')',ids) if ids else ('false',[])
        expr=field(key)
        if key=='has_image':return '('+expr+')='+placeholder,[value]
        values=value if op=='in' else [value]
        if op in ('gte','lte') and isinstance(value,(int,float)) and not isinstance(value,bool):
            if postgres:expr="CASE WHEN ("+expr+") ~ '^-?[0-9]+([.][0-9]+)?$' THEN ("+expr+")::numeric END"
            else:expr='CAST('+expr+' AS REAL)'
        elif key in ('created','modified'):
            if not postgres:expr='datetime('+expr+(",'unixepoch')" if personal else ')')
            values=[v.replace('T',' ').replace('Z','+00:00') for v in values]
        else:expr='COALESCE(CAST('+expr+(' AS TEXT)' if postgres else ' AS TEXT)')+",'')"
        if op=='contains':
            escaped=str(value).replace('!','!!').replace('%','!%').replace('_','!_')
            return 'lower('+expr+') LIKE lower('+placeholder+") ESCAPE '!'",['%'+escaped+'%']
        if op=='in':return expr+' IN ('+','.join(placeholder for _ in values)+')',[str(v) for v in values]
        operator={'eq':'=','gte':'>=','lte':'<='}[op]
        numeric=op in ('gte','lte') and isinstance(value,(int,float)) and not isinstance(value,bool)
        return expr+operator+placeholder,[value if numeric else values[0] if key in ('created','modified') else str(value)]
    return walk(node)
