"""Bounded, consistently sorted search across each currently authorized library."""
import heapq
import json
from azella_core.catalog_storage import reading
from azella_core.search import fold,words
from azella.studio.accounts import can_view_unreviewed
from azella.studio.library_transfers import accessible_libraries,resolve_library,sqlite_library,public_selector



def validate_order(order):
    if order is None:return None
    if not isinstance(order,list) or not 1<=len(order)<=3:raise ValueError('Sort: 1..3 columns')
    seen=set()
    for clause in order:
        if not isinstance(clause,dict) or set(clause)!={'field','direction'} or clause['field'] not in ('title','category','year') or clause['direction'] not in ('asc','desc') or clause['field'] in seen:raise ValueError('Invalid sorting column')
        seen.add(clause['field'])
    return order


class Descending:
    def __init__(self,value):self.value=value
    def __lt__(self,other):return self.value>other.value
    def __eq__(self,other):return isinstance(other,Descending) and self.value==other.value


def sql_order(order,postgres):
    parts=[]
    for clause in order:
        field=clause['field']
        if field=='year':
            raw="i.attributes->>'year'" if postgres else "json_extract(i.payload,'$.year')"
            expr="CASE WHEN ("+raw+") ~ '^[0-9]{1,4}$' THEN ("+raw+")::int ELSE 0 END" if postgres else "CASE WHEN CAST("+raw+" AS TEXT) NOT GLOB '*[^0-9]*' AND length(CAST("+raw+" AS TEXT)) BETWEEN 1 AND 4 THEN CAST("+raw+" AS INTEGER) ELSE 0 END"
        else:expr=('i.title' if field=='title' else 'i.kind' if postgres else "coalesce(json_extract(i.payload,'$._studio_kind'),i.category)")+(' COLLATE "C"' if postgres else ' COLLATE BINARY')
        parts.append(expr+' '+clause['direction'].upper())
    return ','.join(parts)+',i.id'

def search(repo,root,user,query='',*,kind='',year='',tag='',source='',sort='title',offset=0,limit=30,libraries=None,filters=None,include_archived=False,record_ids=None,order=None):
    if not isinstance(query,str) or len(query)>200:raise ValueError('Query: up to 200 characters')
    if type(offset) is not int or not 0<=offset<=1000 or type(limit) is not int or not 1<=limit<=100:raise ValueError('Invalid page')
    validate_order(order)
    if order and record_ids is not None:raise ValueError('Explicit reference order cannot be combined with column sorting')
    if sort not in ('title','newest'):raise ValueError('Invalid sorting')
    if any(not isinstance(v,str) or len(v)>200 for v in (kind,str(year),tag,source)):raise ValueError('Invalid filter')
    from azella.studio.domain import TYPES
    if kind and kind not in TYPES:raise ValueError('Invalid category')
    from azella.studio.smart_filters import validate,compile_filter
    validate(filters or {})
    if libraries is not None and (not isinstance(libraries,list) or not 1<=len(libraries)<=30):raise ValueError('Select 1..30 libraries')
    if record_ids is not None and (not isinstance(record_ids,list) or not 1<=len(record_ids)<=1000 or any(type(i)is not int or i<=0 for i in record_ids)):raise ValueError('Invalid record references')
    ranks={ident:index for index,ident in enumerate(record_ids or [])}
    candidates=[];total=0;wanted=offset+limit
    key=(lambda r:(r['title'],r['library']['kind'],r['library'].get('group_id',0),r['id'])) if sort=='title' else (lambda r:(-r['_created'],r['library']['kind'],r['library'].get('group_id',0),-r['id']))
    if order:
        def key(r):
            values=[]
            for clause in order:
                value=r.get(clause['field'],'')
                values.append(Descending(value) if clause['direction']=='desc' else value)
            return (*values,r['library']['kind'],r['library'].get('group_id',0),r['id'])
    if record_ids is not None:key=lambda r:(ranks.get(r['id'],1001),r['library']['kind'],r['id'])
    seen=set()
    for selector in libraries if libraries is not None else accessible_libraries(root,user):
        library=resolve_library(root,user,selector)
        library_key=(library['kind'],library.get('owner'),library.get('group_id'))
        if library_key in seen:continue
        seen.add(library_key)
        def personal_ids(condition):
            from azella.studio.library2 import key as library_key
            from azella import modules
            if not modules.enabled('personal',root,library.get('group_id',0)):raise PermissionError('Personal module disabled')
            telegram=user.get('telegram_id')
            if type(telegram) is not int:return []
            name=condition['field'].split('.',1)[1];op=condition['op'];value=condition['value']
            expr='viewed_at' if name=='viewed' else "document->>'"+name+"'"
            params=[telegram,library_key(library)]
            if name in ('rating','progress') and op!='contains':expr="CASE WHEN ("+expr+") ~ '^[0-9]+([.][0-9]+)?$' THEN ("+expr+")::numeric END"
            if op=='in':predicate=expr+'=ANY(%s'+('::timestamptz[]' if name=='viewed' else '')+')';params.append(value)
            elif op=='contains':predicate='lower('+expr+") LIKE lower(%s) ESCAPE '!'";params.append('%'+str(value).replace('!','!!').replace('%','!%').replace('_','!_')+'%')
            else:predicate=expr+{'eq':'=','gte':'>=','lte':'<='}[op]+'%s';params.append(value)
            found=repo.query('SELECT record_id FROM studio_record_personal WHERE telegram_id=%s AND library_key=%s AND '+predicate+' LIMIT 1001',params)
            if len(found)>1000:raise ValueError('Refine personal filters to at most 1000 matches')
            return [r['record_id'] for r in found]
        clauses=[];params=[]
        if library['kind']=='global':
            clauses=['i.trashed_at IS NULL']
            if not include_archived or not can_view_unreviewed(user):clauses.append('NOT i.archived')
            extra,bound=compile_filter(filters or {},postgres=True,personal_ids=personal_ids);clauses.append(extra);params.extend(bound)
            if not can_view_unreviewed(user):clauses.append("i.lifecycle IN ('approved','published')")
            if kind:clauses.append('i.kind=%s');params.append(kind)
            for term in words(query)[:20]:
                clauses.append("to_tsvector('simple',i.title || ' ' || i.description || ' ' || i.attributes::text) @@ plainto_tsquery('simple',%s)");params.append(term)
            if year:clauses.append("i.attributes->>'year'=%s");params.append(str(year))
            if tag:clauses.append('EXISTS(SELECT 1 FROM studio_item_tags it JOIN studio_tags t ON t.id=it.tag_id WHERE it.item_id=i.id AND lower(t.name)=lower(%s))');params.append(tag)
            if source:clauses.append('i.sources::text ILIKE %s');params.append('%'+source+'%')
            if record_ids is not None:clauses.append('i.id=ANY(%s)');params.append(record_ids)
            where=' AND '.join(clauses)
            total+=repo.query('SELECT count(*) AS n FROM studio_items i WHERE '+where,params)[0]['n']
            ordering='i.title COLLATE "C",i.id' if sort=='title' else 'i.created_at DESC,i.id DESC'
            if order:ordering=sql_order(order,True)
            if record_ids is not None:ordering='array_position(ARRAY['+','.join(str(i) for i in record_ids)+']::bigint[],i.id)'
            rows=repo.query('SELECT i.id,i.kind AS category,i.title,i.description,i.attributes AS payload,extract(epoch FROM i.created_at) AS created_at FROM studio_items i WHERE '+where+' ORDER BY '+ordering+' LIMIT %s',(*params,wanted))
        else:
            path=sqlite_library(root,library)
            if not path.is_file():continue
            clauses=["deleted_at IS NULL"] if library['kind']=='personal' else ["COALESCE(json_extract(payload,'$._studio_archived'),0)!=1","json_extract(payload,'$._studio_group_trashed_at') IS NULL"]
            if library['kind']=='personal' and not include_archived:clauses.append("i.state<>'archived'")
            with reading(path) as schema:
                tables={r[0] for r in schema.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            media_table='private_media_refs' if library['kind']=='personal' and 'private_media_refs' in tables else 'library_transfer_images' if 'library_transfer_images' in tables else None
            extra,bound=compile_filter(filters or {},postgres=False,personal=library['kind']=='personal',media_table=media_table,personal_ids=personal_ids);clauses.append(extra);params.extend(bound)
            if kind:clauses.append("coalesce(json_extract(i.payload,'$._studio_kind'),i.category)=?");params.append(kind)
            if library['kind']=='personal' and words(query):
                clauses.append('id IN (SELECT rowid FROM items_fts WHERE items_fts MATCH ?)')
                params.append(' AND '.join('"'+t.replace('"','""')+'"*' for t in words(query)[:20]))
            else:
                for term in words(query)[:20]:clauses.append('instr(azella_fold(title || char(32) || payload),?)>0');params.append(term)
            if year:clauses.append("CAST(json_extract(payload,'$.year') AS TEXT)=?");params.append(str(year))
            if tag:clauses.append("instr(azella_fold(COALESCE(json_extract(payload,'$.tags'),'')),?)>0");params.append(fold(tag))
            if source:clauses.append("instr(azella_fold(COALESCE(json_extract(payload,'$.source'),json_extract(payload,'$.sources'),'')),?)>0");params.append(fold(source))
            if record_ids is not None:clauses.append('i.id IN ('+','.join('?' for _ in record_ids)+')');params.extend(record_ids)
            where=' AND '.join(clauses)
            with reading(path) as db:
                db.create_function('azella_fold',1,fold,deterministic=True)
                total+=db.execute('SELECT count(*) FROM items i WHERE '+where,params).fetchone()[0]
                ordering='title COLLATE BINARY,id' if sort=='title' else 'created_at DESC,id DESC'
                if order:ordering=sql_order(order,False)
                if record_ids is not None:ordering='CASE i.id '+ ' '.join('WHEN '+str(ident)+' THEN '+str(index) for index,ident in enumerate(record_ids))+' END'
                rows=[dict(r) for r in db.execute("SELECT i.id,coalesce(json_extract(i.payload,'$._studio_kind'),i.category) AS category,i.title,i.payload,i.created_at FROM items i WHERE "+where+' ORDER BY '+ordering+' LIMIT ?',(*params,wanted))]
            for row in rows:
                row['payload']=json.loads(row['payload']);row['description']=row['payload'].get('description','')
        for row in rows:
            created=row.get('created_at',0)
            try:created=float(created)
            except (TypeError,ValueError):
                from datetime import datetime,timezone
                try:created=datetime.fromisoformat(str(created)).replace(tzinfo=timezone.utc).timestamp()
                except ValueError:created=0
            # Only user-facing preview fields are returned; no raw sync provenance.
            year_value=str(row.get('payload',{}).get('year',''));year_value=int(year_value) if year_value.isascii() and year_value.isdecimal() and 1<=len(year_value)<=4 else 0
            candidates.append({'year':year_value,'id':row['id'],'title':row['title'],'category':row['category'],'description':str(row.get('description',''))[:500],'library':public_selector(library),'_created':created})
        candidates=heapq.nsmallest(wanted,candidates,key=key)
    page=heapq.nsmallest(wanted,candidates,key=key)[offset:]
    for row in page:
        row.pop('_created',None)
        if not order:row.pop('year',None)
    return {'rows':page,'total':total,'offset':offset,'limit':limit,'has_more':offset+limit<total,'sort':sort}
