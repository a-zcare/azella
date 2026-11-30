"""One grid validator and the existing reviewed atomic batch mechanism."""
import copy
from azella.studio.content_tools import snapshot,save_plan,changes
from azella.studio.domain import validate_item,TYPES


def row_action(db,row):
    if not isinstance(row,dict) or type(row.get('id')) is not int or row['id']<=0:raise ValueError('Положительный ID строки обязателен')
    ident=row['id'];before=snapshot(db,ident);after=copy.deepcopy(before)
    if type(row.get('revision')) is not int or before['revision']!=row['revision']:raise ValueError('Карточка #'+str(ident)+' изменилась. Обнови таблицу.')
    fields=row.get('fields',{})
    kind=fields.get('kind',before['kind']) if isinstance(fields,dict) else before['kind']
    allowed=set(TYPES.get(kind,[]))|{'title','description','tags','kind','year','author','genres','status','tips','url','content','city','best_time','free','price','price_url','map_url'}
    if not isinstance(fields,dict) or set(fields)-allowed:raise ValueError('Недопустимые столбцы')
    for key,value in fields.items():
        if key not in ('title','description','tags','kind','status'):after['attributes'][key]=value
        elif key=='status':
            if value not in ('draft','needs_info','reviewed','ready'):raise ValueError('Неизвестный статус')
            after['editorial_state']=value
        else:after[key]=value
    validate_item(after)
    return dict(before=before,after=after)


def rows(data):
    value=data.get('rows') if isinstance(data,dict) else None
    if not isinstance(value,list) or not 1<=len(value)<=100:raise ValueError('От 1 до 100 изменённых строк')
    return value


def validate(repo,actor,data):
    results=[];seen=set()
    with repo.connection() as db:
        db.execute('SET TRANSACTION READ ONLY')
        for position,row in enumerate(rows(data)):
            ident=row.get('id') if isinstance(row,dict) else None
            try:
                if type(ident) is not int:raise ValueError('Положительный ID строки обязателен')
                if ident in seen:raise ValueError('Повтор строки в пакете')
                seen.add(ident);action=row_action(db,row)
                hints=[]
                if any(action['before'].get(k)!=action['after'].get(k) for k in ('title','kind','attributes')):
                    hints=[dict(id=h['id'],score=h.get('score'),reasons=h.get('reasons',[])) for h in repo.matching_items(action['after']) if h['id']!=ident][:20]
                results.append(dict(position=position,id=ident,valid=True,errors=[],duplicate_candidates=hints))
            except (ValueError,TypeError,KeyError,OverflowError) as exc:
                results.append(dict(position=position,id=ident,valid=False,errors=[str(exc)[:300]]))
    return dict(valid=all(r['valid'] for r in results),rows=results,atomic=True,applied=False)


def preview(repo,actor,data):
    actions=[];seen=set()
    with repo.connection() as db:
        for row in rows(data):
            action=row_action(db,row);ident=row['id']
            if ident in seen:raise ValueError('Повтор строки в пакете')
            seen.add(ident)
            if changes(action['before'],action['after']):actions.append(action)
        return save_plan(repo,db,actor,'grid',actions)
