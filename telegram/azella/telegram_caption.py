"""Deterministic single-photo publication captions; full records stay untouched."""
import hashlib
import json
import re
import unicodedata
from urllib.parse import unquote, urlsplit
from azella_core.hashtags import hashtag,parts

LIMIT=1024  # Ordinary sendPhoto; never assume paid/expanded limits.
SCHEMAS={
 'movie':dict(icon='🎬',tag='Фильмы',required=['year'],fields=['original_title','genres']),
 'series':dict(icon='📺',tag='Сериалы',required=['year'],fields=['genres','seasons','episodes']),
 'anime':dict(icon='🌸',tag='Аниме',required=['year'],fields=['original_title','genres','episodes']),
 'book':dict(icon='📚',tag='Книги',required=['author'],fields=['author','year','genres','isbn']),
 'recipe':dict(icon='🍳',tag='Рецепты',required=['ingredients','steps'],fields=['preparation_minutes','servings']),
 'place':dict(icon='📍',tag='Места',required=[],fields=['country','city','address','location_text','type']),
 'article':dict(icon='📰',tag='Статьи',required=[],fields=[]),
}
LABELS=dict(author='Автор',genres='Жанры',year='Год',isbn='ISBN',seasons='Сезоны',episodes='Эпизоды',preparation_minutes='Минут',servings='Порций',country='Страна',city='Город',address='Адрес',location_text='Место',type='Категория',original_title='Оригинал')


def units(value):
    try:return len(value.encode('utf-16-le'))//2
    except UnicodeEncodeError:raise ValueError('Invalid Unicode surrogate') from None


def text(value):
    from azella.catalog_publishing import public_text
    if isinstance(value,list):return '\n'.join(text(v) for v in value if v not in (None,''))
    return re.sub(r'[ \t]+',' ',public_text(value)).strip()


def public_recipe_source(value):
    """Allow HTTPS recipe sources that do not require a Telegram invitation."""
    if not isinstance(value, str):
        return ''
    value = value.strip()
    if any(char.isspace() or ord(char) < 32 for char in value) or '\\' in value:
        return ''
    try:
        url = urlsplit(value)
    except ValueError:
        return ''
    if url.scheme != 'https' or not url.hostname or '@' in url.netloc:
        return ''
    if url.hostname.rstrip('.') in {'t.me', 'telegram.me', 'telegram.dog'}:
        first_segment = unquote(url.path).lstrip('/').split('/', 1)[0].casefold()
        if first_segment in {'c', 'joinchat'} or first_segment.startswith('+'):
            return ''
    return value


def ingredients(attrs):
    # Older catalogs may contain JSON encoded twice. Decode only ingredient
    # rows; never publish an opaque JSON object or its arbitrary metadata.
    readable=attrs.get('ingredients_text')
    rows=attrs.get('ingredients',[])
    if isinstance(readable,str) and readable.strip():
        if not readable.lstrip().startswith(('[','{')):return text(readable)
        try:rows=json.loads(readable)
        except (ValueError,TypeError):pass  # A valid structured list can repair it.
    if isinstance(rows,str):
        if not rows.lstrip().startswith(('[','{')):return text(rows)
        try:rows=json.loads(rows)
        except ValueError:return ''
    if isinstance(rows,dict):rows=[rows] if 'name' in rows else []
    if not isinstance(rows,list) or not 1<=len(rows)<=100:return ''
    from azella.recipes import display_unit
    result=[]
    for row in rows:
        if isinstance(row,str):
            if row.lstrip().startswith(('[','{')):return ''
            value=text(row)
        elif isinstance(row,dict):
            name=row.get('name');amount=row.get('amount','');unit=row.get('unit','')
            if not isinstance(name,str) or not name.strip() or type(amount) not in (str,int,float) or not isinstance(unit,str):return ''
            value=' '.join(v for v in (text(name),text(amount),display_unit(unit)) if v)
        else:return ''
        if not value:return ''
        result.append(value)
    return '\n'.join(result)


def tags_for(item,tags,policy=None):
    attrs=item.get('attributes',{});policy=policy or {};kind=item['kind']
    values=[policy.get('category_tag') or SCHEMAS.get(kind,{}).get('tag',kind)]
    values+=parts(attrs.get('genres'))+parts(attrs.get('type'))+parts(tags)
    if kind=='place':values+=parts(attrs.get('country'))+parts(attrs.get('city'))
    values+=[attrs.get('author','')] if kind=='book' else [item['title']]
    result=[];seen=set()
    for value in values:
        tag=hashtag(value);key=unicodedata.normalize('NFKC',tag).casefold()
        if tag and key not in seen:result.append('#'+tag);seen.add(key)
        if len(result)>=10:break
    return result


def validate(caption,entities=None):
    if not isinstance(caption,str) or not caption.strip() or '\x00' in caption or units(caption)>LIMIT:raise ValueError('NEEDS_CAPTION_REVIEW')
    total=units(caption);boundaries={0};offset=0
    for char in caption:offset+=units(char);boundaries.add(offset)
    for e in entities or []:
        if set(e)!={'type','offset','length'} or e['type']!='bold' or type(e['offset']) is not int or type(e['length']) is not int or e['length']<=0 or e['offset'] not in boundaries or e['offset']+e['length'] not in boundaries or e['offset']+e['length']>total:raise ValueError('Invalid caption entity')
    return caption


def build(item,tags=(),*,override=None,hashtags=None,policy=None,attributions=(),reviewed=False):
    attrs=item.get('attributes',{});kind=item['kind'];schema=dict(SCHEMAS.get(kind,dict(icon='📌',tag=kind,required=[],fields=[])))
    if policy:
        for name in ('required','fields'):
            if name in policy:schema[name]=list(dict.fromkeys(schema.get(name,[])+policy[name])) if name=='required' else policy[name]
    # Only explicit public fields can become output; no arbitrary attrs appended.
    missing=[]
    for field in schema['required']:
        value=ingredients(attrs) if field=='ingredients' else attrs.get(field)
        if not value:missing.append(field)
    if not item.get('title'):missing.append('title')
    title=f"{schema['icon']} {text(item.get('title',''))}"
    if kind in ('movie','series','anime') and attrs.get('year'):title+=' ('+text(attrs['year'])+')'
    lines=[title]
    for field in schema['fields']:
        value=attrs.get(field)
        if field in ('servings','preparation_minutes') and attrs.get(field+'_known',field in attrs) is not True:continue
        if value not in (None,'',[],{}):lines.append(LABELS.get(field,field)+': '+text(value).replace('\n',', '))
    if kind=='recipe':
        lines+=['🥕 Ингредиенты:\n'+ingredients(attrs),'👨‍🍳 Приготовление:\n'+text(attrs.get('steps',''))]
    elif kind=='article' and not item.get('description') and attrs.get('content'):lines.append(text(attrs['content']))
    descriptions=text(item.get('description') or attrs.get('description','')) if kind!='recipe' else text(attrs.get('tips') or attrs.get('notes',''))
    sources=[]
    source_url = public_recipe_source if kind == 'recipe' else text
    for source in item.get('sources',[]):
        if isinstance(source,dict) and source.get('url'):sources.append(source_url(source['url']))
        if isinstance(source,dict) and source.get('attribution'):sources.append(text(source['attribution']))
    for field in ('source','source_url','url'):
        if attrs.get(field):sources.append(source_url(attrs[field]))
    sources+=list(attributions)
    sources=list(dict.fromkeys(s for s in sources if s))
    generated=tags_for(item,tags,policy)
    if hashtags is not None:
        if not isinstance(hashtags,list) or len(hashtags)>10 or any(not isinstance(t,str) for t in hashtags):raise ValueError('At most ten hashtags')
        unique={}
        for value in hashtags:
            tag=hashtag(value.lstrip('#'))
            if tag:unique.setdefault(unicodedata.normalize('NFKC',tag).casefold(),'#'+tag)
        generated=list(unique.values())
        if not generated:raise ValueError('At least one category hashtag required')
        canonical=tags_for(item,[],policy)[0]
        if canonical.casefold() not in {v.casefold() for v in generated}:generated=[canonical]+generated[:9]
    suffix='\n'.join(sources)+('\n' if sources else '')+' '.join(generated)
    essential='\n'.join(lines)
    warnings=[]
    if override is not None:
        if not isinstance(override,str) or not reviewed:raise ValueError('Explicit caption review required')
        # An override replaces publication prose only. Attribution/tags are owned
        # separately and cannot disappear through editing the caption text.
        essential=override.strip()
        if not essential:missing.append('caption')
    caption=essential+('\n'+descriptions if descriptions and override is None else '')+'\n\n'+suffix
    # Optional descriptions can be reduced only at complete sentence boundaries.
    # Essential recipe ingredients/steps are never shortened by this builder.
    if units(caption)>LIMIT and descriptions and override is None:
        sentence_parts=re.split(r'(?<=[.!?…])\s+',descriptions)
        kept=[]
        for sentence in sentence_parts:
            proposed=essential+'\n'+' '.join(kept+[sentence])+'\n\n'+suffix
            if units(proposed)>LIMIT:break
            kept.append(sentence)
        caption=essential+('\n'+' '.join(kept) if kept else '')+'\n\n'+suffix
        warnings.append('Optional description shortened; full record preserved')
    # Useful category/genre tags have priority over optional title-tail tags.
    while units(caption)>LIMIT and len(generated)>1:
        tail=generated.pop();caption=caption.rsplit(' '+tail,1)[0] if caption.endswith(' '+tail) else caption
        warnings.append('Optional hashtag omitted to fit caption')
    caption=caption.strip();publication_body=caption.rsplit('\n\n',1)[0] if suffix else caption;errors=[]
    if missing:errors.append('missing_essential_fields')
    if override is not None:
        required_tokens=[text(item.get('title',''))]+([text(attrs.get('year'))] if kind in ('movie','series','anime') else [text(attrs.get('author'))] if kind=='book' else [])
        if any(token.casefold() not in override.casefold() for token in required_tokens if token):errors.append('missing_caption_essential_fields')
    if units(caption)>LIMIT:errors.append('NEEDS_CAPTION_REVIEW')
    if not caption or '\x00' in caption:errors.append('invalid_caption')
    entities=[dict(type='bold',offset=0,length=units(caption.split('\n',1)[0]))] if caption else []
    if not errors:validate(caption,entities)
    return dict(mandatory_sources=sources,body=publication_body,caption=caption,entities=entities,units=units(caption),limit=LIMIT,hashtags=generated,missing=missing,errors=errors,warnings=list(dict.fromkeys(warnings)),valid=not errors,manual=override is not None,full_record_changed=False,contract='single_photo_v1',fingerprint=hashlib.sha256(json.dumps([caption,entities],ensure_ascii=False).encode()).hexdigest())
