"""Conservative Russian intent filters. Answers only contain stored facts."""
import asyncio
import os
import re
from azella.studio.domain import normalized


def intent(question):
    q = normalized(question)
    kind = next((kind for kind, words in (
        ('anime', ('аниме', 'anime')), ('series', ('сериал', 'series')),
        ('movie', ('фильм', 'кино', 'movie')), ('recipe', ('рецепт', 'куриц', 'аэрогрил', 'recipe')),
        ('place', ('домик', 'моря', 'лесом', 'локаци', 'место', 'place')),
        ('book', ('книг', 'book')), ('article', ('стать', 'article'))
    ) if any(w in q for w in words)), None)
    if not kind:
        return None
    attributes, query, constraints = {}, '', {}
    working=q
    for stem in ('комеди','драм','ужас','фантаст','триллер','детектив'):
        if kind in ('movie','series','anime','book') and not re.search(r'[«"]',q):
            match=re.search(r'\b'+stem+r'\w*',working)
            if match:
                constraints['genre']=stem;working=working.replace(match.group(0),'');break
    match=re.search(r'(?:до|не более)\s*(\d{1,4})\s*(?:минут\w*|мин\b)',working)
    if match:
        constraints['max_minutes' if kind=='recipe' else 'max_runtime']=int(match.group(1))
        working=working.replace(match.group(0),'')
    if 'без молочного' in working:
        attributes['dietary']=['без молочного'];working=working.replace('без молочного','')
    for word,key in (('моря','sea'),('леса','forest'),('магазина','shop')):
        match=re.search(r'(?:до|не дальше)\s*(\d{1,5})\s*(?:м|метров)\s*до\s*'+word,working)
        if match:
            constraints.setdefault('max_distances',{})[key]=int(match.group(1));working=working.replace(match.group(0),'')
    for phrase in ('который ещё не смотрел','который еще не смотрел','ещё не смотрел','еще не смотрел','не предлагал','не смотрел'):
        working=working.replace(phrase,'')
    if kind == 'place':
        features = []
        if any(w in q for w in ('моря', 'море', 'морем')):
            features.append('море')
        if any(w in q for w in ('лес',)):
            features.append('лес')
        if features:
            attributes['natural_features'] = features
        if 'домик' in q:
            attributes['terrain'] = ['домик']
    if kind == 'recipe':
        if 'аэрогрил' in q:
            attributes['equipment'] = ['аэрогриль']
        if 'куриц' in q:
            query = 'куриц'
    # Quoted title/keywords are explicit filters; unsupported criteria are not discarded.
    quoted = re.findall(r'[«"]([^»"]+)[»"]', question)
    if quoted:
        query = quoted[0][:256]
    known = set(re.findall(r'\w+', working))
    ignored = {'азелла', 'azella', 'посоветуй', 'случайный', 'рандомный', 'фильм', 'кино', 'найди',
               'домик', 'у', 'моря', 'море', 'морем', 'рядом', 'с', 'лесом', 'лес', 'покажи', 'рецепт',
               'курицы', 'курица', 'для', 'аэрогриля', 'аэрогриль', 'мне', 'пожалуйста', 'аниме',
               'сериал', 'случайное', 'книгу', 'статью', 'место', 'порекомендуй', 'подбери'}
    unresolved = known - ignored if not quoted else set()
    # Exact interpretation is preferable to silently ignoring a user's constraints.
    if unresolved:
        extra = ' '.join(sorted(unresolved))
        query = (query + ' ' + extra).strip()
    result=dict(kind=kind, query=query, attributes=attributes,
                random=any(w in q for w in ('случайн', 'рандом', 'посоветуй', 'порекомендуй')))
    if constraints:result['constraints']=constraints
    return result


def render(item):
    if item.get('publication_template'):
        from azella.studio.content_tools import render_template
        body=render_template(item,item['publication_template'])
        return body.encode('utf-16-le')[:7800].decode('utf-16-le',errors='ignore')
    lines = [f'#{item["id"]} · {item["title"]}']
    if item.get('description'):
        lines.append(item['description'])
    labels={'year':'Год','director':'Режиссёр','genres':'Жанры','runtime_minutes':'Длительность · мин','runtime':'Длительность','rating':'Рейтинг','seasons':'Сезоны','episodes':'Серии','studio':'Студия','ingredients':'Ингредиенты','steps':'Приготовление','equipment':'Оборудование','preparation_minutes':'Время · мин','servings':'Порции','country':'Страна','region':'Регион','city':'Город','address':'Адрес','natural_features':'Природа','terrain':'Местность и размещение','activities':'Активности','amenities':'Удобства','distances':'Расстояния · м','coordinates':'Координаты','author':'Автор','dietary':'Особенности питания','tags':'Теги'}
    hidden={'title','description','category','normalization_version','source_text','raw_text','original_text','local_image','file_id','image_url','verification','external_id','ingredients_text'}
    for key, value in item.get('attributes', {}).items():
        # Preserve source facts; do not invent distances, availability, ratings or ingredients.
        if key in hidden or key.endswith(('_id','_known')) or key.startswith('_'):continue
        if value not in (None, '', [], {}):
            if key=='ingredients' and isinstance(value,list):
                body='\n'.join(' '.join(str(x) for x in (v.get('name',''),v.get('amount',''),v.get('unit','')) if x!='') if isinstance(v,dict) else str(v) for v in value)
            elif isinstance(value,list):body=', '.join(map(str,value))
            elif isinstance(value,dict):body='; '.join(f'{({"sea":"море","forest":"лес","shop":"магазин"}).get(k,k)}: {v}' for k,v in value.items())
            else:body=str(value)
            lines.append(f'{labels.get(key,key.replace("_"," ").capitalize())}: '+body)
    for source in item.get('sources', []):
        lines.append(source['url'])
    body='\n\n'.join(lines)
    return body.encode('utf-16-le')[:7800].decode('utf-16-le',errors='ignore')


def recommend(repo, question, actor=None, excluded_ids=None, *, reviewed_only=False):
    filters = intent(question)
    if not filters:
        return {'items': [], 'text': 'Укажи категорию и признаки: фильм, сериал, аниме, рецепт, место, книга или статья.'}
    if actor and(filters['random'] or 'не смотрел' in question):filters['actor']=actor
    if excluded_ids:filters['excluded_ids']=excluded_ids
    if reviewed_only:filters['reviewed_only']=True
    rows = repo.items(**filters, limit=1 if filters['random'] else 6)
    if actor and rows and filters['random']:
        repo.remember_recommendation(actor,rows[0]['id'])
    return {'items': rows, 'text': '\n\n———\n\n'.join(render(r) for r in rows) if rows else
            'В собственной библиотеке нет записей по этим условиям. Добавь записи или уточни фильтры.'}


async def bot_answer(app, message, question):
    from azella.modules import enabled as module_enabled

    if not await asyncio.to_thread(module_enabled, 'library', app.store.path, message.chat.id):
        return False

    filters = intent(question)
    if not os.getenv('STUDIO_DATABASE_URL') or not filters:
        return False

    from azella.extension_ui import enabled as feature_enabled, scope_categories

    kind = filters['kind']
    recipe_enabled = message.chat.type == 'private' or await feature_enabled(app, 'recipes')
    allowed = scope_categories(app, message, recipe_enabled)
    compatible = {'anime': 'movie', 'article': 'book'}.get(kind, kind)
    if compatible not in allowed:
        return False
    try:
        from azella.studio.repository import Repository
        from azella.studio.sync import sync_once
        repo=Repository(os.environ['STUDIO_DATABASE_URL'])
        await asyncio.to_thread(sync_once,repo,app.store.path)
        from azella_core.catalog_storage import reading
        def ignored():
            with reading(app.store.path) as db:
                return [r[0] for r in db.execute("SELECT item_id FROM statuses WHERE user_id=? AND status IN ('done','skip')",(message.from_user.id,))]
        legacy_ids=await asyncio.to_thread(ignored)
        pg_ids=[r['item_id'] for r in await asyncio.to_thread(repo.query,'SELECT item_id FROM studio_sync_links WHERE sqlite_id=ANY(%s)',(list(legacy_ids),))] if legacy_ids else []
        result = await asyncio.to_thread(recommend,repo,question,'telegram:'+str(message.from_user.id),pg_ids)
        from azella.extension_ui import reply
        if result['items']:
            from azella.main import actions,show_item
            for row in result['items'][:3]:
                def lookup():
                    with reading(app.store.path) as db:
                        found=db.execute("SELECT * FROM items WHERE json_extract(payload,'$._studio_id')=?",(row['id'],)).fetchone()
                        return dict(found) if found else None
                local=await asyncio.to_thread(lookup)
                if local:
                    from azella.studio.bot_ui import send_result
                    await send_result(app,message,row,local,repo)
                else:await reply(message,render(row))
        else:await reply(message,result['text'])
    except Exception:
        from azella.extension_ui import reply
        await reply(message, 'Библиотека Studio временно недоступна. Поиск старого каталога: /search.')
    return True
