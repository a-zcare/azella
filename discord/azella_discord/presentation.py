"""Pure Discord card contract, reused offline by Studio and delivery validation.

This module imports no Gateway SDK, HTTP client, database, or provider.
"""
COLORS={'recipe':0xD88B43,'place':0x4F9879,'book':0x8B79B9,'movie':0x567AC0,'series':0x567AC0,'anime':0xC67CA3,'article':0x6B909C}
LABELS={'recipe':'Рецепт','place':'Место','book':'Книга','movie':'Фильм','series':'Сериал','anime':'Аниме','article':'Статья'}

class CardLimitError(ValueError):pass

def units(value):return len(value.encode('utf-16-le'))//2

def text(value):
    if isinstance(value,str):return value
    if isinstance(value,list):return '\n'.join(text(x) for x in value)
    if isinstance(value,dict):return ' · '.join(str(k)+': '+text(v) for k,v in value.items())
    return str(value)

def build(record,*,image=False):
    title=record.get('title','');description=record.get('description','');kind=record.get('category','')
    if not isinstance(title,str) or not title or not isinstance(description,str) or units(title)>256 or units(description)>4096:raise CardLimitError('Сократите заголовок до 256 и описание до 4096 символов в Studio.')
    author='AZELLA · '+LABELS.get(kind,kind);fields=[]
    if units(author)>256:raise CardLimitError('Название категории превышает лимит Discord.')
    for key,value in record.get('metadata',{}).items():
        if value in (None,'',[],{}):continue
        value=text(value);part=0
        while value:
            cut=min(len(value),1024)
            while units(value[:cut])>1024:cut-=1
            if cut<len(value):
                line=value.rfind('\n',0,cut)
                if line>0:cut=line+1
            label=key.replace('_',' ').title();part+=1
            if part>1:label+=' · '+str(part)
            if units(label)>256 or len(fields)>=25:raise CardLimitError('Карточка превышает допустимые поля Discord. Отредактируйте её в Studio.')
            fields.append({'name':label,'value':value[:cut],'inline':key in ('year','author','country','city','servings')});value=value[cut:]
    tags=' · '.join(record.get('tags',[]))
    if tags:
        if units(tags)>1024 or len(fields)>=25:raise CardLimitError('Список тегов превышает лимит Discord.')
        fields.append({'name':'Теги','value':tags,'inline':False})
    footer='Azella · '+str(record['id'])+' · r'+str(record['revision'])
    if sum(units(x) for x in [title,description,author,footer,*[v for f in fields for v in (f['name'],f['value'])]])>6000:raise CardLimitError('Карточка превышает 6000 символов. Существенный текст не сокращался; исправьте запись в Studio.')
    result={'type':'rich','title':title,'description':description,'color':COLORS.get(kind,0x6B909C),'author':{'name':author},'fields':fields,'footer':{'text':footer}}
    if image:result['image']={'url':'attachment://azella.webp'}
    return result
