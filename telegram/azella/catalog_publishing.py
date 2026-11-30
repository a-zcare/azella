"""One PostgreSQL catalog outbox consumed by Studio and the bot.

The operator configures a single destination, pinned to the Studio database.
Telegram has no idempotency key: ambiguous *new* sends require human evidence.
Known-message edits are safe to resume. Every acknowledged step is durable.
"""
import asyncio
from datetime import datetime,timezone,timedelta
import hashlib
import html
import json
import os
import secrets
from pathlib import Path
from types import SimpleNamespace

from azella.group_destinations import supergroup_id
from azella.studio.publications import Retryable,Rejected,Uncertain,media_bytes

LOCK=1891700220
CONFIRMATION='PUBLISH'


def configured_destination():
    return supergroup_id('AZELLA_CATALOG_CHAT_ID')


def destination(value):
    if type(value) is not int or value >= 0 or value != configured_destination():raise PermissionError('Only the designated Azella group is allowed')
    return value


def log(db,job,actor,action,details=None):
    db.execute('INSERT INTO studio_catalog_publish_log(job_id,actor_id,action,details) VALUES(%s,%s,%s,%s::jsonb)',(job,actor,action,json.dumps(details or {})))


def actor_allowed(repo,actor,*,configure=False):
    target = configured_destination()
    if not target or not repo.query('SELECT 1 FROM studio_catalog_publish_settings WHERE destination=%s', (target,)):
        return False
    from azella.studio.accounts import allows
    rows=repo.query('SELECT * FROM studio_users WHERE id=%s AND enabled',(actor,))
    if not rows or not allows(rows[0],'publish') or configure and rows[0]['role']!='admin':return False
    from azella.studio.operations import user_work_allowed
    return user_work_allowed(repo,actor,'publishing',configured_destination())


def require_actor(repo,actor,*,configure=False):
    if not actor_allowed(repo,actor,configure=configure):raise PermissionError('Current publishing permission required')


def _topic_id(value):
    # Legacy SQLite files may contain arbitrary text despite INTEGER affinity.
    # Never coerce floats/bools or accept general-chat/overflow identifiers.
    if type(value) is int:return value if 0<value<2147483648 else None
    if isinstance(value,str) and value.strip().isascii() and value.strip().isdigit():
        value=value.strip()
        if len(value)<=10:
            number=int(value)
            return number if 0<number<2147483648 else None
    return None


def topic(category,configured=None):
    if configured is not None:return _topic_id(configured)
    path=Path(os.getenv('DATABASE_PATH','data/azella.sqlite3'))
    if path.is_file():
        from azella_core.catalog_storage import reading
        with reading(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='topic_bindings'").fetchone():
                row=db.execute('SELECT thread_id FROM topic_bindings WHERE category=?',(category,)).fetchone()
                if row:return _topic_id(row[0])
    return None  # Missing or invalid explicit binding is a publication blocker.


def status(repo,actor,offset=0):
    require_actor(repo,actor)
    offset=max(0,min(100000,int(offset)))
    settings=repo.query('SELECT * FROM studio_catalog_publish_settings')[0]
    policies=repo.query('SELECT t.name AS category,coalesce(p.auto_enabled,false) AS auto_enabled,p.topic_id FROM studio_types t LEFT JOIN studio_catalog_publish_policy p ON p.category=t.name ORDER BY t.name')
    for policy in policies:policy['effective_topic']=topic(policy['category'],policy['topic_id'])
    return dict(destination=configured_destination(),settings=settings,policies=policies,
        counts=repo.query('SELECT status,count(*) AS count FROM studio_catalog_outbox GROUP BY status'),
        rows=repo.query('SELECT q.id,q.item_id,q.revision,q.actor_id,q.status,q.origin,q.attempts,q.next_at,q.created_at,q.updated_at,q.error,i.title,i.kind FROM studio_catalog_outbox q JOIN studio_items i ON i.id=q.item_id ORDER BY q.id DESC LIMIT 50 OFFSET %s',(offset,)),
        publications=repo.query("SELECT item_id,topic_id,revision,updated_at,(SELECT coalesce(jsonb_agg(jsonb_build_object('message_id',m->'message_id','kind',m->'kind','active',m->'active')),'[]'::jsonb) FROM jsonb_array_elements(messages) m) AS messages FROM studio_catalog_publications ORDER BY updated_at DESC LIMIT 50"),
        logs=repo.query('SELECT * FROM studio_catalog_publish_log ORDER BY id DESC LIMIT 100'),
        errors=repo.query("SELECT status,coalesce(error,'unspecified') AS error,count(*) AS count,min(id) AS first_job,max(id) AS last_job FROM studio_catalog_outbox WHERE status IN ('failed','uncertain','queued') GROUP BY status,error ORDER BY count(*) DESC"),offset=offset,
        worker_enabled=os.getenv('STUDIO_PUBLISHING_ENABLED','false')=='true')


def configure(repo,actor,data):
    require_actor(repo,actor,configure=True)
    if set(data)-{'policies','enabled','paused','interval_seconds','confirmation'}:raise ValueError('Unknown publishing setting')
    if data.get('confirmation')!=CONFIRMATION:raise ValueError('Explicit PUBLISH confirmation required')
    with repo.connection() as db:
        if 'enabled' in data or 'paused' in data:
            for key in ('enabled','paused'):
                if key in data:
                    if type(data[key]) is not bool:raise ValueError('Boolean setting required')
                    db.execute('UPDATE studio_catalog_publish_settings SET '+key+'=%s',(data[key],))
        if 'interval_seconds' in data:
            value=data['interval_seconds']
            if type(value) is not int or not 2<=value<=60:raise ValueError('Interval: 2–60 seconds')
            db.execute('UPDATE studio_catalog_publish_settings SET interval_seconds=%s',(value,))
        policies=data.get('policies',[])
        if not isinstance(policies,list) or len(policies)>200:raise ValueError('At most 200 category policies')
        for row in policies:
            if not isinstance(row,dict) or set(row)-{'category','auto_enabled','topic_id','caption_policy'}:raise ValueError('Invalid category policy')
            category=row['category'];enabled=row['auto_enabled'];mapping=row.get('topic_id')
            if type(enabled) is not bool or mapping is not None and (type(mapping) is not int or not 0<mapping<2147483648):raise ValueError('Invalid topic or toggle')
            if not db.execute('SELECT 1 FROM studio_types WHERE name=%s',(category,)).fetchone():raise ValueError('Unknown category')
            if enabled and topic(category,mapping) is None:raise ValueError('Configure a topic before enabling this category')
            db.execute('INSERT INTO studio_catalog_publish_policy(category,auto_enabled,topic_id) VALUES(%s,%s,%s) ON CONFLICT(category) DO UPDATE SET auto_enabled=excluded.auto_enabled,topic_id=excluded.topic_id',(category,enabled,mapping))
            if 'caption_policy' in row:
                policy=row['caption_policy']
                allowed={'required','fields','category_tag'}
                if not isinstance(policy,dict) or set(policy)-allowed:raise ValueError('Invalid caption policy')
                for name in ('required','fields'):
                    if name in policy and (not isinstance(policy[name],list) or len(policy[name])>12 or any(not isinstance(f,str) or f.startswith('_') or f in {'source_text','category','normalization_version','ingredients_source_text'} or f.endswith(('_id','_known')) for f in policy[name])):raise ValueError('Explicit public fields required')
                if 'category_tag' in policy and (not isinstance(policy['category_tag'],str) or len(policy['category_tag'])>64):raise ValueError('Invalid category hashtag')
                db.execute('UPDATE studio_catalog_publish_policy SET caption_policy=%s::jsonb WHERE category=%s',(json.dumps(policy),category))
        log(db,None,actor,'configuration',{'fields':list(data)})
        repo.audit(db,actor,'catalog_publishing.configuration',{'fields':list(data)})
    return {'ok':True}


def preview(repo,actor,mode='new',*,category=None,item_id=None,ids=None,categories=None,collection_id=None,scheduled_at=None):
    require_actor(repo,actor)
    if mode not in ('new','all','test','edit'):raise ValueError('Mode: new, all or test')
    clauses=["i.trashed_at IS NULL","NOT i.archived","i.lifecycle IN ('approved','published')","i.review_revision=i.revision"]
    params=[]
    if category:clauses.append('i.kind=%s');params.append(category)
    if ids is not None:
        if not isinstance(ids,list) or not 1<=len(ids)<=500 or any(type(v) is not int or v<=0 for v in ids):raise ValueError('Select 1..500 positive record IDs')
        clauses.append('i.id=ANY(%s)');params.append(list(dict.fromkeys(ids)))
    if categories is not None:
        if not isinstance(categories,list) or not 1<=len(categories)<=100 or any(not isinstance(v,str) for v in categories):raise ValueError('Select categories')
        clauses.append('i.kind=ANY(%s)');params.append(categories)
    if collection_id is not None:
        if type(collection_id) is not int or not repo.query('SELECT 1 FROM studio_collections WHERE id=%s AND user_id=%s',(collection_id,actor)):raise PermissionError('Collection unavailable')
        clauses.append('EXISTS(SELECT 1 FROM studio_collection_items ci WHERE ci.item_id=i.id AND ci.collection_id=%s)');params.append(collection_id)
    when=None
    if scheduled_at:
        try:when=datetime.fromisoformat(scheduled_at.replace('Z','+00:00'))
        except (ValueError,AttributeError):raise ValueError('ISO scheduled time required') from None
        if when.tzinfo is None or not 0<(when-datetime.now(timezone.utc)).total_seconds()<=366*86400:raise ValueError('Schedule within one year with explicit timezone')
        when=when.astimezone(timezone.utc).isoformat()
    if item_id is not None:clauses.append('i.id=%s');params.append(int(item_id))
    if mode=='test' and item_id is None:raise ValueError('Test requires an approved item ID')
    if mode=='new':clauses.append('NOT EXISTS(SELECT 1 FROM studio_catalog_publications p WHERE p.item_id=i.id AND jsonb_array_length(p.messages)>0)')
    if mode!='edit':clauses.append('NOT EXISTS(SELECT 1 FROM studio_catalog_outbox q WHERE q.item_id=i.id AND q.revision=i.revision)')
    elif item_id is None:raise ValueError('Edit requires one selected record')
    with repo.connection() as db:
        rows=db.execute('SELECT i.id,i.revision,i.title,i.kind,p.topic_id FROM studio_items i LEFT JOIN studio_catalog_publish_policy p ON p.category=i.kind WHERE '+' AND '.join(clauses)+' ORDER BY i.id LIMIT 500',params).fetchall()
        for row in rows:
            row['topic_id']=topic(row['kind'],row['topic_id'])
            if row['topic_id'] is None:raise ValueError('Missing topic binding: '+row['kind'])
            ready=prepare(repo,dict(item_id=row['id'],revision=row['revision']))
            if mode=='edit' and not repo.query('SELECT 1 FROM studio_catalog_publications WHERE item_id=%s AND jsonb_array_length(messages)=1',(row['id'],)):raise ValueError('No single-photo publication to edit')
            row['scheduled_at']=when
            row['caption_fingerprint']=ready['caption']['fingerprint'];row['media_digest']=ready['media']['digest']
        token=secrets.token_urlsafe(24)
        db.execute("DELETE FROM studio_catalog_publish_previews WHERE expires_at<now()")
        db.execute('INSERT INTO studio_catalog_publish_previews(token,actor_id,rows,mode) VALUES(%s,%s,%s::jsonb,%s)',(token,actor,json.dumps(rows),mode))
    return dict(token=token,mode=mode,destination=configured_destination(),rows=rows,count=len(rows),limit=500,has_more=len(rows)==500)


def enqueue(repo,actor,token,confirmation):
    require_actor(repo,actor)
    if confirmation!=CONFIRMATION:raise ValueError('Explicit PUBLISH confirmation required')
    with repo.connection() as db:
        plan=db.execute('SELECT * FROM studio_catalog_publish_previews WHERE token=%s AND actor_id=%s AND expires_at>now() FOR UPDATE',(token,actor)).fetchone()
        if not plan:raise ValueError('Preview expired or unavailable')
        if plan['used']:return {'count':0,'already_applied':True}
        count=0
        for row in plan['rows']:
            current=db.execute("SELECT revision,kind,lifecycle,review_revision,archived,trashed_at FROM studio_items WHERE id=%s FOR SHARE",(row['id'],)).fetchone()
            if not current or current['revision']!=row['revision'] or current['kind']!=row['kind'] or current['review_revision']!=current['revision'] or current['lifecycle'] not in ('approved','published') or current['archived'] or current['trashed_at']:raise ValueError('Item changed after preview')
            prepared=prepare(repo,dict(item_id=row['id'],revision=row['revision']))
            if prepared['caption']['fingerprint']!=row.get('caption_fingerprint') or prepared['media']['digest']!=row.get('media_digest') or prepared['topic_id']!=row['topic_id']:raise ValueError('Publication preview changed')
            if plan['mode']=='edit':
                inserted=db.execute("INSERT INTO studio_catalog_outbox(item_id,revision,actor_id,origin,plan) VALUES(%s,%s,%s,'edit',%s::jsonb) ON CONFLICT(item_id,revision) DO UPDATE SET status='queued',actor_id=excluded.actor_id,origin='edit',plan=excluded.plan,progress='[]'::jsonb,inflight=NULL,error=NULL,next_at=now() WHERE studio_catalog_outbox.status='sent' RETURNING id",(row['id'],row['revision'],actor,json.dumps(prepared))).fetchone()
            else:inserted=db.execute("INSERT INTO studio_catalog_outbox(item_id,revision,actor_id,origin,plan) VALUES(%s,%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING RETURNING id",(row['id'],row['revision'],actor,plan['mode'],json.dumps(prepared))).fetchone()
            if inserted:
                if row.get('scheduled_at'):db.execute('UPDATE studio_catalog_outbox SET next_at=%s WHERE id=%s',(row['scheduled_at'],inserted['id']))
                log(db,inserted['id'],actor,'queued');count+=1
        db.execute('UPDATE studio_catalog_publish_previews SET used=true WHERE token=%s',(token,))
        repo.audit(db,actor,'catalog_publishing.enqueue',{'count':count,'mode':plan['mode']})
    return {'count':count}


def retry(repo,actor,ident):
    require_actor(repo,actor)
    with repo.connection() as db:
        row=db.execute("UPDATE studio_catalog_outbox SET status='queued',attempts=0,error=NULL,next_at=now(),actor_id=%s,plan=CASE WHEN jsonb_array_length(progress)=0 THEN NULL ELSE plan END WHERE id=%s AND (status='failed' OR (status='queued' AND error='access_or_pause')) AND inflight IS NULL RETURNING id",(actor,int(ident))).fetchone()
        if not row:raise ValueError('Only definitely failed jobs can be retried; reconcile uncertain sends')
        log(db,row['id'],actor,'retry')
    return {'ok':True}


def reconcile(repo,actor,ident,data):
    require_actor(repo,actor)
    if data.get('confirmation')!='RECONCILE' or not isinstance(data.get('evidence'),str) or not 8<=len(data['evidence'])<=500:raise ValueError('Manual Telegram verification and RECONCILE confirmation required')
    if data.get('outcome') not in ('delivered','not_sent'):raise ValueError('Outcome: delivered or not_sent')
    with repo.connection() as db:
        row=db.execute("SELECT * FROM studio_catalog_outbox WHERE id=%s AND status='uncertain' FOR UPDATE",(int(ident),)).fetchone()
        if not row or not row['inflight']:raise ValueError('No uncertain operation to reconcile')
        progress=row['progress'];step=row['inflight'];index=step['index']
        if data['outcome']=='delivered':
            message=data.get('message_id')
            if type(message)is not int or message<=0:raise ValueError('Verified Telegram message ID required')
            entry=dict(step['entry'],message_id=message)
            message_receipt(db,row['item_id'],row['revision'],entry,index)
            from azella.studio.publication_versions import record
            record(db,row,entry,outcome='reconciled',actor=actor)
            if index<len(progress):progress[index]=entry
            elif index==len(progress):progress.append(entry)
            else:raise ValueError('Missing earlier delivery receipts')
            db.execute('UPDATE studio_catalog_publications SET messages=%s::jsonb,updated_at=now() WHERE item_id=%s',(json.dumps(progress),row['item_id']))
        db.execute("UPDATE studio_catalog_outbox SET status='queued',actor_id=%s,inflight=NULL,progress=%s::jsonb,error=NULL,next_at=now() WHERE id=%s",(actor,json.dumps(progress),row['id']))
        log(db,row['id'],actor,'reconcile.'+data['outcome'],{'message_id':data.get('message_id'),'evidence':data['evidence']})
    return {'ok':True}


# Public fields are opt-in. New stored attributes never become Telegram output.
PUBLIC_FIELDS = {
    'recipe': ('description', 'ingredients_text', 'steps', 'tips', 'notes', 'source',
               'servings', 'preparation_minutes', 'equipment', 'dietary'),
    'place': ('country', 'city', 'address', 'location_text', 'type', 'description',
              'sights', 'best_time', 'price', 'website', 'map_url', 'source', 'region',
              'natural_features', 'terrain', 'activities', 'amenities', 'coordinates', 'distances'),
    'book': ('author', 'year', 'genres', 'description', 'source'),
    'movie': ('original_title', 'year', 'genres', 'director', 'runtime', 'runtime_minutes', 'rating', 'description', 'source'),
    'series': ('original_title', 'year', 'genres', 'director', 'seasons', 'status', 'rating', 'description', 'source'),
    'anime': ('original_title', 'year', 'genres', 'director', 'runtime', 'seasons', 'status', 'rating', 'description', 'source', 'studio', 'episodes'),
    'article': ('author', 'published_at', 'description', 'content', 'url', 'source'),
}
# Future mapped categories get only these common public fields until reviewed.
COMMON_PUBLIC_FIELDS = ('description', 'source')
PUBLIC_LABELS = {
    'content': '📄 Текст', 'tips': '💡 Советы', 'notes': '📝 Примечания', 'equipment': '🍳 Оборудование',
    'dietary': '🥗 Особенности', 'source': '📎 Источник', 'description': '📝 Описание',
    'coordinates': '📍 Координаты', 'distances': '📏 Расстояния', 'region': '📍 Регион', 'natural_features': '🌿 Природа', 'terrain': '🏞 Местность',
    'activities': '🏃 Занятия', 'amenities': '🏠 Удобства', 'runtime_minutes': '⏱ Минут',
    'studio': '🎞 Студия', 'episodes': '📺 Серий', 'author': '✍️ Автор',
    'published_at': '📅 Опубликовано', 'url': '📎 Ссылка',
    'runtime': '⏱ Длительность', 'seasons': '📺 Сезонов', 'status': '📡 Статус',
}


def public_text(value):
    """Public scalar/list values only; never stringify internal objects as JSON."""
    from azella.media import plain_card
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return plain_card(str(value)).strip()
    if isinstance(value, list):
        return ', '.join(public_text(v) for v in value if isinstance(v, (str, int, float)) and not isinstance(v, bool))
    return ''


def rendered_card(item,tags):
    from azella_core.core import card, CARD_SCHEMAS
    from azella_core.hashtags import hashtag
    import re
    attrs=item['attributes'];kind=item['kind'];compatible='movie' if kind=='anime' else kind
    allowed=PUBLIC_FIELDS.get(kind, COMMON_PUBLIC_FIELDS)
    payload={key:public_text(attrs.get(key)) for key in allowed}
    payload.update(title=public_text(item['title']), description=public_text(item.get('description') or attrs.get('description')),
                   tags=[public_text(tag) for tag in tags if isinstance(tag,str)])
    if not payload.get('source'):
        from urllib.parse import urlsplit
        for source in item.get('sources', []):
            url=source.get('url') if isinstance(source,dict) else None
            if isinstance(url,str) and urlsplit(url).scheme=='https' and urlsplit(url).hostname:
                payload['source']=url;break
    if kind=='place':
        coordinates=attrs.get('coordinates')
        if isinstance(coordinates,dict) and all(type(coordinates.get(k)) in (int,float) for k in ('lat','lon')):
            payload['coordinates']=str(coordinates['lat'])+', '+str(coordinates['lon'])
        distances=attrs.get('distances')
        if isinstance(distances,dict):
            payload['distances']='; '.join(public_text(k)+': '+str(v)+' м' for k,v in distances.items() if isinstance(k,str) and type(v) in (int,float))
        if attrs.get('free') is True:payload['free']=True
    if kind=='recipe':
        # Share the same safe legacy decoder with the publication preview.
        from azella.telegram_caption import ingredients
        payload['ingredients_text']=ingredients(attrs)
        # These flags control factual display only; their names/values never render.
        for key in ('servings','preparation_minutes'):
            if attrs.get(key+'_known', key in attrs) is not True:
                payload.pop(key,None)
        def identity(value):return re.sub(r'\W+','',value).casefold()
        # A legacy description may contain the whole source recipe. Keep unique
        # prose/tips, but remove copies of the selected structured sections.
        description=payload['description']
        for key in ('ingredients_text','steps','tips','notes'):
            value=payload.get(key,'')
            if value:
                pattern=r'\s+'.join(re.escape(part) for part in value.split())
                if pattern:description=re.sub(pattern,'',description)
        description=re.sub(r'(?im)^\s*(?:🥕|🍳|💡|📝)?\s*(?:ингредиенты|приготовление|шаги|советы|примечания|ingredients|instructions|steps|tips|notes)\s*:\s*$', '', description)
        if identity(description)==identity(payload['title']):description=''
        payload['description']=description.strip()
        # Do not repeat an explicitly copied notes/tips section.
        if identity(payload.get('notes',''))==identity(payload.get('tips','')):payload['notes']=''
    if payload.get('runtime') and payload.get('runtime_minutes'):
        payload['runtime_minutes']=''
    if kind=='anime':payload['_studio_kind']='anime'
    if compatible in CARD_SCHEMAS:
        rendered=card(compatible,payload)
        shown={key for key,_ in CARD_SCHEMAS[compatible]}|{'servings','preparation_minutes','map_url'}
    else:
        rendered='<b>'+html.escape(('Разное' if kind=='article' else kind)+' — '+payload['title'])+'</b>'
        shown=set()
    fields=[]
    for key in allowed:
        value=payload.get(key,'')
        if key not in shown and value:
            fields.append(PUBLIC_LABELS[key]+': '+html.escape(value))
    if compatible not in CARD_SCHEMAS:
        fields.append(' '.join(dict.fromkeys('#'+hashtag(t) for t in [('Разное' if kind=='article' else kind)]+payload['tags'] if hashtag(t))))
    if kind=='anime':fields.append('#Аниме')
    return rendered+('\n\n'+'\n\n'.join(fields) if fields else '')


def prepare(repo,job,*,check_legacy=True):
    item=repo.item(job['item_id'])
    from azella.publishing_contract import reviewed
    if not reviewed(item,job['revision']):raise Rejected('stale_revision')
    policies=repo.query('SELECT topic_id FROM studio_catalog_publish_policy WHERE category=%s',(item['kind'],))
    mapping=topic(item['kind'],policies[0]['topic_id'] if policies else None)
    if mapping is None:raise Rejected('missing_topic')
    if not repo.query('SELECT 1 FROM studio_catalog_route_verification'):raise Rejected('destination_forum_not_verified')
    tags=[r['name'] for r in repo.query('SELECT t.name FROM studio_tags t JOIN studio_item_tags it ON it.tag_id=t.id WHERE it.item_id=%s ORDER BY t.name',(item['id'],))]
    media=repo.query("SELECT m.* FROM studio_media m JOIN studio_item_media im ON im.media_id=m.id WHERE im.item_id=%s AND m.mime IN ('image/jpeg','image/png','image/webp') ORDER BY (m.id=%s) DESC NULLS LAST,m.id LIMIT 1",(item['id'],item.get('primary_media_id')))
    publications=repo.query('SELECT * FROM studio_catalog_publications WHERE item_id=%s',(item['id'],))
    publication=publications[0] if publications else None
    if publication and publication['messages'] and publication['topic_id']!=mapping:raise Rejected('topic_changed_requires_reconciliation')
    # A legacy bridge publication must be explicitly adopted before any new send.
    if (not publication or not publication['messages']) and check_legacy:
        if repo.query("SELECT id FROM studio_posts WHERE item_id=%s AND channel='telegram' AND destination=%s AND status IN ('sent','sending','uncertain') LIMIT 1",(item['id'],str(configured_destination()))):raise Rejected('legacy_publication_requires_adoption')
        root=Path(os.getenv('DATABASE_PATH','data/azella.sqlite3'))
        if root.is_file():
            from azella_core.catalog_storage import reading
            with reading(root) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='publications'").fetchone() and db.execute("SELECT 1 FROM sqlite_master WHERE name='items'").fetchone():
                    cols={r[1] for r in db.execute('PRAGMA table_info(items)')}
                    if 'payload' in cols:
                        legacy=db.execute("SELECT p.message_id FROM publications p JOIN items i ON i.id=p.item_id WHERE p.chat_id=? AND ((json_valid(i.payload) AND json_extract(i.payload,'$._studio_id')=?) OR i.id=?) LIMIT 1",(configured_destination(),item['id'],item.get('legacy_id') or -1)).fetchone()
                        if legacy:raise Rejected('legacy_publication_requires_adoption')
    if not media:raise Rejected('missing_primary_image')
    if not item.get('primary_media_id'):raise Rejected('select_primary_image')
    if media[0]['id']!=item['primary_media_id']:raise Rejected('select_primary_image')
    check_primary_file(media[0])
    from azella.telegram_caption import build
    overrides=repo.query('SELECT * FROM studio_catalog_caption_overrides WHERE item_id=%s',(item['id'],))
    override=overrides[0] if overrides and overrides[0]['body'] else None
    if override and override['source_revision']!=item['revision']:raise Rejected('caption_override_stale')
    policies=repo.query('SELECT caption_policy FROM studio_catalog_publish_policy WHERE category=%s',(item['kind'],))
    attribution=[v for v in [media[0].get('attribution')] if v]
    caption=build(item,tags,override=override['body'] if override else None,hashtags=override['hashtags'] if override else None,reviewed=bool(override),policy=policies[0]['caption_policy'] if policies else None,attributions=attribution)
    if not caption['valid']:raise Rejected(caption['errors'][0])
    if publication and publication['messages'] and (len(publication['messages'])!=1 or publication['messages'][0]['kind']!='photo'):raise Rejected('legacy_multi_message_requires_review')
    reference={key:item['attributes'][key] for key in ('file_id','image_url') if item['attributes'].get(key)} if not media else {}
    if reference:
        from azella.media import photo_for,MediaError
        try:photo_for(reference)  # Reuse existing Telegram ID / public HTTPS validation.
        except MediaError:raise Rejected('invalid_photo_reference') from None
    return dict(contract='single_photo_v1',caption_revision=overrides[0]['revision'] if overrides else 0,caption=caption,rendered=rendered_card(item,tags),topic_id=mapping,media={k:media[0][k] for k in ('id','digest','filename','mime','size')} if media else None,photo_reference=reference)


def item_preview(repo,actor,item_id):
    require_actor(repo,actor)
    return caption_preview(repo,actor,int(item_id))


def finish(repo,job,status,error=None,delay=0,clear=False):
    with repo.connection() as db:
        db.execute('UPDATE studio_catalog_outbox SET status=%s,error=%s,next_at=now()+(%s * interval \'1 second\'),updated_at=now(),inflight=CASE WHEN %s THEN NULL ELSE inflight END WHERE id=%s',(status,error,delay,clear,job['id']))
        log(db,job['id'],job['actor_id'],status,{'error':error})


def claim(repo):
    with repo.connection() as db:
        # Caller holds the single advisory session lock: no live worker can own
        # these rows. A crash before/after a receipt is distinguishable from an
        # unacknowledged new send. No timeout-based stealing of a live request.
        db.execute("UPDATE studio_catalog_outbox SET status=CASE WHEN inflight IS NULL OR (inflight->>'editing')::boolean THEN 'queued' ELSE 'uncertain' END,error='worker_restarted' WHERE status='sending'")
        settings=db.execute('SELECT * FROM studio_catalog_publish_settings FOR UPDATE').fetchone()
        if not settings['enabled'] or settings['paused']:return None
        row=db.execute("SELECT q.* FROM studio_catalog_outbox q WHERE q.status='queued' AND q.next_at<=now() AND NOT EXISTS(SELECT 1 FROM studio_catalog_outbox old WHERE old.item_id=q.item_id AND old.status='uncertain') ORDER BY q.id FOR UPDATE SKIP LOCKED LIMIT 1").fetchone()
        if not row:return None
        row=db.execute("UPDATE studio_catalog_outbox SET status='sending',attempts=attempts+1,claimed_at=now(),updated_at=now() WHERE id=%s RETURNING *",(row['id'],)).fetchone()
        return row


def admitted(repo,job):
    from azella.modules import enabled
    from azella.studio.operations import work_paused
    if work_paused() or not enabled('publishing',scope=configured_destination()) or not actor_allowed(repo,job['actor_id']):return False
    settings=repo.query('SELECT enabled,paused FROM studio_catalog_publish_settings')[0]
    if not settings['enabled'] or settings['paused']:return False
    rows=repo.query("SELECT revision,review_revision,lifecycle,archived,trashed_at FROM studio_items WHERE id=%s",(job['item_id'],))
    return bool(rows and rows[0]['revision']==job['revision'] and rows[0]['review_revision']==job['revision'] and rows[0]['lifecycle'] in ('approved','published') and not rows[0]['archived'] and not rows[0]['trashed_at'])


def message_receipt(db,item,revision,entry,index):
    row=db.execute("""INSERT INTO studio_catalog_messages(message_id,item_id,position,kind,revision)
        VALUES(%s,%s,%s,%s,%s) ON CONFLICT(destination,message_id) DO UPDATE SET revision=excluded.revision
        WHERE studio_catalog_messages.item_id=excluded.item_id AND studio_catalog_messages.position=excluded.position
        RETURNING message_id""",(entry['message_id'],item,index,entry['kind'],revision)).fetchone()
    if not row:raise ValueError('Message is already bound to another library item')


def adopt(repo,actor,data):
    require_actor(repo,actor)
    if data.get('confirmation')!='ADOPT' or not isinstance(data.get('evidence'),str) or not 8<=len(data['evidence'])<=500:raise ValueError('Verify the existing messages and confirm ADOPT')
    item=repo.item(int(data['item_id']))
    if not item or item['review_revision']!=item['revision'] or item['lifecycle'] not in ('approved','published') or item['archived']:raise ValueError('Approved item required')
    rows=data.get('messages')
    if not isinstance(rows,list) or not 1<=len(rows)<=100:raise ValueError('Supply 1–100 verified message IDs in order')
    normalized=[]
    for index,row in enumerate(rows):
        if not isinstance(row,dict) or type(row.get('message_id'))is not int or row['message_id']<=0 or row.get('kind') not in ('photo','text') or index and row['kind']!='text':raise ValueError('Invalid message kind or ID')
        normalized.append(dict(message_id=row['message_id'],kind=row['kind'],body='',digest='',active=True))
    mapping=data.get('topic_id')
    if type(mapping)is not int or mapping<=0:raise ValueError('Verified topic required')
    with repo.connection() as db:
        if not db.execute('SELECT pg_try_advisory_xact_lock(%s) AS locked',(LOCK,)).fetchone()['locked']:raise ValueError('Publisher is busy; pause and retry')
        old=db.execute('SELECT * FROM studio_catalog_publications WHERE item_id=%s FOR UPDATE',(item['id'],)).fetchone()
        if old and old['messages']:raise ValueError('This item already has tracked messages')
        if db.execute("SELECT 1 FROM studio_catalog_outbox WHERE item_id=%s AND status IN ('sending','uncertain')",(item['id'],)).fetchone():raise ValueError('Reconcile the active operation first')
        for index,row in enumerate(normalized):message_receipt(db,item['id'],0,row,index)
        db.execute('INSERT INTO studio_catalog_publications(item_id,topic_id,messages) VALUES(%s,%s,%s::jsonb) ON CONFLICT(item_id) DO UPDATE SET topic_id=excluded.topic_id,messages=excluded.messages',(item['id'],mapping,json.dumps(normalized)))
        log(db,None,actor,'adopt',{'item_id':item['id'],'evidence':data['evidence']})
    return {'ok':True}


def receipt(repo,job,progress,entry,index):
    if index<len(progress):progress[index]=entry
    else:progress.append(entry)
    with repo.connection() as db:
        message_receipt(db,job['item_id'],job['revision'],entry,index)
        from azella.studio.publication_versions import record
        record(db,job,entry)
        db.execute('UPDATE studio_catalog_outbox SET progress=%s::jsonb,inflight=NULL,updated_at=now() WHERE id=%s',(json.dumps(progress),job['id']))
        db.execute('UPDATE studio_catalog_publications SET messages=%s::jsonb,updated_at=now() WHERE item_id=%s',(json.dumps(progress),job['item_id']))
        log(db,job['id'],job['actor_id'],'message.confirmed',{'message_id':entry['message_id'],'index':index})


async def publish_one(repo,transport=None):
    target = configured_destination()
    if not target:
        return False
    with repo.connection() as lock:
        if not lock.execute('SELECT 1 FROM studio_catalog_publish_settings WHERE destination=%s', (target,)).fetchone():
            return False
        if not lock.execute('SELECT pg_try_advisory_lock(%s) AS locked',(LOCK,)).fetchone()['locked']:return False
        job=await asyncio.to_thread(claim,repo)
        if not job:return False
        try:
            destination(job['destination'])
            current=repo.item(job['item_id'])
            if not current or current['revision']!=job['revision'] or current['review_revision']!=job['revision'] or current['lifecycle'] not in ('approved','published') or current['archived']:
                await asyncio.to_thread(finish,repo,job,'stale','stale_revision',0,True);return True
            if not await asyncio.to_thread(admitted,repo,job):
                await asyncio.to_thread(finish,repo,job,'queued','access_or_pause',60,True);return False
            plan=job['plan'] or await asyncio.to_thread(prepare,repo,job)
            if job['plan']:
                current=await asyncio.to_thread(prepare,repo,job)
                if 'caption_revision' not in plan:
                    # Upgrade only evidence metadata on an otherwise identical old plan.
                    old=dict(current);old.pop('caption_revision',None)
                    if old!=plan:raise Rejected('approved_snapshot_changed')
                    plan=current
                elif current!=plan:raise Rejected('approved_snapshot_changed')
            with repo.connection() as db:
                db.execute('UPDATE studio_catalog_outbox SET plan=%s::jsonb WHERE id=%s',(json.dumps(plan),job['id']))
                pub=db.execute('INSERT INTO studio_catalog_publications(item_id,topic_id) VALUES(%s,%s) ON CONFLICT(item_id) DO UPDATE SET topic_id=CASE WHEN jsonb_array_length(studio_catalog_publications.messages)=0 THEN excluded.topic_id ELSE studio_catalog_publications.topic_id END RETURNING *',(job['item_id'],plan['topic_id'])).fetchone()
            job=dict(job,plan=plan)
            progress=list(job['progress'] or pub['messages']);inflight=None;index=0
            if len(progress)>1 or progress and progress[0]['kind']!='photo':raise Rejected('legacy_multi_message_requires_review')
            if plan.get('contract')!='single_photo_v1':raise Rejected('legacy_plan_requires_review')
            transport=transport or TelegramTransport()
            from azella.media import photo_for
            photo=photo_for(plan.get('photo_reference',{}))
            if plan['media']:
                from aiogram.types import BufferedInputFile
                photo=BufferedInputFile(await media_bytes(plan['media']),filename=plan['media']['filename'])
            async def step(kind,body,asset=None,*,inactive=False):
                nonlocal index,inflight
                if not await asyncio.to_thread(admitted,repo,job):raise Retryable(60)
                existing=progress[index] if index<len(progress) else None
                digest=hashlib.sha256(json.dumps([kind,body,(plan['media']['digest'] if plan['media'] else plan.get('photo_reference')) if kind=='photo' else None],ensure_ascii=False).encode()).hexdigest()
                entry=dict(kind=kind,body=body,digest=digest,active=not inactive)
                if existing and existing['digest']==digest and existing.get('active',True)==(not inactive):index+=1;return SimpleNamespace(message_id=existing['message_id'],chat=SimpleNamespace(id=configured_destination()))
                if existing and existing['kind']!=kind:raise Rejected('message_kind_changed_requires_reconciliation')
                with repo.connection() as db:
                    settings=db.execute('SELECT * FROM studio_catalog_publish_settings FOR UPDATE').fetchone()
                    wait=max(0,(settings['next_send_at']-datetime.now(timezone.utc)).total_seconds())
                    if wait<=60:db.execute("UPDATE studio_catalog_publish_settings SET next_send_at=greatest(next_send_at,now())+(interval_seconds * interval '1 second')")
                # The configured interval is at most 60 seconds; a 429 remains a
                # queued retry, rather than sleeping under the worker lock.
                if wait>60:raise Retryable(min(int(wait)+1,86400))
                if wait:await asyncio.sleep(wait)
                if not await asyncio.to_thread(admitted,repo,job):raise Retryable(60)
                latest=await asyncio.to_thread(prepare,repo,job)
                if latest!=plan:raise Rejected('approved_snapshot_changed')
                inflight=dict(index=index,editing=bool(existing),entry=entry)
                with repo.connection() as db:db.execute('UPDATE studio_catalog_outbox SET inflight=%s::jsonb WHERE id=%s',(json.dumps(inflight),job['id']))
                primary=progress[0]['message_id'] if progress else None
                ident=await transport.send(kind,body,topic_id=plan['topic_id'],message_id=existing['message_id'] if existing else None,reply_to=primary if index else None,photo=asset)
                if type(ident)is not int or ident<=0:raise Uncertain('invalid_message_receipt')
                entry['message_id']=ident
                await asyncio.to_thread(receipt,repo,job,progress,entry,index)
                inflight=None;index+=1
                return SimpleNamespace(message_id=ident,chat=SimpleNamespace(id=configured_destination()))
            async def text(body,**kwargs):raise Rejected('single_photo_contract_violation')
            async def image(asset,caption,**kwargs):return await step('photo',caption,asset)
            from azella.media import send_card
            await send_card(text,image,'movie',{},rendered=plan['caption']['caption'],photo_override=photo,single_photo=True,message_type='permanent_catalog')
            if index!=1 or len(progress)!=1:raise Rejected('single_photo_contract_violation')
            with repo.connection() as db:
                db.execute('UPDATE studio_catalog_publications SET revision=%s,messages=%s::jsonb,updated_at=now() WHERE item_id=%s',(job['revision'],json.dumps(progress),job['item_id']))
                db.execute("UPDATE studio_catalog_outbox SET status='sent',inflight=NULL,error=NULL,updated_at=now() WHERE id=%s",(job['id'],))
                log(db,job['id'],job['actor_id'],'sent',{'messages':[m['message_id'] for m in progress]})
                db.execute("UPDATE studio_items SET lifecycle='published' WHERE id=%s AND revision=%s AND review_revision=revision AND lifecycle='approved' AND NOT archived AND trashed_at IS NULL",(job['item_id'],job['revision']))
                complete_legacy_posts(db,job['item_id'],job['revision'])
            try:await asyncio.to_thread(mirror_receipts,repo,job,plan,progress)
            except Exception:
                with repo.connection() as db:log(db,job['id'],job['actor_id'],'legacy_ledger_pending')
        except Retryable as exc:
            delay=max(exc.seconds,min(3600,2**min(job['attempts'],8)*3))
            await asyncio.to_thread(finish,repo,job,'queued','retry_after',delay,True)
            with repo.connection() as db:db.execute("UPDATE studio_catalog_publish_settings SET next_send_at=greatest(next_send_at,now()+(%s * interval '1 second'))",(exc.seconds,))
        except Rejected as exc:
            await asyncio.to_thread(finish,repo,job,'stale' if str(exc)=='stale_revision' else 'failed',str(exc)[:100],0,True)
        except BaseException as exc:
            row=repo.query('SELECT inflight FROM studio_catalog_outbox WHERE id=%s',(job['id'],))[0]
            safe=not row['inflight'] or row['inflight']['editing']
            await asyncio.shield(asyncio.to_thread(finish,repo,job,'queued' if safe else 'uncertain','transport_or_receipt_uncertain',60,safe))
            if isinstance(exc,asyncio.CancelledError):raise
        return True


def route_legacy_post(db,row):
    """Atomically divert every linked Telegram draft to the reviewed catalog outbox.

    Unlinked campaigns retain their existing behavior. Disabled catalog workers
    leave diverted drafts queued without sending.
    A diverted draft is not marked sent until actual catalog receipts exist.
    """
    if str(row['destination'])!=str(configured_destination()):
        db.execute("UPDATE studio_posts SET status='failed',error='catalog_destination_forbidden' WHERE id=%s",(row['id'],))
        return True
    job=db.execute("INSERT INTO studio_catalog_outbox(item_id,revision,actor_id,origin) VALUES(%s,%s,%s,'legacy_draft') ON CONFLICT(item_id,revision) DO UPDATE SET item_id=excluded.item_id RETURNING id,status",(row['item_id'],row['item_revision'],row['created_by'])).fetchone()
    db.execute("UPDATE studio_posts SET status='cancelled',error=%s WHERE id=%s",('catalog_outbox:'+str(job['id']),row['id']))
    if job['status']=='sent':complete_legacy_posts(db,row['item_id'],row['item_revision'])
    return True


def complete_legacy_posts(db,item,revision):
    db.execute("""UPDATE studio_posts SET status='sent',remote_id=(SELECT messages->0->>'message_id' FROM studio_catalog_publications WHERE item_id=%s),error=NULL
        WHERE item_id=%s AND item_revision=%s AND status='cancelled' AND error LIKE 'catalog_outbox:%%'""",(item,item,revision))


def mirror_receipts(repo,job,plan,progress):
    """Reuse the existing SQLite publication ledger without inventing item IDs."""
    path=Path(os.getenv('DATABASE_PATH','data/azella.sqlite3'))
    if not path.is_file():return
    from azella_core.catalog_storage import transaction
    with transaction(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='publications'").fetchone():return
        row=db.execute("SELECT id FROM items WHERE json_valid(payload) AND json_extract(payload,'$._studio_id')=?",(job['item_id'],)).fetchone()
        if row:
            for message in progress:db.execute('INSERT OR IGNORE INTO publications VALUES(?,?,?,?)',(row['id'],configured_destination(),message['message_id'],plan['topic_id']))


class TelegramTransport:
    def __init__(self,bot=None):self.bot=bot
    async def send(self,kind,body,*,topic_id,message_id=None,reply_to=None,photo=None):
        from aiogram import Bot
        from aiogram.exceptions import TelegramRetryAfter,TelegramBadRequest,TelegramForbiddenError,TelegramNetworkError
        from aiogram.types import InputMediaPhoto,ReplyParameters,MessageEntity
        destination(configured_destination())
        if kind!='photo' or photo is None or reply_to or type(topic_id) is not int or topic_id<=0:raise Rejected('single_photo_contract_violation')
        from azella.telegram_caption import validate
        entities=[MessageEntity(type='bold',offset=0,length=len(body.split('\n',1)[0].encode('utf-16-le'))//2)]
        validate(body,[e.model_dump(include={'type','offset','length'}) for e in entities])
        bot=self.bot or Bot(os.environ['BOT_TOKEN'])
        try:
            if message_id:
                if kind=='photo':await bot.edit_message_media(chat_id=configured_destination(),message_id=message_id,media=InputMediaPhoto(media=photo,caption=body,parse_mode=None,caption_entities=entities))
                else:await bot.edit_message_text(chat_id=configured_destination(),message_id=message_id,text=body,parse_mode=None,entities=entities)
                return message_id
            kw=dict(chat_id=configured_destination(),message_thread_id=topic_id,parse_mode=None)
            if reply_to:kw['reply_parameters']=ReplyParameters(message_id=reply_to)
            result=await bot.send_photo(photo=photo,caption=body,caption_entities=entities,**kw) if kind=='photo' else await bot.send_message(text=body,entities=entities,**kw)
            return result.message_id
        except TelegramRetryAfter as exc:raise Retryable(exc.retry_after) from None
        except TelegramBadRequest as exc:
            if message_id and 'message is not modified' in exc.message.lower():return message_id
            raise Rejected('telegram_rejected') from None
        except TelegramForbiddenError:raise Rejected('telegram_forbidden') from None
        except (TelegramNetworkError,TimeoutError):raise Uncertain('telegram_delivery_uncertain') from None
        finally:
            if self.bot is None:await bot.session.close()


async def worker(repo,bot=None):
    import logging
    while True:
        try:
            worked=await publish_one(repo,TelegramTransport(bot))
            from azella.studio.operations import heartbeat
            await asyncio.to_thread(heartbeat,repo,'catalog-publishing')
            await asyncio.sleep(1 if worked else 5)
        except asyncio.CancelledError:raise
        except Exception:
            logging.getLogger('azella_core.catalog-publishing').error('catalog_publishing_iteration_failed')
            await asyncio.sleep(10)



def caption_preview(repo,actor,item_id):
    """Non-sending parity preview, usable while the full library record is draft."""
    require_actor(repo,actor)
    from azella.telegram_caption import build
    item=repo.item(int(item_id))
    if not item:raise ValueError('Item unavailable')
    tags=[r['name'] for r in repo.query('SELECT t.name FROM studio_tags t JOIN studio_item_tags it ON it.tag_id=t.id WHERE it.item_id=%s ORDER BY t.name',(item_id,))]
    override=repo.query('SELECT * FROM studio_catalog_caption_overrides WHERE item_id=%s',(item_id,))
    policies=repo.query('SELECT * FROM studio_catalog_publish_policy WHERE category=%s',(item['kind'],))
    media=repo.query('SELECT * FROM studio_media WHERE id=%s AND id IN(SELECT media_id FROM studio_item_media WHERE item_id=%s)',(item.get('primary_media_id'),item_id))
    o=override[0] if override and override[0]['body'] else None
    result=build(item,tags,override=o['body'] if o else None,hashtags=o['hashtags'] if o else None,reviewed=bool(o),policy=policies[0]['caption_policy'] if policies else None,attributions=[media[0]['attribution']] if media and media[0]['attribution'] else [])
    mapping=topic(item['kind'],policies[0]['topic_id'] if policies else None)
    blockers=list(result['errors'])
    if o and o['source_revision']!=item['revision']:blockers.append('caption_override_stale')
    if mapping is None:blockers.append('missing_topic')
    if not media:blockers.append('missing_primary_image')
    else:
        try:check_primary_file(media[0])
        except Rejected as exc:blockers.append(str(exc))
    if item['review_revision']!=item['revision'] or item['lifecycle'] not in ('approved','published'):blockers.append('approval_required')
    pubs=repo.query('SELECT * FROM studio_catalog_publications WHERE item_id=%s',(item_id,))
    if pubs and pubs[0]['messages'] and (len(pubs[0]['messages'])!=1 or pubs[0]['messages'][0]['kind']!='photo'):blockers.append('legacy_multi_message_requires_review')
    route=repo.query('SELECT * FROM studio_catalog_route_verification')
    if not route:blockers.append('destination_forum_not_verified')
    if item.get('archived') or item.get('trashed_at'):blockers.append('record_unavailable')
    if item['review_revision']==item['revision'] and item['lifecycle'] in ('approved','published'):
        try:prepare(repo,dict(item_id=item_id,revision=item['revision']))
        except Rejected as exc:blockers.append(str(exc))
    return dict(destination=configured_destination(),topic_id=mapping,media_id=media[0]['id'] if media else None,caption=result,parts=[result['caption']],full_record=rendered_card(item,tags),source_revision=item['revision'],override_revision=override[0]['revision'] if override else 0,override_body=o['body'] if o else result['body'],blockers=list(dict.fromkeys(blockers)),eligible=not blockers,expected_messages=0 if blockers else 1,published=pubs[0] if pubs else None)


def check_primary_file(media):
    import io
    from PIL import Image
    if media['mime'] not in ('image/jpeg','image/png','image/webp'):raise Rejected('invalid_primary_image')
    key=media['digest']
    if not isinstance(key,str) or len(key)!=64 or any(c not in '0123456789abcdef' for c in key):raise Rejected('invalid_primary_image')
    path=Path(os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'))/key
    if any(parent.is_symlink() for parent in path.parents) or path.is_symlink() or not path.is_file() or path.stat().st_size>10*1024**2:raise Rejected('invalid_primary_image')
    content=path.read_bytes()
    if hashlib.sha256(content).hexdigest()!=key:raise Rejected('invalid_primary_image')
    try:
        with Image.open(io.BytesIO(content)) as image:
            w,h=image.size
            if w+h>10000 or min(w,h)<=0 or max(w,h)/min(w,h)>20:raise ValueError('Photo dimensions')
            image.verify()
    except Exception:raise Rejected('invalid_primary_image') from None


def save_caption(repo,actor,data):
    require_actor(repo,actor)
    if data.get('reviewed_complete') is not True:raise ValueError('Confirm the publication copy preserves essential facts')
    item=repo.item(int(data['item_id']))
    if not item or item['revision']!=data.get('source_revision'):raise ValueError('Record changed; review again')
    with repo.connection() as db:
        current=db.execute('SELECT revision FROM studio_items WHERE id=%s FOR UPDATE',(item['id'],)).fetchone()
        if not current or current['revision']!=item['revision']:raise ValueError('Record changed; review again')
        old=db.execute('SELECT revision FROM studio_catalog_caption_overrides WHERE item_id=%s FOR UPDATE',(item['id'],)).fetchone()
        if data.get('override_revision')!=(old['revision'] if old else 0):raise ValueError('Caption changed')
        if data.get('regenerate') is True:
            db.execute("INSERT INTO studio_catalog_caption_overrides(item_id,body,source_revision,reviewed_by) VALUES(%s,'',%s,%s) ON CONFLICT(item_id) DO UPDATE SET body='',hashtags=NULL,revision=studio_catalog_caption_overrides.revision+1,source_revision=excluded.source_revision,reviewed_by=excluded.reviewed_by,reviewed_at=now()",(item['id'],item['revision'],actor))
        else:
            from azella.telegram_caption import build
            media=db.execute('SELECT attribution FROM studio_media WHERE id=%s',(item.get('primary_media_id'),)).fetchone()
            body=data.get('body');tags=data.get('hashtags')
            result=build(item,[],override=body,hashtags=tags,reviewed=True,attributions=[media['attribution']] if media and media['attribution'] else [])
            if not result['valid']:raise ValueError(', '.join(result['errors']))
            db.execute('''INSERT INTO studio_catalog_caption_overrides(item_id,body,hashtags,source_revision,reviewed_by)
            VALUES(%s,%s,%s::jsonb,%s,%s) ON CONFLICT(item_id) DO UPDATE SET body=excluded.body,hashtags=excluded.hashtags,source_revision=excluded.source_revision,reviewed_by=excluded.reviewed_by,reviewed_at=now(),revision=studio_catalog_caption_overrides.revision+1''',(item['id'],body,json.dumps(tags),item['revision'],actor))
        log(db,None,actor,'caption.regenerate' if data.get('regenerate') else 'caption.reviewed',{'item_id':item['id']})
    return caption_preview(repo,actor,item['id'])


def verify_route(repo,actor,data):
    """Persist owner-supplied verified forum evidence; this operation sends nothing."""
    require_actor(repo,actor,configure=True)
    destination(data.get('destination'))
    if data.get('chat_type')!='supergroup' or data.get('is_forum') is not True or data.get('confirmation')!='VERIFY' or not isinstance(data.get('evidence'),str) or not 8<=len(data['evidence'])<=500:raise ValueError('Verify supergroup/is_forum from getChat or owner evidence first')
    with repo.connection() as db:
        db.execute('INSERT INTO studio_catalog_route_verification(singleton,destination,chat_type,is_forum,verified_by,evidence) VALUES(true,%s,\'supergroup\',true,%s,%s) ON CONFLICT(singleton) DO UPDATE SET verified_by=excluded.verified_by,evidence=excluded.evidence,verified_at=now()',(configured_destination(),actor,data['evidence']))
        log(db,None,actor,'routing.verified',{'destination':configured_destination()})
    return {'verified':True,'sending':False}


def routing_readiness(repo):
    """Read-only configuration evidence; getChat cannot verify individual topics."""
    policies=repo.query('SELECT t.name AS category,p.topic_id FROM studio_types t LEFT JOIN studio_catalog_publish_policy p ON p.category=t.name ORDER BY t.name')
    forum_verified=bool(repo.query('SELECT 1 FROM studio_catalog_route_verification'))
    rows=[]
    for policy in policies:
        mapping=topic(policy['category'],policy['topic_id'])
        rows.append(dict(category=policy['category'],topic_id=mapping,source='Studio policy' if policy['topic_id'] is not None else 'existing SQLite binding' if mapping is not None else 'missing or invalid binding',issues=[]))
    for row in rows:
        if row['topic_id'] is None:row['issues'].append('missing_or_invalid_topic')
        if not forum_verified:row['issues'].append('forum_not_verified')
        row['shared_with']=[r['category'] for r in rows if row['topic_id'] is not None and r['topic_id']==row['topic_id'] and r['category']!=row['category']]
        if row['shared_with']:row['issues'].append('shared_topic_requires_owner_review')
    return dict(destination=configured_destination(),forum_verified=forum_verified,categories=rows,distinct_configuration_ready=bool(rows) and not any(r['issues'] for r in rows),individual_topics_live_verified=False,sending=False)


def publication_audit(repo,actor,*,category=None):
    require_actor(repo,actor)
    rows=repo.query('SELECT id,kind,title,revision,lifecycle,review_revision FROM studio_items WHERE NOT archived AND trashed_at IS NULL'+(' AND kind=%s' if category else '')+' ORDER BY id',(category,) if category else ())
    categories={};details=[];eligible=[]
    # Read the queue once. Planning must never enqueue, retry or resume work.
    jobs=repo.query('SELECT id,item_id,revision,status FROM studio_catalog_outbox ORDER BY id')
    by_item={}
    for job in jobs:by_item.setdefault(job['item_id'],[]).append(job)
    for row in rows:
        p=caption_preview(repo,actor,row['id'])
        c=categories.setdefault(row['kind'],dict(total=0,approved=0,eligible=0,missing_images=0,invalid_captions=0,missing_hashtags=0,missing_topics=0,unapproved=0,published=0,duplicate_candidates=0,exact_duplicate_candidates=0,possible_duplicate_candidates=0,queued=0,failed=0,uncertain=0))
        c['total']+=1;c['missing_images']+=any('image' in b for b in p['blockers']);c['invalid_captions']+=not p['caption']['valid'];c['missing_hashtags']+=not p['caption']['hashtags'];c['missing_topics']+='missing_topic' in p['blockers'];c['unapproved']+='approval_required' in p['blockers'];c['approved']+='approval_required' not in p['blockers'];c['published']+=bool(p['published'] and p['published']['messages'])
        matches=repo.matching_items(repo.item(row['id']));matches=[m for m in matches if m['id']!=row['id']]
        exact=[m for m in matches if set(m.get('reasons',[])) & {'same_isbn','same_external_id','same_title_year','same_title_author','same_recipe_content'}]
        possible=[m for m in matches if m not in exact]
        c['duplicate_candidates']+=bool(matches);c['exact_duplicate_candidates']+=bool(exact);c['possible_duplicate_candidates']+=bool(possible)
        history=by_item.get(row['id'],[])
        # A failed/uncertain older revision also needs explicit review. Never
        # describe a fresh job as eligible while delivery history is unresolved.
        current=next((j for j in reversed(history) if j['revision']==row['revision']),None)
        active=[j for j in history if j['status'] in ('queued','sending','uncertain')]
        c['queued']+=any(j['status'] in ('queued','sending') for j in history)
        c['uncertain']+=any(j['status']=='uncertain' for j in history)
        c['failed']+=bool(current and current['status']=='failed')
        ready=p['eligible'] and not (p['published'] and p['published']['messages']) and not matches and not active and current is None
        c['eligible']+=ready
        if ready:eligible.append(row['id'])
        details.append(dict(id=row['id'],title=row['title'],revision=row['revision'],category=row['kind'],topic_id=p['topic_id'],media_id=p['media_id'],caption=p['caption']['caption'],caption_units=p['caption']['units'],hashtags=p['caption']['hashtags'],blockers=p['blockers'],duplicate_candidates=matches,exact_duplicate_candidates=exact,possible_duplicate_candidates=possible,queue=history,published=p['published'],eligible=ready))
    return dict(destination=configured_destination(),total=len(rows),categories=categories,records=details,eligible_ids=eligible,expected_messages=len(eligible),queue=repo.query('SELECT status,count(*) AS count FROM studio_catalog_outbox GROUP BY status'),routing=routing_readiness(repo),duplicate_scope='Indexed review hints, bounded per record; not proof that the library is duplicate-free',actual_source='connected authorized database',sending=False)



async def inspect_destination(repo,actor,bot=None):
    require_actor(repo,actor,configure=True)
    from aiogram import Bot
    owned=bot is None
    if owned:
        if not os.getenv('BOT_TOKEN'):raise ValueError('Configure BOT_TOKEN; routing remains blocked')
        bot=Bot(os.environ['BOT_TOKEN'])
    try:
        chat=await bot.get_chat(configured_destination())
        if chat.id!=configured_destination() or str(chat.type)!='supergroup' or getattr(chat,'is_forum',False) is not True:raise ValueError('Destination must be the designated forum-enabled supergroup')
        return verify_route(repo,actor,dict(destination=configured_destination(),chat_type='supergroup',is_forum=True,confirmation='VERIFY',evidence='Telegram getChat verified designated forum-enabled supergroup'))
    finally:
        if owned:await bot.session.close()


def duplicate_review_page(repo,actor,*,category=None,after_id=0,limit=50):
    """Keyset-paginated shared-library hints, without mutating scan/queue state."""
    require_actor(repo,actor)
    if type(after_id) is not int or after_id<0 or type(limit) is not int or not 1<=limit<=100:
        raise ValueError('Invalid duplicate review page')
    if category and not repo.query('SELECT name FROM studio_types WHERE name=%s',(category,)):
        raise ValueError('Unknown category')
    rows=repo.query('SELECT id,kind,title,revision FROM studio_items WHERE NOT archived AND trashed_at IS NULL AND id>%s'+(' AND kind=%s' if category else '')+' ORDER BY id LIMIT %s',(after_id,category,limit+1) if category else (after_id,limit+1))
    page=rows[:limit];groups=[]
    for row in page:
        item=repo.item(row['id'])
        if not item:continue  # Deleted during this read-only pass.
        hints=[h for h in repo.matching_items(item) if h['id']!=item['id']]
        for hint in hints:
            candidate=repo.item(hint['id'])
            if not candidate or candidate.get('archived'):continue
            differences={k:dict(record=item.get(k),candidate=candidate.get(k)) for k in ('title','description','attributes','sources') if item.get(k)!=candidate.get(k)}
            groups.append(dict(record_id=item['id'],record_revision=item['revision'],record_title=item['title'],category=item['kind'],candidate_revision=candidate['revision'],differences=differences,**hint))
    return dict(records=page,candidates=groups,scanned=len(page),after_id=after_id,next_after_id=page[-1]['id'] if page else after_id,has_more=len(rows)>limit,category=category,automatic=False,sending=False,scope='All active shared records are pageable. Indexed hints are capped at 250 retrieved candidates and 20 scored hints per record; absence of hints is not duplicate clearance.')
