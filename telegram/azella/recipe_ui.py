"""Private, local recipe browsing. Explicit initialization, durable scoped input/actions."""
import asyncio
import json
import sqlite3
import time
from decimal import Decimal

from aiogram import F, Router
from aiogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup
from azella_core.catalog_storage import reading, transaction
from azella.features import Features
from azella.kitchen import Kitchen
from azella.cleanup import classified
from azella.recipe_categories import declared, reliable_quick
from azella.recipes import find_by_ingredients
from azella_core.search import SearchIndex

DDL = '''CREATE TABLE IF NOT EXISTS recipe_ui_input (
 user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, mode TEXT NOT NULL,
 expires REAL NOT NULL, PRIMARY KEY(user_id,chat_id));'''
CATEGORIES = ('breakfast','lunch','dinner','snack','salad','soup','meat','fish','seafood','dessert','drink','quick','all','sauce','side','bakery','other')
LABELS = {
 'ru': ('Завтрак','Обед','Ужин','Перекус','Салаты','Супы','Мясо','Рыба','Морепродукты','Десерты','Напитки','Быстро','Все','Соусы','Гарниры','Выпечка','Без категории'),
 'lv': ('Brokastis','Pusdienas','Vakariņas','Uzkodas','Salāti','Zupas','Gaļa','Zivis','Jūras veltes','Deserti','Dzērieni','Ātri','Visas','Mērces','Piedevas','Konditoreja','Bez kategorijas'),
 'en': ('Breakfast','Lunch','Dinner','Snack','Salads','Soups','Meat','Fish','Seafood','Desserts','Drinks','Quick','All','Sauces','Side dishes','Bakery','Uncategorized')}
CATEGORY_ALIASES = {
    category: {category, *(labels[index].casefold() for labels in LABELS.values())}
    for index, category in enumerate(CATEGORIES)
    if category not in {'quick', 'all', 'other'}
}

COPY = {
 'ru': dict(title='🍳 Рецепты · каталог', search='🔎 Поиск рецепта', ingredients='🥕 По продуктам', favorites='❤️ Избранные рецепты', empty='В каталоге пока нет подходящих рецептов. Попробуй другой запрос или категорию.', prompt='Напиши название блюда.', ingredient_prompt='Напиши продукты через запятую. Покажу совпадения и недостающие продукты.', home='🏠 Главное меню', back='◀️ Рецепты', cancel='Отмена', save='❤️ Сохранить', remove='Удалить из избранного', shopping='🛒 Добавить ингредиенты в покупки', shopping_disabled='Список покупок пока выключен владельцем. Рецепт можно сохранить в избранное.', added='Добавлено в покупки ✓', saved='Сохранено ✓', stale='Кнопка устарела или принадлежит другому пользователю.', error='Не удалось открыть рецепт. Попробуй снова.', servings='Порции', steps='Приготовление', source='Источник', missing='Не хватает', more='Ещё →'),
 'en': dict(title='🍳 Recipes · local catalog', search='🔎 Find a recipe', ingredients='🥕 By ingredients', favorites='❤️ Favorite recipes', empty='No matching catalog recipes yet. Try another query or category.', prompt='Send a dish name.', ingredient_prompt='Send ingredients separated by commas. I will show matches and missing ingredients.', home='🏠 Main menu', back='◀️ Recipes', cancel='Cancel', save='❤️ Save', remove='Remove favorite', shopping='🛒 Add ingredients to shopping', shopping_disabled='Shopping lists are disabled by the owner. You can save the recipe to favorites.', added='Added to shopping ✓', saved='Saved ✓', stale='Expired button or another user.', error='Could not open the recipe. Try again.', servings='Servings', steps='Steps', source='Source', missing='Missing', more='More →'),
 'lv': dict(title='🍳 Receptes · katalogs', search='🔎 Meklēt recepti', ingredients='🥕 Pēc produktiem', favorites='❤️ Recepšu izlase', empty='Atbilstošu recepšu katalogā vēl nav. Izmēģini citu vaicājumu vai kategoriju.', prompt='Ievadi ēdiena nosaukumu.', ingredient_prompt='Ievadi produktus, atdalot ar komatu. Parādīšu atbilstības un trūkstošos produktus.', home='🏠 Galvenā izvēlne', back='◀️ Receptes', cancel='Atcelt', save='❤️ Saglabāt', remove='Dzēst no izlases', shopping='🛒 Pievienot sastāvdaļas pirkumiem', shopping_disabled='Īpašnieks ir izslēdzis pirkumu sarakstu. Recepti var saglabāt izlasē.', added='Pievienots pirkumiem ✓', saved='Saglabāts ✓', stale='Poga novecojusi vai pieder citam lietotājam.', error='Neizdevās atvērt recepti. Mēģini vēlreiz.', servings='Porcijas', steps='Pagatavošana', source='Avots', missing='Trūkst', more='Vēl →')}


def initialize(path):
    with transaction(path) as db:
        db.execute(DDL)


def input_state(path, user, chat, mode=None, consume=False):
    with transaction(path) as db:
        if mode:
            db.execute('INSERT INTO recipe_ui_input VALUES(?,?,?,?) ON CONFLICT(user_id,chat_id) DO UPDATE SET mode=excluded.mode,expires=excluded.expires', (user,chat,mode,time.time()+900))
        row=db.execute('SELECT mode FROM recipe_ui_input WHERE user_id=? AND chat_id=? AND expires>?',(user,chat,time.time())).fetchone()
        if consume:
            db.execute('DELETE FROM recipe_ui_input WHERE user_id=? AND chat_id=?',(user,chat))
        return row[0] if row else None


def declared_categories(payload):
    entries = []
    for key in ('meal', 'recipe_category', 'category_tag', 'tags', 'categories'):
        value = payload.get(key)
        if isinstance(value, str):
            entries.extend(value.replace(';', ',').split(','))
        elif isinstance(value, list):
            entries.extend(value)
    localized_tags = {entry.strip().lstrip('#').strip().casefold() for entry in entries if isinstance(entry, str)}
    return localized_tags | declared(payload)


def catalog(path, user, mode='all', query='', offset=0):
    with reading(path) as db:
        rows=[]
        for r in db.execute("SELECT * FROM items WHERE category='recipe' ORDER BY id"):
            try:payload=json.loads(r['payload'])
            except (TypeError,ValueError):continue
            if isinstance(payload,dict) and not payload.get('_studio_archived'):rows.append(dict(r))
        favorites={r[0] for r in db.execute('SELECT item_id FROM favorites WHERE user_id=?',(user,))}
    if mode=='ingredients':
        valid=[]
        for row in rows:
            try:
                payload=json.loads(row['payload']) if isinstance(row['payload'],str) else row['payload']
                if isinstance(payload,dict):valid.append(row)
            except (TypeError,ValueError):
                continue
        rows=find_by_ingredients(valid,query.split(','),limit=10000,max_limit=10000)
    elif mode=='search':
        valid=[]
        for row in rows:
            try:
                payload=json.loads(row['payload']) if isinstance(row['payload'],str) else row['payload']
                if isinstance(payload,dict):valid.append(row)
            except (TypeError,ValueError):
                continue
        rows=SearchIndex(valid).find(query,categories={'recipe'},limit=10000,max_limit=10000)
        mode='all'
    else:
        results=[]
        for row in rows:
            try:p=json.loads(row['payload'])
            except (TypeError,ValueError):continue
            if not isinstance(p,dict):continue
            if mode=='favorites' and row['id'] not in favorites:continue
            if mode == 'quick' and not reliable_quick(p):
                continue
            if mode == 'other':
                declared = declared_categories(p)
                if any(declared & aliases for aliases in CATEGORY_ALIASES.values()):
                    continue
            elif mode not in ('all', 'favorites', 'search', 'quick'):
                if not declared_categories(p) & CATEGORY_ALIASES.get(mode, {mode.casefold()}):
                    continue
            results.append(row)
        rows=results
    return rows[offset:offset+8],len(rows)


def chunks(text, limit=3800):
    # UTF-16 units are Telegram's effective limit, including emoji.
    result=[]; current=''; size=0
    for char in text:
        width=len(char.encode('utf-16-le'))//2
        if size+width>limit:
            result.append(current);current='';size=0
        current+=char;size+=width
    if current:result.append(current)
    return result or ['—']


def render_recipe(row, lang='ru', servings=None):
    lang='ru'
    c=COPY.get(lang,COPY['ru']);p=json.loads(row['payload']) if isinstance(row['payload'],str) else row['payload']
    if not isinstance(p,dict):p={}
    try:base=max(1,int(p.get('servings',1)))
    except (ValueError,TypeError):base=1
    try:
        count=Decimal(str(servings if servings is not None else base))
        if not count.is_finite() or not Decimal('0') < count <= Decimal('1000'):
            count=Decimal(base)
    except (ValueError,TypeError,ArithmeticError):
        count=Decimal(base)
    labels={
        'ru':{'preparation_minutes':'Время приготовления','meal':'Категория','description':'Описание','serving':'Подача','change':'Что можно изменить','tips':'Советы','source':'Источник','tags':'Теги'},
        'lv':{'preparation_minutes':'Pagatavošanas laiks','meal':'Kategorija','description':'Apraksts','serving':'Pasniegšana','change':'Ko var mainīt','tips':'Padomi','source':'Avots','tags':'Tēmturi'},
        'en':{'preparation_minutes':'Preparation time','meal':'Category','description':'Description','serving':'Serving','change':'Possible changes','tips':'Tips','source':'Source','tags':'Tags'},
    }.get(lang, {})
    meal_labels={
        'ru':{'breakfast':'Завтрак','lunch':'Обед','dinner':'Ужин','snack':'Перекус',
              'salad':'Салат','soup':'Суп','meat':'Мясное','fish':'Рыбное',
              'seafood':'Морепродукты','dessert':'Десерт','drink':'Напиток','quick':'Быстро'},
        'lv':{'breakfast':'Brokastis','lunch':'Pusdienas','dinner':'Vakariņas'},
        'en':{'breakfast':'Breakfast','lunch':'Lunch','dinner':'Dinner'},
    }.get(lang,{})
    display_count=format(count.normalize(),'f')
    lines=[str(row['title'])]
    if p.get('servings_known', 'servings' in p):
        lines.append(f"{c['servings']}: {display_count}")
    if p.get('preparation_minutes_known', 'preparation_minutes' in p) and p.get('preparation_minutes') not in ('',None,0,'0'):
        lines.append(f"{labels['preparation_minutes']}: {p['preparation_minutes']} мин")
    ingredients=p.get('ingredients',[])
    if not isinstance(ingredients,list):ingredients=[]
    for ingredient in ingredients:
        if not isinstance(ingredient,dict):lines.append(str(ingredient));continue
        amount=ingredient.get('amount','')
        if str(amount).strip().casefold()=='to taste':amount='по вкусу'
        if amount not in ('',None):
            try:amount=format((Decimal(str(amount))*count/Decimal(base)).normalize(),'f')
            except (ValueError,ArithmeticError):pass
        from azella.recipes import display_unit
        unit=display_unit(ingredient.get('unit',''))
        lines.append(' '.join(str(x) for x in (ingredient.get('name',''),amount,unit) if x not in ('',None)))
    # Preserve all user-supplied sections while rendering readable labels,
    # never raw JSON keys or dictionary representations.
    internal={'file_id','local_image','image_url','photo','media','original_text','raw_text','payload',
              'source','source_url','url','sources',
              'source_message_id','source_chat_id','source_topic_id','message_id','chat_id','topic_id',
              'external_id','recipe_id','item_id','id'}
    for key,value in p.items():
        if key in ('title','ingredients','ingredients_text','servings','preparation_minutes') or value in ('',None,[],{}):continue
        if key in internal or key.startswith('_studio') or key.endswith('_id') or isinstance(value,dict):continue
        label={'steps':c['steps']}.get(key,labels.get(key,key.replace('_',' ').capitalize()))
        if key=='meal':value=meal_labels.get(str(value),str(value))
        if isinstance(value,(str,int,float)) and not isinstance(value,bool):body=str(value)
        elif isinstance(value,(list,tuple)) and all(isinstance(x,(str,int,float)) and not isinstance(x,bool) for x in value):body=', '.join(map(str,value))
        else:continue
        lines.extend(['',label,body])
    return chunks('\n'.join(lines))


async def keyboard(app, message, user, rows):
    f=Features(app.store.path)
    # Retire previous recipe buttons for this actor/chat, keeping other features intact.
    def retire():
        with transaction(app.store.path) as db:
            db.execute("DELETE FROM feature_actions WHERE user_id=? AND chat_id=? AND action LIKE 'recipeui:%'",(user,message.chat.id))
    await asyncio.to_thread(retire)
    buttons=[]
    for row in rows:
        buttons.append([])
        for label,action,payload in row:
            token=await f.call('action',user,message.chat.id,message.message_thread_id or 0,message.message_id,'recipeui:'+action,payload)
            buttons[-1].append(Button(text=label,callback_data='rc2r:'+token))
    return Markup(inline_keyboard=buttons)


async def send(app, message, user, body, rows):
    sent=await classified(message.answer(body,parse_mode=None),'protected')
    await sent.edit_reply_markup(reply_markup=await keyboard(app,sent,user,rows))
    return sent


async def open_screen(app,message,actor=None,lang='ru'):
    user=actor or message.from_user.id
    if message.chat.type!='private' or message.chat.id!=user:return None
    lang='ru'; c=COPY[lang]
    from azella.companion_storage import CompanionStore
    await asyncio.to_thread(CompanionStore(app.store.path).input,user,message.chat.id,True)
    await asyncio.to_thread(input_state,app.store.path,user,message.chat.id,None,True)
    rows=[[(c['search'],'prompt',{'mode':'search','lang':lang}),(c['ingredients'],'prompt',{'mode':'ingredients','lang':lang})]]
    for n in range(0,len(CATEGORIES),2):
        rows.append([(LABELS[lang][i],'list',{'mode':CATEGORIES[i],'lang':lang}) for i in range(n,min(n+2,len(CATEGORIES)))])
    rows.extend([[(c['favorites'],'list',{'mode':'favorites','lang':lang})],[(c['home'],'home',{'lang':lang})]])
    return await send(app,message,user,c['title'],rows)


async def listing(app,m,user,p):
    lang='ru';p={**p,'lang':'ru'};c=COPY[lang];offset=p.get('offset',0)
    rows,total=await asyncio.to_thread(catalog,app.store.path,user,p.get('mode','all'),p.get('query',''),offset)
    buttons=[[(row['title'][:65],'card',{'id':row['id'],'lang':lang})] for row in rows]
    if offset > 0:
        buttons.append([('← Назад', 'list', dict(p, offset=max(0, offset - 8)))])
    if offset+8<total:buttons.append([(c['more'],'list',dict(p,offset=offset+8))])
    buttons.append([(c['back'],'back',{'lang':lang}),(c['home'],'home',{'lang':lang})])
    return await send(app,m,user,c['title'] if rows else c['empty'],buttons)


async def consume_input(app,event):
    if not event.from_user or event.chat.type!='private' or event.chat.id!=event.from_user.id or not event.text or event.text.startswith('/') or getattr(event,'document',None):return False
    mode=await asyncio.to_thread(input_state,app.store.path,event.from_user.id,event.chat.id)
    if not mode:return False
    from azella.modules import enabled
    if not await asyncio.to_thread(enabled,'recipes',app.store.path,event.chat.id):
        await event.answer('Рецепты выключены администратором');return True
    if event.text.lstrip().startswith(('{','[')):return False
    from azella.companion_ui import prefs
    lang=(await prefs(app,event.from_user.id,event.chat.id))['language']
    if event.text.casefold() in ('отмена','cancel','atcelt'):
        await open_screen(app,event,lang=lang);return True
    if len(event.text)>500:
        await event.answer(COPY[lang]['prompt']);return True
    await asyncio.to_thread(input_state,app.store.path,event.from_user.id,event.chat.id,None,True)
    await listing(app,event,event.from_user.id,{'mode':mode,'query':event.text.strip(),'lang':lang})
    return True


def install(app):
    router=Router(name='recipe_ui_rc2')
    @router.callback_query(F.data.startswith('rc2r:'))
    async def callback(c):
        m=c.message
        if not m or m.chat.type!='private' or m.chat.id!=c.from_user.id:return await c.answer(COPY['ru']['stale'],show_alert=True)
        result=await Features(app.store.path).call('consume',c.data[5:],c.from_user.id,m.chat.id,m.message_thread_id or 0,m.message_id)
        if not result:return await c.answer(COPY['ru']['stale'],show_alert=True)
        action,p=result;action=action.removeprefix('recipeui:');lang='ru';p['lang']='ru';copy=COPY[lang];user=c.from_user.id
        await c.answer()
        try:
            if action=='home':
                await asyncio.to_thread(input_state,app.store.path,user,m.chat.id,None,True)
                from azella.companion_ui import home
                return await home(app,m,actor=user)
            if action=='back':return await open_screen(app,m,user,lang)
            if action=='list':return await listing(app,m,user,p)
            if action=='prompt':
                await asyncio.to_thread(input_state,app.store.path,user,m.chat.id,p['mode'])
                return await send(app,m,user,copy['prompt'] if p['mode']=='search' else copy['ingredient_prompt'],[[(copy['cancel'],'back',{'lang':lang})]])
            def record():
                with reading(app.store.path) as db:
                    row=db.execute("SELECT * FROM items WHERE id=? AND category='recipe'",(p['id'],)).fetchone()
                    saved=bool(db.execute('SELECT 1 FROM favorites WHERE user_id=? AND item_id=?',(user,p['id'])).fetchone())
                    return dict(row) if row else None,saved
            row,saved=await asyncio.to_thread(record)
            if not row:raise ValueError('Missing recipe')
            if action in ('save','remove'):
                def favorite():
                    with transaction(app.store.path) as db:
                        if action=='save':db.execute('INSERT OR IGNORE INTO favorites VALUES(?,?)',(user,p['id']))
                        else:db.execute('DELETE FROM favorites WHERE user_id=? AND item_id=?',(user,p['id']))
                await asyncio.to_thread(favorite);saved=action=='save'
            if action=='shopping':
                if await app.store.setting('shopping_enabled','false')!='true':return await send(app,m,user,copy['shopping_disabled'],[[(copy['back'],'back',{'lang':lang})]])
                await Kitchen(app.store.path).shopping_add(user,[p['id']],p.get('servings',int(json.loads(row['payload']).get('servings',1))),c.data)
            parts=render_recipe(row,lang,p.get('servings'))
            if action=='shopping' and parts:
                parts[0]=copy['added']+'\n'+parts[0]
            sent=None
            try:
                from azella.media import MediaError, photo_for
                photo=photo_for(json.loads(row['payload']))
            except (MediaError,TypeError,ValueError):
                photo=None
            if photo and hasattr(m,'answer_photo'):
                photo_parts=chunks('\n'.join(parts),900)
                try:
                    sent=await m.answer_photo(photo,caption=photo_parts[0],parse_mode=None)
                    parts=photo_parts[1:]
                except Exception:
                    sent=None
            if not sent and parts:
                sent=await m.answer(parts[0],parse_mode=None)
                parts=parts[1:]
            for part in parts:sent=await m.answer(part,parse_mode=None)
            controls=[[(copy['remove'] if saved else copy['save'],'remove' if saved else 'save',p)]]
            recipe_payload=json.loads(row['payload'])
            if recipe_payload.get('servings_known', 'servings' in recipe_payload):
                controls.append([(f"{copy['servings']}: {n}",'card',dict(p,servings=n)) for n in (1,2,4)])
            if await app.store.setting('shopping_enabled','false')=='true':controls.append([(copy['shopping'],'shopping',p)])
            controls.append([(copy['back'],'back',{'lang':lang}),(copy['home'],'home',{'lang':lang})])
            await sent.edit_reply_markup(reply_markup=await keyboard(app,sent,user,controls))
            return sent
        except (ValueError,KeyError,TypeError,sqlite3.Error):
            return await send(app,m,user,copy['error'],[[(copy['back'],'back',{'lang':lang})]])
    app.dp.include_router(router)
