"""Versioned templates, atomic batch previews, history and conservative metadata proposals."""
import copy
from datetime import datetime, timezone, timedelta
import json
import re
import secrets

from azella.studio.domain import TYPES, normalized, strings, text, validate_item
from azella.studio.quality import LABELS, TEMPLATES, empty, inspect_item

STATES = ('draft', 'needs_info', 'reviewed', 'ready')
BASE_FIELDS = ('title', 'description', 'tags', 'sources', 'media')
MAX_BATCH = 500


def default_template(kind, fields=()):
    simple = {
        'anime':['title','description','tags','year','genres','sources','media'],
        'article':['title','description','tags','content','url','media'],
        'book':['title','description','tags','author','year','genres','media'],
        'movie':['title','description','tags','year','genres','sources','media'],
        'series':['title','description','tags','year','genres','sources','media'],
        'place':['title','tags','country','best_time','free','price','price_url','map_url','media'],
        'recipe':['title','ingredients','steps','tips','tags','media'],
    }
    names = simple.get(kind,list(dict.fromkeys(['title','description','tags','sources'] + list(fields))))
    required = {'title'} | {'recipe':{'ingredients','steps'},'book':{'author'},'movie':{'year'},'series':{'year'},'anime':{'year'}}.get(kind,set())
    return dict(fields=[dict(key=k,label=LABELS.get(k, 'Название' if k=='title' else k),required=k in required) for k in names], post_template='')


def validate_template(raw):
    fields = raw.get('fields')
    if not isinstance(fields,list) or not 1 <= len(fields) <= 60: raise ValueError('Шаблон: от 1 до 60 полей')
    seen = set(); result = []
    for field in fields:
        key = field.get('key','')
        if not isinstance(key,str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}',key) or key in seen: raise ValueError('Имена полей: уникальные латинские буквы, цифры и подчёркивания')
        if type(field.get('required')) is not bool: raise ValueError('Обязательность поля: да или нет')
        seen.add(key); result.append(dict(key=key,label=text(field.get('label'),100),required=field['required']))
    if 'title' not in seen: raise ValueError('Шаблону нужно поле title')
    for field in result:
        if field['key']=='title': field['required']=True
    template = raw.get('post_template','')
    if not isinstance(template,str) or len(template)>3000: raise ValueError('Шаблон публикации: до 3000 символов')
    # Plain text substitution only. No code, expressions, HTML or remote resource loading.
    tokens = re.findall(r'{{(.*?)}}',template)
    if any(t not in seen | {'kind'} for t in tokens): raise ValueError('В публикации можно использовать только {{имя_поля}} из шаблона и {{kind}}')
    if '{{' in re.sub(r'{{[a-z][a-z0-9_]*}}','',template): raise ValueError('Неверный заполнитель шаблона')
    return dict(fields=result,post_template=template)


def template_for(db, kind):
    row=db.execute('SELECT * FROM studio_templates WHERE kind=%s',(kind,)).fetchone()
    if row:return row
    type_=db.execute('SELECT fields FROM studio_types WHERE name=%s',(kind,)).fetchone()
    if not type_:raise ValueError('Неизвестный тип')
    return dict(kind=kind,definition=default_template(kind,type_['fields']),revision=0)


def templates(repo):
    with repo.connection() as db:
        return [template_for(db,r['name']) for r in db.execute('SELECT name FROM studio_types ORDER BY name').fetchall()]


def save_template(repo,kind,raw,revision,actor):
    definition=validate_template(raw)
    with repo.connection() as db:
        db.execute('SELECT pg_advisory_xact_lock(1891700141)')
        current=template_for(db,kind)
        if current['revision']!=int(revision):raise ValueError('Шаблон изменён. Открой его заново.')
        # Keep existing form fields as well: hiding a field does not destroy its saved values.
        fields=[f['key'] for f in definition['fields'] if f['key'] not in BASE_FIELDS]
        existing=db.execute('SELECT fields FROM studio_types WHERE name=%s',(kind,)).fetchone()['fields']
        db.execute('UPDATE studio_types SET fields=%s::jsonb WHERE name=%s',(json.dumps(list(dict.fromkeys(fields+existing))),kind))
        db.execute('INSERT INTO studio_templates(kind,definition) VALUES(%s,%s::jsonb) ON CONFLICT(kind) DO UPDATE SET definition=excluded.definition,revision=studio_templates.revision+1,updated_at=now()', (kind,json.dumps(definition)))
        # A changed checklist invalidates prior manual readiness, while retaining full versions.
        db.execute("SELECT id FROM studio_items WHERE kind=%s AND editorial_state IN ('reviewed','ready') ORDER BY id FOR UPDATE",(kind,)).fetchall()
        db.execute("""INSERT INTO studio_item_versions(item_id,revision,snapshot,user_id)
            SELECT i.id,i.revision,to_jsonb(i)||jsonb_build_object(
                'tags',coalesce((SELECT jsonb_agg(t.name ORDER BY t.name) FROM studio_tags t JOIN studio_item_tags it ON it.tag_id=t.id WHERE it.item_id=i.id),'[]'::jsonb),
                'category_ids',coalesce((SELECT jsonb_agg(category_id ORDER BY category_id) FROM studio_item_categories WHERE item_id=i.id),'[]'::jsonb)),%s
            FROM studio_items i WHERE i.kind=%s AND i.editorial_state IN ('reviewed','ready')""",(actor,kind))
        db.execute("UPDATE studio_items SET editorial_state='draft',revision=revision+1,updated_at=now() WHERE kind=%s AND editorial_state IN ('reviewed','ready')",(kind,))
        repo.audit(db,actor,'template_updated',{'kind':kind,'previous':current['definition'],'revision':current['revision']+1})
    return definition


def field_value(item,key):
    if key=='media':return True if item.get('has_image') else None
    return item.get(key) if key in BASE_FIELDS else item.get('attributes',{}).get(key)


def readiness(item,definition):
    return [f['label'] for f in definition['fields'] if f['required'] and empty(field_value(item,f['key']))]


def render_template(item,template):
    def replace(match):
        value=field_value(item,match.group(1)) if match.group(1)!='kind' else item['kind']
        if empty(value):return 'Не указано'
        if isinstance(value,list):return ', '.join(str(v) if not isinstance(v,dict) else json.dumps(v,ensure_ascii=False) for v in value)
        if isinstance(value,dict):return json.dumps(value,ensure_ascii=False)
        return str(value)
    return re.sub(r'{{([a-z][a-z0-9_]*)}}',replace,template)


def snapshot(db,ident,*,lock=False,reviewed_only=False):
    row=db.execute('SELECT * FROM studio_items WHERE id=%s AND trashed_at IS NULL'+(" AND NOT archived AND lifecycle IN ('approved','published')" if reviewed_only else '')+(' FOR UPDATE' if lock else ''),(int(ident),)).fetchone()
    if not row:raise ValueError('Карточка не найдена')
    row['tags']=[r['name'] for r in db.execute('SELECT t.name FROM studio_tags t JOIN studio_item_tags it ON it.tag_id=t.id WHERE it.item_id=%s ORDER BY t.name',(ident,))]
    row['category_ids']=[r['category_id'] for r in db.execute('SELECT category_id FROM studio_item_categories WHERE item_id=%s ORDER BY category_id',(ident,))]
    row['has_image']=bool(db.execute("SELECT 1 FROM studio_media WHERE id IN (SELECT media_id FROM studio_item_media WHERE item_id=%s) AND mime LIKE 'image/%%' LIMIT 1",(ident,)).fetchone())
    return row


def write_snapshot(repo,db,original,candidate,actor,*,exact_state=False):
    candidate=dict(candidate,attributes=dict(candidate.get('attributes',{})))
    if original.get('attributes',{}).get('_entry_key'):
        candidate['attributes']['_entry_key']=original['attributes']['_entry_key']
    value=validate_item(candidate)
    if db.execute('SELECT 1 FROM studio_items WHERE identity=%s AND id<>%s',(value['identity'],original['id'])).fetchone():
        from azella.studio.domain import separate_entry
        value=separate_entry(value)
    state=candidate.get('editorial_state','draft')
    if state not in STATES:raise ValueError('Неизвестный статус карточки')
    if not exact_state and original.get('editorial_state') in ('reviewed','ready'):
        state='needs_info' if readiness(candidate,template_for(db,value['kind'])['definition']) else 'draft'
    if state in ('reviewed','ready'):
        missing=readiness(candidate,template_for(db,value['kind'])['definition'])
        errors=[i for i in inspect_item(candidate) if i['severity']=='error']
        if missing or errors:raise ValueError('Перед проверкой готовности исправь: '+', '.join(missing+[e['message'] for e in errors])[:240])
    categories=candidate.get('category_ids',original.get('category_ids',[]))
    if not isinstance(categories,list) or len(categories)>100:raise ValueError('До 100 категорий на карточку')
    db.execute('INSERT INTO studio_item_versions(item_id,revision,snapshot,user_id) VALUES(%s,%s,%s::jsonb,%s)',(original['id'],original['revision'],json.dumps(original,default=str),actor))
    db.execute('''UPDATE studio_items SET kind=%s,title=%s,description=%s,attributes=%s::jsonb,sources=%s::jsonb,
        identity=%s,archived=%s,editorial_state=%s,revision=revision+1,updated_at=now() WHERE id=%s''',
        (value['kind'],value['title'],value['description'],json.dumps(value['attributes']),json.dumps(value['sources']),value['identity'],bool(candidate.get('archived',original['archived'])),state,original['id']))
    db.execute('DELETE FROM studio_item_tags WHERE item_id=%s',(original['id'],))
    for tag in value['tags']:
        tag_id=db.execute('INSERT INTO studio_tags(name) VALUES(%s) ON CONFLICT(name) DO UPDATE SET name=excluded.name RETURNING id',(tag,)).fetchone()['id']
        db.execute('INSERT INTO studio_item_tags VALUES(%s,%s)',(original['id'],tag_id))
    db.execute('DELETE FROM studio_item_categories WHERE item_id=%s',(original['id'],))
    for category in set(map(int,categories)):db.execute('INSERT INTO studio_item_categories VALUES(%s,%s)',(original['id'],category))
    repo.audit(db,actor,'item_updated',{'id':original['id'],'revision':original['revision']+1,'state':state})


def changes(before,after):
    result=[]
    for key in ('title','description','tags','sources','archived','editorial_state','category_ids'):
        if before.get(key)!=after.get(key):result.append(dict(field=key,before=before.get(key),after=after.get(key)))
    for key in sorted(set(before.get('attributes',{}))|set(after.get('attributes',{}))):
        if before.get('attributes',{}).get(key)!=after.get('attributes',{}).get(key):result.append(dict(field='attributes.'+key,before=before.get('attributes',{}).get(key),after=after.get('attributes',{}).get(key)))
    return result


def selected(raw):
    if not isinstance(raw,list) or not 1<=len(raw)<=MAX_BATCH:raise ValueError('Выбери от 1 до 500 карточек')
    result={int(r['id']):int(r['revision']) for r in raw}
    if len(result)!=len(raw):raise ValueError('Карточки в выборе не должны повторяться')
    return result


def save_plan(repo,db,actor,operation,actions):
    if not actions:raise ValueError('Нет изменений для применения')
    token=secrets.token_urlsafe(24)
    db.execute('INSERT INTO studio_batches(id,user_id,operation,actions) VALUES(%s,%s,%s,%s::jsonb)',(token,actor,operation,json.dumps(actions,default=str)))
    return plan_report(repo,actor,token,db=db)


def plan_report(repo,actor,token,offset=0,*,db=None):
    if db is None:
        with repo.connection() as connection:return plan_report(repo,actor,token,offset,db=connection)
    offset=max(0,int(offset));limit=25
    plan=db.execute('SELECT id,user_id,status,created_at,jsonb_array_length(actions) AS count FROM studio_batches WHERE id=%s AND user_id=%s',(token,actor)).fetchone()
    if not plan:raise ValueError('Предпросмотр недоступен')
    rows=db.execute("""SELECT a.value FROM studio_batches b,
        LATERAL jsonb_array_elements(b.actions) WITH ORDINALITY a(value,n)
        WHERE b.id=%s AND a.n>%s AND a.n<=%s ORDER BY a.n""",(token,offset,offset+limit)).fetchall()
    return dict(id=token,count=plan['count'],offset=offset,limit=limit,
                rows=[dict(id=r['value']['before']['id'],title=r['value']['before']['title'],changes=changes(r['value']['before'],r['value']['after'])) for r in rows])


def preview_bulk(repo,actor,data):
    selection=selected(data.get('items'));operation=data.get('operation')
    if operation not in ('tags','category','attribute','state','archive','unarchive'):raise ValueError('Неизвестная массовая операция')
    with repo.connection() as db:
        actions=[]
        for ident,revision in sorted(selection.items()):
            before=snapshot(db,ident);after=copy.deepcopy(before)
            if before['revision']!=revision:raise ValueError('Выбор устарел. Обнови библиотеку.')
            if operation=='tags':
                add=strings(data.get('add',[]));remove=set(strings(data.get('remove',[])))
                after['tags']=sorted((set(before['tags'])-remove)|set(add))
            elif operation=='category':
                category=int(data['category_id'])
                if not db.execute('SELECT 1 FROM studio_categories WHERE id=%s',(category,)).fetchone():raise ValueError('Категория не найдена')
                if data.get('mode') not in ('add','remove'):raise ValueError('Выбери добавление или удаление категории')
                after['category_ids']=sorted(set(before['category_ids'])|{category} if data['mode']=='add' else set(before['category_ids'])-{category})
            elif operation=='attribute':
                key=data.get('field','')
                if not isinstance(key,str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}',key):raise ValueError('Укажи имя характеристики латинскими буквами')
                mode=data.get('mode')
                if mode not in ('fill','replace','remove'):raise ValueError('Неизвестный режим изменения характеристики')
                if mode=='remove':after['attributes'].pop(key,None)
                elif mode=='replace' or empty(after['attributes'].get(key)):
                    after['attributes'][key]=data.get('value')
                validate_item(after)
                errors=[i['message'] for i in inspect_item(after) if i['severity']=='error']
                if errors:raise ValueError(before['title']+': '+', '.join(errors)[:220])
            elif operation=='state':
                state=data.get('state')
                if state not in STATES:raise ValueError('Неизвестный статус')
                after['editorial_state']=state
                if state in ('reviewed','ready'):
                    missing=readiness(after,template_for(db,before['kind'])['definition'])
                    if missing:raise ValueError(before['title']+': не заполнено '+', '.join(missing))
            else:after['archived']=operation=='archive'
            if operation!='state' and before['editorial_state'] in ('ready','reviewed') and changes(before,after):after['editorial_state']='draft'
            if changes(before,after):actions.append(dict(before=before,after=after))
        return save_plan(repo,db,actor,operation,actions)


def apply_plan(repo,actor,token,*,admin=False):
    with repo.connection() as db:
        plan=db.execute('SELECT * FROM studio_batches WHERE id=%s FOR UPDATE',(token,)).fetchone()
        if not plan or (plan['user_id']!=actor and not admin):raise ValueError('Предпросмотр недоступен')
        if plan['status']!='preview' or datetime.now(timezone.utc)-plan['created_at']>timedelta(hours=24):raise ValueError('Предпросмотр уже применён или истёк. Подготовь новый.')
        # All rows lock in ID order; a single stale item aborts the whole transaction.
        if plan['operation'].startswith('enrichment:'):
            job=db.execute("SELECT * FROM studio_enrichment_jobs WHERE id=%s FOR UPDATE",(int(plan['operation'].split(':')[1]),)).fetchone()
            if not job or job['status']!='proposed':raise ValueError('Предложение уже обработано или отклонено')
        originals={a['before']['id']:snapshot(db,a['before']['id'],lock=True) for a in sorted(plan['actions'],key=lambda a:a['before']['id'])}
        if plan.get('context',{}).get('type')=='duplicate_links':
            from azella.studio.duplicate_links import validate as validate_links
            validate_links(db,actor,plan['context'])
        for action in plan['actions']:
            original=originals[action['before']['id']]
            if original['revision']!=action['before']['revision'] or original['category_ids']!=action['before']['category_ids']:raise ValueError('Карточка изменилась после предпросмотра. Подготовь изменения заново.')
            # Media affects ready-state requirements, so use its current availability.
            after=dict(action['after'],has_image=original['has_image'])
            write_snapshot(repo,db,original,after,actor,exact_state=True)
        if plan.get('context',{}).get('type')=='duplicate_links':
            from azella.studio.duplicate_links import apply as apply_links
            apply_links(db,plan['context'])
        db.execute("UPDATE studio_batches SET status='applied',applied_at=now() WHERE id=%s",(token,))
        if plan['operation'].startswith('enrichment:'):
            db.execute("UPDATE studio_enrichment_jobs SET status='applied',updated_at=now() WHERE id=%s",(int(plan['operation'].split(':')[1]),))
        if plan['operation'].startswith('undo:'):
            db.execute("UPDATE studio_batches SET status='undone' WHERE id=%s AND status='applied'",(plan['operation'][5:],))
        repo.audit(db,actor,'batch_applied',{'id':token,'count':len(plan['actions'])})
        return dict(count=len(plan['actions']))


def undo_preview(repo,actor,token,*,admin=False):
    with repo.connection() as db:
        plan=db.execute('SELECT * FROM studio_batches WHERE id=%s',(token,)).fetchone()
        if not plan or(plan['user_id']!=actor and not admin) or plan['status']!='applied':raise ValueError('Операция недоступна для отмены')
        actions=[]
        for action in plan['actions']:
            before=snapshot(db,action['before']['id'])
            if before['revision']!=action['before']['revision']+1:raise ValueError('После операции карточка менялась. Используй её историю для выборочного восстановления.')
            after=copy.deepcopy(action['before']);after['has_image']=before['has_image']
            actions.append(dict(before=before,after=after))
        result=save_plan(repo,db,actor,'undo:'+token,actions)
        if plan.get('context',{}).get('type')=='duplicate_links':
            context=dict(plan['context'],before=plan['context']['after'],after=plan['context']['before'])
            db.execute('UPDATE studio_batches SET context=%s::jsonb WHERE id=%s',(json.dumps(context),result['id']))
        return result


def history(repo,ident):
    return repo.query('SELECT id,revision,created_at,user_id,snapshot FROM studio_item_versions WHERE item_id=%s ORDER BY revision DESC LIMIT 100',(int(ident),))


def restore_preview(repo,actor,ident,version,revision):
    with repo.connection() as db:
        before=snapshot(db,ident)
        if before['revision']!=int(revision):raise ValueError('Карточка изменилась. Открой заново.')
        row=db.execute('SELECT snapshot FROM studio_item_versions WHERE id=%s AND item_id=%s',(int(version),int(ident))).fetchone()
        if not row:raise ValueError('Версия не найдена')
        after=before|row['snapshot'];after['id']=before['id'];after['has_image']=before['has_image'];after['editorial_state']='draft'
        return save_plan(repo,db,actor,'restore',[dict(before=before,after=after)])


def batches(repo,actor,admin=False):
    return repo.query("SELECT id,user_id,operation,status,created_at,applied_at,jsonb_array_length(actions) AS count FROM studio_batches WHERE user_id=%s ORDER BY created_at DESC LIMIT 30",(actor,))


def queue_enrichment(repo,actor,data):
    if data.get('consent') is not True:raise ValueError('Подтверди передачу названия и метаданных подключённым источникам')
    selection=selected(data.get('items'))
    provider=data.get('provider');purpose=data.get('purpose','metadata')
    if provider not in (None,'auto') or purpose not in ('metadata','images'):raise ValueError('Invalid enrichment mode')
    with repo.connection() as db:
        count=0;unsupported=0
        for ident,revision in sorted(selection.items()):
            item=snapshot(db,ident)
            if item['revision']!=revision:raise ValueError('Выбор устарел. Обнови библиотеку.')
            legacy=provider is None
            unsupported_legacy=legacy and (item['kind'] not in ('movie','series','anime','book','place') or (item['kind']=='book' and not item['attributes'].get('author')))
            unsupported_auto=not legacy and (item['kind'] not in ('movie','series','anime','book','place','recipe','article') or (item['kind'] in ('recipe','article','place') and not (item['attributes'].get('url') or item['sources'])))
            if unsupported_legacy or unsupported_auto:
                unsupported+=1;continue
            count+=bool(db.execute('INSERT INTO studio_enrichment_jobs(user_id,item_id,revision,provider,purpose) VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id',(actor,ident,revision,provider,purpose)).fetchone())
        repo.audit(db,actor,'enrichment_queued',{'count':count,'unsupported':unsupported})
        return dict(queued=count,unsupported=unsupported)


def proposals(repo,actor,offset=0):
    offset=max(0,int(offset))
    with repo.connection() as db:
        counts=db.execute('SELECT status,count(*) AS count FROM studio_enrichment_jobs WHERE user_id=%s GROUP BY status',(actor,)).fetchall()
        rows=db.execute('SELECT j.*,i.title,i.revision!=j.revision AS stale FROM studio_enrichment_jobs j JOIN studio_items i ON i.id=j.item_id WHERE j.user_id=%s ORDER BY j.id DESC LIMIT 30 OFFSET %s',(actor,offset)).fetchall()
        return dict(counts=counts,rows=rows,offset=offset)


def proposal_preview(repo,actor,ident,fields=None):
    with repo.connection() as db:
        row=db.execute("SELECT * FROM studio_enrichment_jobs WHERE id=%s AND user_id=%s AND status='proposed'",(int(ident),actor)).fetchone()
        if not row:raise ValueError('Предложение недоступно')
        before=snapshot(db,row['item_id'])
        if before['revision']!=row['revision']:raise ValueError('Карточка изменилась. Запроси дополнение заново.')
        available={change['field'] for change in row['changes'] if change['field']!='sources'}
        if fields is None:fields=list(available)
        if not isinstance(fields,list) or not fields or any(not isinstance(f,str) for f in fields) or not set(fields)<=available:raise ValueError('Выбери хотя бы одно предложенное поле')
        after=copy.deepcopy(before)
        for field in fields:
            if field=='description':after['description']=row['candidate']['description']
            elif field.startswith('attributes.'):
                key=field[len('attributes.'):];after['attributes'][key]=row['candidate']['attributes'][key]
        # Provenance cannot be dropped while accepting source facts.
        after['sources']=row['candidate']['sources'];after['editorial_state']='draft'
        return save_plan(repo,db,actor,'enrichment:'+str(row['id']),[dict(before=before,after=after)])


def fill_missing(before,candidate):
    after=copy.deepcopy(before)
    if empty(before.get('description')) and not empty(candidate.get('description')):after['description']=candidate['description']
    for key,value in candidate.get('attributes',{}).items():
        if not key.startswith('_') and empty(before.get('attributes',{}).get(key)) and not empty(value):after['attributes'][key]=value
    # Existing values/title are never replaced. New factual sources travel with additions.
    if changes(before,after):
        for source in candidate.get('sources',[]):
            if source not in after['sources']:after['sources'].append(source)
    validate_item(after)
    return after


def compare_duplicates(repo,first,second):
    if int(first)==int(second):raise ValueError('Выбери две разные карточки')
    with repo.connection() as db:
        a,b=snapshot(db,first),snapshot(db,second)
        if a['kind']!=b['kind']:raise ValueError('Для сверки нужны карточки одного типа')
        return dict(first=a,second=b,differences=changes(a,b))


def duplicate_preview(repo,actor,data):
    """Non-destructive reconciliation: retain both IDs, personal references and media."""
    with repo.connection() as db:
        first=snapshot(db,int(data['first']));second=snapshot(db,int(data['second']))
        if first['id']==second['id'] or first['kind']!=second['kind']:raise ValueError('Выбери разные карточки одного типа')
        if first['revision']!=int(data['first_revision']) or second['revision']!=int(data['second_revision']):raise ValueError('Карточки изменились. Повтори сверку.')
        after=fill_missing(first,second)
        after['tags']=sorted(set(first['tags'])|set(second['tags']))
        after['category_ids']=sorted(set(first['category_ids'])|set(second['category_ids']))
        after['editorial_state']='draft'
        archived=copy.deepcopy(second);archived['archived']=True;archived['editorial_state']='draft'
        from azella.studio.duplicate_links import prepare
        context=prepare(db,actor,first['id'],second['id'])
        actions=[dict(before=first,after=after),dict(before=second,after=archived)]
        result=save_plan(repo,db,actor,'duplicate_review',actions)
        db.execute('UPDATE studio_batches SET context=%s::jsonb WHERE id=%s',(json.dumps(context),result['id']))
        result['notices']=['Изображения и ссылки коллекций сохраняются; личные заметки остаются у исходных ID. Обе записи остаются в истории.']
        return result
