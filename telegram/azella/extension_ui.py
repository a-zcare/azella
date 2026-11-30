"""Small opt-in Telegram integration reusing Storage, Navigator and permissions."""
import asyncio
from datetime import datetime, timezone
import json
import logging
import os
import re
import shlex
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, Router, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup
from azella.cleanup import classified
from azella.features import Features, text
from azella.kitchen import Kitchen
from azella.ai_runtime import (call_ai, classify_intent, feedback, delete_user_data,
                               is_explanatory_question, is_recommendation)
from azella.guardrails import RateLimiter
from azella.substitutions import suggest as suggest_substitutions

LIMIT = RateLimiter(10,60)
INTENT={'movies':'movie','series':'series','books':'book','places':'place','recipes':'recipe'}
QUICK={'cook':('recipe','recipes'),'watch':('movie',None),'read':('book',None),'visit':('place',None),'surprise':(None,None)}


async def current_card(app, message):
    """Return only the actor's current card from their unexpired private search."""
    if not message.from_user or message.chat.type != 'private':
        return None
    user, chat = message.from_user.id, message.chat.id
    topic = getattr(message, 'message_thread_id', None) or 0
    def read():
        from azella_core.catalog_storage import reading
        with reading(app.store.path) as db:
            state = db.execute('''SELECT current_id FROM navigation_sessions
                WHERE user_id=? AND chat_id=? AND topic_id=? AND expires_at>? AND current_id IS NOT NULL
                ORDER BY rowid DESC LIMIT 1''', (user, chat, topic, datetime.now().timestamp())).fetchone()
            if not state:
                return None
            row = db.execute('SELECT * FROM items WHERE id=?', (state[0],)).fetchone()
            return dict(row) if row else None
    return await asyncio.to_thread(read)


def intent_query(question):
    stop = {
        'найди','найти','поиск','ищу','покажи','посоветуй','порекомендуй','подбери','выбери',
        'мне','что','посмотреть','посмотри','почитать','прочитать','приготовить','готовить','сходить',
        'на','вечер','сегодня','хороший','хорошую','фильм','фильмы','кино','книгу','книги','сериал',
        'место','места','рецепт','рецепты','ингредиент','ингредиенты',
        'find','search','show','recommend','suggest','watch','read','cook','visit','what','should',
        'to','the','a','an','for','tonight','movie','movies','film','book','books','series','place',
        'recipe','recipes','iesaki','atrodi','parādi','ko','skatīties','lasīt','gatavot','kur','šovakar',
    }
    return ' '.join(word for word in re.findall(r'[^\W_]+', question.casefold()) if word not in stop)[:256]


async def exact_catalog_title(app, message, question):
    """Resolve an unprefixed exact catalog title locally without invoking AI."""
    from azella_core.search import distance_one, fold
    title_key = ' '.join(re.findall(r'[^\W_]+', fold(question)))
    query_terms=re.findall(r'[^\W_]+',fold(question))
    if not title_key:
        return False
    allowed = scope_categories(app, message, message.chat.type == 'private' or await enabled(app, 'recipes'))
    if not allowed:
        return False
    rows = await app.store.search(query=question, categories=allowed, limit=30)
    for row in rows:
        try:
            payload = json.loads(row['payload'])
        except (TypeError, ValueError):
            payload = {}
        candidates = [row.get('title', ''), payload.get('original_title', '')]
        title_match=False
        for value in candidates:
            if not value:continue
            title_terms=re.findall(r'[^\W_]+',fold(value))
            if ' '.join(title_terms)==title_key:
                title_match=True;break
            if 1<=len(query_terms)<=4 and all(
                any(term==candidate or (len(term)>=3 and distance_one(term,candidate,1)) for candidate in title_terms)
                for term in query_terms
            ):
                title_match=True;break
        if title_match:
            await app.navigator.create(message, question, {row['category']})
            return True
    return False


class KitchenFlow(StatesGroup):
    pantry_input=State()


async def enabled(app,name):
    from azella.modules import enabled as module_enabled
    module={'kitchen':'recipes','mealplan':'recipes','substitutions':'recipes','shopping':'personal','ai_quick':'ai','recommendations':'library','recipe_import':'imports'}.get(name,name)
    from azella.modules import MODULES
    if module in MODULES and not await asyncio.to_thread(module_enabled,module,app.store.path):return False
    return await app.store.setting(name+'_enabled','false')=='true'
async def language(app,user):
    return 'ru'
async def reply(message,value,**kw):
    value=value if isinstance(value,str) else json.dumps(value,ensure_ascii=False,indent=2)
    return await classified(message.answer(value[:3900],parse_mode=None,**kw),'protected')


def buttons(rows):return Markup(inline_keyboard=[[Button(text=label,callback_data=data) for label,data in row] for row in rows])


def scope_categories(app,m,recipe=False):
    scope=app.category_scope(m)
    if scope=='forbidden':return set()
    if scope in ('place','book','recipe'):return {scope} if scope!='recipe' or recipe else set()
    if scope=='media':return {'movie','series'}
    return {'movie','series','book','place'}|({'recipe'} if recipe else set())


async def answer_ai(app,m,question):
    from azella.modules import enabled as module_enabled
    intent=classify_intent(question)
    module='recipes' if intent=='recipes' else 'library'
    if intent and not await asyncio.to_thread(module_enabled,module,app.store.path,m.chat.id):return await reply(m,'Этот модуль выключен администратором')
    lang=await language(app,m.from_user.id)
    if app.category_scope(m)=='forbidden':return await reply(m,text(lang,'disabled'))
    normalized = ' '.join(question.casefold().split())
    current = await current_card(app, m) if m.chat.type == 'private' else None
    if current and normalized in {'еще','ещё','more','again','vēl','atkal','сохрани','сохранить','save','saglabā'}:
        if normalized in {'сохрани','сохранить','save','saglabā'}:
            if not await asyncio.to_thread(module_enabled,'personal',app.store.path,m.chat.id):return await reply(m,'Личный раздел выключен')
            await app.store.favorite(m.from_user.id, current['id'])
            return await reply(m, {'ru':'Сохранила в избранное ✓','lv':'Saglabāts izlasē ✓','en':'Saved to favorites ✓'}[lang])
        if not await asyncio.to_thread(module_enabled,'random',app.store.path,m.chat.id) or not await asyncio.to_thread(module_enabled,'library',app.store.path,m.chat.id):return await reply(m,'Случайный выбор выключен')
        item = await app.store.random(m.from_user.id, current['category'])
        if not item:
            return await reply(m, {'ru':'Пока больше нечего предложить в этой категории.','lv':'Šajā kategorijā pagaidām nav citu ieteikumu.','en':'There are no more suggestions in this category right now.'}[lang])
        from azella.main import actions, show_item
        return await show_item(m, item, actions(item['id'], item['category']), message_type='random_result')
    if current and normalized in {'почему','why','kāpēc'}:
        question = {'ru':'Почему мне может понравиться эта запись?','lv':'Kāpēc šis ieraksts varētu man patikt?','en':'Why might I like this entry?'}[lang]
    elif current and is_explanatory_question(question):
        try:
            data=json.loads(current['payload'])
        except (TypeError,ValueError):
            data={}
        facts=[str(current.get('title') or '')]
        for key in ('year','genres','description','author','city','meal','tags'):
            value=data.get(key)
            if value:
                facts.append(f"{key}: {', '.join(map(str,value)) if isinstance(value,(list,tuple)) else str(value)}")
        question=('Visible catalog context (facts only): '+'; '.join(facts)[:450]+
                  '\nUser question: '+question)[:700]
    elif not is_explanatory_question(question) and await exact_catalog_title(app, m, question):
        return None
    from azella.tools import intent as tool_intent,registry,ToolContext
    if tool_intent(question)=='SECURITY_CHECK':
        if m.chat.type!='private':return await reply(m,text(lang,'private'))
        result=await registry.execute('security_check',{'message':question,'language':lang},ToolContext(m.from_user.id,m.chat.id,True))
        return await reply(m,result)
    if not LIMIT.allow(('ai',m.from_user.id)):
        return await reply(m,{'ru':'Слишком много запросов. Дай мне минуту перед следующим.','lv':'Pārāk daudz pieprasījumu. Uzgaidi minūti.','en':'Too many requests. Give me a minute before the next one.'}[lang])
    if not 1<=len(question.strip())<=700:return await reply(m,text(lang,'clarify'))
    if os.getenv('STUDIO_DATABASE_URL'):
        from azella.studio.recommendations import bot_answer
        if await bot_answer(app, m, question):
            return None
    intent=classify_intent(question)
    if intent:
        category=INTENT[intent]
        if category not in scope_categories(app,m,m.chat.type=='private' or await enabled(app,'recipes')):return await reply(m,text(lang,'disabled'))
        if is_recommendation(question):
            item=await app.store.random(m.from_user.id,category)
            if not item:return await reply(m,text(lang,'empty'))
            from azella.main import actions, show_item
            return await show_item(m,item,actions(item['id'],category),message_type='random_result')
        query=intent_query(question)
        rows=await app.store.search(query=query,categories={category},limit=6)
        if not rows and not query:rows=await app.store.search(categories={category},limit=6)
        if rows:
            return await app.navigator.create(m,query,{category})
        return await reply(m,text(lang,'empty'))
    if is_recommendation(question):
        return await reply(m, {'ru':'Что выбрать: фильм, сериал, книгу, рецепт или место? Напиши категорию.','lv':'Ko izvēlēties: filmu, seriālu, grāmatu, recepti vai vietu? Norādi kategoriju.','en':'What should I pick: a film, series, book, recipe or place? Tell me the category.'}[lang])
    # Multiple supported intents are clarified rather than sent to a paid model.
    if sum(classify_intent(word) is not None for word in question.split())>1:return await reply(m,text(lang,'clarify'))
    if not await enabled(app,'ai'):
        return await reply(m,{'ru':'Общение с ИИ пока выключено. Могу искать в каталоге: напиши название фильма, книги или рецепта. /menu — разделы.','lv':'AI saruna ir izslēgta. Varu meklēt katalogā. /menu','en':'AI chat is disabled. I can search the catalog for films, books or recipes. /menu'}[lang])
    from azella_core.ai_providers import configured_provider
    from azella_core.personality import Style
    try:
        kind,provider=configured_provider()
        if kind=='legacy':
            result=await call_ai(app.store,m.from_user.id,f'{m.chat.id}:{m.message_id}',question,
                                 language=lang,api_key=os.getenv('OPENAI_API_KEY',''),group_id=m.chat.id if m.chat.type!='private' else None)
        else:
            style=Style(language=lang)
            if m.chat.type=='private':
                from azella.companion_ui import prefs
                p=await prefs(app,m.from_user.id,m.chat.id)
                style=Style(bool(p['sarcasm']),bool(p['flirt']),p['ai_language'])
            result=await call_ai(app.store,m.from_user.id,f'{m.chat.id}:{m.message_id}',question,style.language,provider=provider,style=style,local=kind in ('none','ollama'),group_id=m.chat.id if m.chat.type!='private' else None)
    except (ValueError,ImportError):
        return await reply(m,{'ru':'ИИ не настроен. Поиск по каталогу доступен через /menu.','lv':'AI nav konfigurēts. Katalogs: /menu.','en':'AI is not configured. Browse the catalog with /menu.'}[lang])
    blocked_copy={
        'disabled':{'ru':'Функция AI выключена. Локальный каталог по-прежнему доступен через /menu.','lv':'MI funkcija ir izslēgta. Vietējais katalogs pieejams ar /menu.','en':'AI is off. The local catalog is still available with /menu.'},
        'unconfigured':{'ru':'AI не настроен. Поиск по каталогу работает через /menu и /search.','lv':'MI nav konfigurēts. Katalogs pieejams ar /menu un /search.','en':'AI is not configured. Catalog search is available with /menu and /search.'},
        'limit':{'ru':'Лимит запросов AI на сегодня исчерпан. Попробуй позже; каталог работает локально.','lv':'Šodienas MI pieprasījumu limits ir sasniegts. Katalogs darbojas lokāli.','en':'Today’s AI request limit has been reached. Try later; catalog search works locally.'},
        'budget':{'ru':'Дневной бюджет AI исчерпан. Внешние запросы приостановлены; каталог доступен локально.','lv':'MI dienas budžets ir izlietots. Katalogs pieejams lokāli.','en':'The AI daily budget is exhausted. External requests are paused; catalog search remains local.'},
        'timeout':{'ru':'AI не успел ответить. Попробуй ещё раз позже; каталог работает локально.','lv':'MI neatbildēja laikā. Mēģini vēlāk; katalogs darbojas lokāli.','en':'The AI request timed out. Try again later; the catalog works locally.'},
        'quota':{'ru':'Квота AI-провайдера исчерпана или временно недоступна. Каталог работает локально.','lv':'MI pakalpojuma kvota ir izlietota vai īslaicīgi nepieejama. Katalogs darbojas lokāli.','en':'The AI provider quota is exhausted or temporarily unavailable. The catalog works locally.'},
        'provider_auth':{'ru':'Провайдер AI отклонил ключ или настройки доступа. Владелец может проверить конфигурацию; ключ в чат не отправляй. Каталог работает локально.','lv':'MI pakalpojums noraidīja atslēgu vai piekļuves iestatījumus. Īpašnieks var pārbaudīt konfigurāciju; nesūti atslēgu tērzētavā. Katalogs darbojas lokāli.','en':'The AI provider rejected its key or authentication settings. The owner can check configuration; never send the key in chat. Catalog search works locally.'},
        'provider_access':{'ru':'У проекта нет доступа к этой модели или действию AI. Владелец может проверить разрешения; каталог работает локально.','lv':'Projektam nav piekļuves šim MI modelim vai darbībai. Īpašnieks var pārbaudīt atļaujas; katalogs darbojas lokāli.','en':'The project cannot access this AI model or operation. The owner can check permissions; catalog search works locally.'},
        'provider_error':{'ru':'AI-провайдер сейчас не отвечает. Попробуй позже; каталог работает.','lv':'MI pakalpojums pašlaik neatbild. Mēģini vēlāk; katalogs darbojas.','en':'The AI provider is not responding right now. Try later; the catalog is available.'},
        'duplicate':{'ru':'Этот запрос уже обрабатывался. Подожди ответ или задай новый вопрос.','lv':'Šis pieprasījums jau tika apstrādāts. Uzgaidi vai uzdod jaunu jautājumu.','en':'This request was already processed. Wait for the response or ask a new question.'},
    }
    if result.blocked:
        return await reply(m,blocked_copy.get(result.blocked,{
            'ru':'Не удалось выполнить AI-запрос. Проверь формулировку и попробуй позже; каталог доступен через /menu.',
            'lv':'Neizdevās izpildīt MI pieprasījumu. Mēģini vēlāk; katalogs pieejams ar /menu.',
            'en':'The AI request could not be completed. Try later; the catalog is available with /menu.'})[lang])
    # Preserve the PR #6 uncluttered answer UI; feedback callbacks remain valid.
    await reply(m,result.text)


class AIMessages(BaseMiddleware):
    def __init__(self,app):self.app=app
    async def __call__(self,handler,event,data):
        app=self.app
        raw=event.text or ''
        if not event.from_user or event.from_user.is_bot or not raw:
            return await handler(event,data)
        if raw.startswith('/'):
            result=await handler(event,data)
            from aiogram.dispatcher.event.bases import UNHANDLED
            if result is UNHANDLED and event.chat.type=='private':
                command=raw.split()[0]
                if '@' in command:
                    me=await event.bot.me()
                    if command.partition('@')[2].casefold()!=(me.username or '').casefold():return result
                await reply(event,'Не знаю эту команду. /help — помощь, /menu — разделы, /cancel — отмена.')
                return None
            return result
        state=data.get('state')
        if state and await state.get_state():return await handler(event,data)
        from azella.companion_ui import consume_input
        if await consume_input(app,event):return None
        from azella.tools import intent as tool_intent
        if event.chat.type=='private' and tool_intent(raw)=='SECURITY_CHECK':
            await answer_ai(app,event,raw)
            return None
        from azella.recipe_ui import consume_input as recipe_input
        if event.chat.type=='private' and await recipe_input(app,event):return None
        if event.chat.type!='private':
            from azella.recipe_ui import input_state
            mode=await asyncio.to_thread(input_state,app.store.path,event.from_user.id,event.chat.id)
            if mode=='catalog_search' or mode and mode.startswith('catalog_search:') and mode.partition(':')[2]==str(getattr(event,'message_thread_id',None) or 0):
                if raw.casefold() in ('отмена','cancel'):
                    await asyncio.to_thread(input_state,app.store.path,event.from_user.id,event.chat.id,None,True)
                    return await reply(event,'Поиск отменён.')
                if not raw.strip() or len(raw)>256:return await reply(event,'Отправь поисковую фразу от 1 до 256 символов.')
                scope=app.category_scope(event)
                if scope=='forbidden':return await reply(event,'Поиск недоступен в этой теме.')
                categories={scope} if scope in ('place','book','recipe') else {'movie','series'} if scope=='media' else {'movie','series','book','place'}
                if scope is None and await app.store.setting('recipes_enabled','false')=='true':categories.add('recipe')
                if 'recipe' in categories and event.chat.id!=getattr(app,'context_target',lambda:app.TARGET_CHAT_ID)():categories.discard('recipe')
                if scope=='recipe' and await app.store.setting('recipes_enabled','false')!='true':return await reply(event,'Поиск рецептов в этой группе выключен.')
                await asyncio.to_thread(input_state,app.store.path,event.from_user.id,event.chat.id,None,True)
                return await app.navigator.create(event,raw.strip(),categories)
        if event.chat.type!='private' and not await enabled(app,'ai'):return await handler(event,data)
        trigger=event.chat.type=='private'
        if event.chat.id==getattr(app,'context_target',lambda:app.TARGET_CHAT_ID)():
            response=event.reply_to_message
            trigger=bool(response and response.from_user and response.from_user.id==event.bot.id)
            if '@' in raw:
                me=await event.bot.me()
                tag='@'+(me.username or '')
                if me.username and re.search(re.escape(tag)+r'(?![\w])',raw,re.I):
                    trigger=True;raw=re.sub(re.escape(tag), '',raw, flags=re.I).strip()
        if trigger:
            await answer_ai(app,event,raw)
            return None
        return await handler(event,data)


def install(app):
    router=Router(name='azella_opt_in_extensions')
    service=lambda:Features(app.store.path)
    kitchen=lambda:Kitchen(app.store.path)

    async def pantry_screen(message,user,page=0):
        entries=await kitchen().pantry_list(user)
        page=max(0,min(page,max(0,(len(entries)-1)//10)))
        visible=entries[page*10:(page+1)*10]
        body='🥕 Моя кухня\n'+('\n'.join(f"• {e['name']}: {e['amount']} {e['unit']}"+(f" · до {e['expires']}" if e['expires'] else '') for e in visible) if visible else 'Пока пусто. Добавь продукты кнопкой ниже.')
        sent=await reply(message,body)
        rows=[]
        for entry in visible:
            token=await service().call('action',user,message.chat.id,message.message_thread_id,sent.message_id,'pantry_edit',{'name':entry['name'],'unit':entry['unit']})
            remove=await service().call('action',user,message.chat.id,message.message_thread_id,sent.message_id,'pantry_remove',{'name':entry['name'],'unit':entry['unit']})
            rows.append([(f"✏️ {entry['name'][:18]}",f'x:action:{token}'),('×',f'x:action:{remove}')])
        controls=[]
        if page>0:controls.append(('◀️','x:pantry:page:'+str(page-1)))
        if (page+1)*10<len(entries):controls.append(('▶️','x:pantry:page:'+str(page+1)))
        if controls:rows.append(controls)
        rows.extend([[('➕ Продукт','x:pantry:add'),('🧹 Удалить просроченное','x:pantry:expire')],
                     [('🏠 Главное меню','x:menu:home')]])
        await sent.edit_reply_markup(reply_markup=buttons(rows))
        return sent

    async def shopping_screen(message,user,offset=0):
        entries=await kitchen().shopping_list(user,offset=max(0,offset),limit=20)
        lines=[f"{e['category']} · {'✓' if e['checked'] else '□'} {e['name']}: {e['needed']} {e['unit']}" for e in entries]
        rows=[[(f"✓ {e['name'][:20]}",f"x:shop:check:{e['id']}"),(f"× {e['name'][:20]}",f"x:shop:remove:{e['id']}")] for e in entries]
        if offset>0:rows.append([('◀️','x:shop:page:'+str(max(0,offset-20)))])
        if len(entries)==20:rows.append([('Далее ▶️','x:shop:page:'+str(offset+20))])
        rows.extend([[('🧹 Очистить купленное','x:shop:clearchecked')],
                     [(text(await language(app,user),'kitchen'),'x:menu:kitchen'),('🏠 Главное меню','x:menu:home')]])
        return await reply(message,'\n'.join(lines) or 'Список покупок пуст. Добавь рецепт через карточку или /shopping add ID,ID ПОРЦИИ.',reply_markup=buttons(rows))

    @router.message(KitchenFlow.pantry_input,F.text & ~F.text.startswith('/'))
    async def pantry_text(m,state:FSMContext):
        if not m.from_user or m.chat.type!='private':return
        value=(m.text or '').strip()
        if value.startswith('/cancel'):
            await state.clear();return await reply(m,'Ввод отменён.')
        data=await state.get_data()
        parts=[part.strip() for part in value.split('|')]
        try:
            if data.get('mode')=='add' and len(parts) in (3,4):
                name,amount,unit=parts[:3];expires=parts[3] or None if len(parts)==4 else None
            elif data.get('mode')=='edit' and len(parts) in (2,3):
                name=data['name'];amount,unit=parts[:2];expires=parts[2] or None if len(parts)==3 else None
            else:raise ValueError('Invalid pantry input')
            await kitchen().pantry_set(m.from_user.id,name,amount,unit,expires)
            await state.clear()
            return await pantry_screen(m,m.from_user.id)
        except (ValueError,TypeError):
            return await reply(m,'Формат не подошёл. Для добавления: продукт | количество | единица | срок YYYY-MM-DD. Для изменения: количество | единица | срок YYYY-MM-DD. /cancel отменяет.')

    @router.message(Command('azella','recipes','recipe','ingredients','kitchen','shopping','preferences','recommend','mealplan','language','poll','event','rate','reviews','review_moderate','badges','ai_status','forget_me','recipe_import','substitute','studio_link','studio_collections','studio_add'))
    async def command(m):
        if not m.from_user:return
        lang=await language(app,m.from_user.id)
        if not LIMIT.allow(('command',m.from_user.id)):return await reply(m,text(lang,'error'))
        cmd=(m.text or '').split()[0].split('@')[0][1:]
        arg=(m.text or '').partition(' ')[2].strip()
        private=m.chat.type=='private'
        try:
            if cmd in ('studio_link','studio_collections','studio_add'):
                from azella.studio.bot_ui import command as studio_command
                return await studio_command(app,m,cmd,arg)
            if cmd=='azella':
                rows=[]
                if await enabled(app,'recipes'):
                    rows.append([(text(lang,'recipes'),'x:menu:recipes')])
                if await enabled(app,'ai_quick'):
                    rows.extend([[(text(lang,'cook'),'x:quick:cook'),(text(lang,'watch'),'x:quick:watch')],
                                 [(text(lang,'read'),'x:quick:read'),(text(lang,'visit'),'x:quick:visit')],
                                 [(text(lang,'surprise'),'x:quick:surprise')]])
                personal=[]
                if private and await enabled(app,'kitchen'):personal.append((text(lang,'kitchen'),'x:menu:kitchen'))
                if private and await enabled(app,'shopping'):personal.append((text(lang,'shopping'),'x:menu:shopping'))
                if personal:rows.append(personal)
                return await reply(m,text(lang,'hub')+'\n'+text(lang,'help'),reply_markup=buttons(rows) if rows else None)
            if cmd=='language':
                if not private:return await reply(m,text(lang,'private'))
                return await reply(m,'Azella теперь общается и показывает меню только на русском языке. Названия и оригинальные тексты записей остаются без изменений.')
            if cmd=='forget_me':
                if not private:return await reply(m,text(lang,'private'))
                if arg!='confirm':return await reply(m,'/forget_me confirm')
                await kitchen().forget(m.from_user.id)
                await service().call('forget',m.from_user.id)
                await asyncio.to_thread(delete_user_data,app.store.path,m.from_user.id)
                from azella.companion_storage import CompanionStore
                await asyncio.to_thread(CompanionStore(app.store.path).forget,m.from_user.id,m.chat.id)
                return await reply(m,text(lang,'saved'))
            required={'recipes':'recipes','recipe':'recipes','ingredients':'recipes','kitchen':'kitchen','shopping':'shopping','preferences':'recommendations','recommend':'recommendations','mealplan':'mealplan','poll':'polls','event':'events','rate':'reviews','reviews':'reviews','review_moderate':'reviews','badges':'achievements','ai_status':'ai_metrics','recipe_import':'recipe_import'}[cmd]
            if not (private and cmd in ('recipes','recipe','ingredients')) and not await enabled(app,required):return await reply(m,text(lang,'disabled'))
            if cmd in ('kitchen','shopping','preferences','recommend','mealplan','rate','badges','ai_status','forget_me','recipe_import') and not private:return await reply(m,text(lang,'private'))
            if cmd=='recipes' and private and not arg:
                from azella.recipe_ui import open_screen
                return await open_screen(app,m,lang=lang)
            if cmd=='recipes':
                if 'recipe' not in scope_categories(app,m,True):raise ValueError('Wrong topic')
                return await app.navigator.create(m,arg,{'recipe'})
            if cmd=='recipe':
                ident=int(arg);row=await app.store.get(ident)
                if not row or row['category']!='recipe' or 'recipe' not in scope_categories(app,m,True):raise ValueError('Unknown recipe')
                markup=app.actions(ident,'recipe')
                await app.show_item(m,row,markup)
                if private and await enabled(app,'shopping'):
                    sent=await reply(m,'🛒',reply_markup=None)
                    token=await service().call('action',m.from_user.id,m.chat.id,m.message_thread_id,sent.message_id,'shop',{'recipe':ident})
                    await sent.edit_reply_markup(reply_markup=buttons([[(text(lang,'shopping'),'x:action:'+token)]]))
                return
            if cmd=='ingredients':
                if 'recipe' not in scope_categories(app,m,True):raise ValueError('Wrong topic')
                if not arg:
                    if not private or not await enabled(app,'kitchen'):return await reply(m,text(lang,'private'))
                    available=[r['name'] for r in await kitchen().pantry_list(m.from_user.id)]
                else:available=[p.strip() for p in arg.split(',') if p.strip()]
                rows=await app.store.recipes_by_ingredients(available,limit=10)
                return await reply(m,'\n'.join(f"#{r['id']} {r['title']} · missing: {', '.join(r['missing_ingredients']) or '—'}" for r in rows) or text(lang,'empty'))
            if cmd=='kitchen':
                parts=[p.strip() for p in arg.split('|')]
                if not arg:return await pantry_screen(m,m.from_user.id)
                if parts[0]=='page' and len(parts)==2:return await pantry_screen(m,m.from_user.id,int(parts[1]))
                action=parts[0]
                if action=='set' and len(parts) in (4,5):await kitchen().pantry_set(m.from_user.id,*parts[1:4],expires=parts[4] if len(parts)==5 else None)
                elif action=='remove' and len(parts)==3:await kitchen().pantry_remove(m.from_user.id,*parts[1:])
                elif action=='expire':await kitchen().pantry_expire(m.from_user.id)
                elif action=='clear':await kitchen().pantry_clear(m.from_user.id)
                else:return await reply(m,'/kitchen set | name | amount | unit | YYYY-MM-DD\n/kitchen remove | name | unit\n/kitchen expire · /kitchen clear')
                return await reply(m,text(lang,'saved'))
            if cmd=='shopping':
                parts=arg.split()
                if parts and parts[0]=='add':
                    ids=[int(i) for i in parts[1].split(',')];servings=int(parts[2]) if len(parts)>2 else 1
                    await kitchen().shopping_add(m.from_user.id,ids,servings,f'{m.chat.id}:{m.message_id}')
                elif parts and parts[0]=='clearchecked':
                    await kitchen().shopping_clear_checked(m.from_user.id)
                elif parts and parts[0]=='clear':await kitchen().shopping_clear(m.from_user.id)
                offset=int(parts[1]) if len(parts)>1 and parts[0]=='page' else 0
                return await shopping_screen(m,m.from_user.id,offset)
            if cmd=='preferences':
                if not arg:return await reply(m,await kitchen().preferences_get(m.from_user.id))
                category,_,interests=arg.partition(' ')
                if category=='delete':await kitchen().preferences_delete(m.from_user.id)
                else:await kitchen().preferences_set(m.from_user.id,category,[p.strip() for p in interests.split(',') if p.strip()])
                return await reply(m,text(lang,'saved'))
            if cmd=='recommend':
                category=arg or 'recipe'
                rows=await kitchen().recommend(m.from_user.id,category,limit=10)
                if not rows:return await reply(m,text(lang,'empty')+'\n/preferences '+category+' интересы,через,запятую')
                lines=['✨ Почему Azella советует именно это:']
                for index,row in enumerate(rows,1):lines.append(f"{index}. #{row['id']} {row['title']}\n   {row.get('explanation') or 'Совпадает с вашими добровольно выбранными предпочтениями.'}")
                sent=await reply(m,'\n'.join(lines))
                row_buttons=[]
                for row in rows[:8]:
                    token=await service().call('action',m.from_user.id,m.chat.id,m.message_thread_id,sent.message_id,'recommend_open',{'item':row['id']})
                    row_buttons.append([(f"Открыть #{row['id']}",f'x:action:{token}')])
                row_buttons.append([('🏠 Главное меню','x:menu:home')])
                await sent.edit_reply_markup(reply_markup=buttons(row_buttons))
                return
            if cmd=='substitute':
                if not await enabled(app,'substitutions'):return await reply(m,text(lang,'disabled'))
                parts=[p.strip() for p in arg.split('|')]
                if len(parts)<2 or not parts[0]:return await reply(m,'/substitute ингредиент | контекст | ограничения через запятую')
                avoid=[x.strip() for x in parts[2].split(',') if x.strip()] if len(parts)>2 else []
                options=suggest_substitutions(parts[0],context=parts[1],avoid=avoid)
                if not options:return await reply(m,'Надёжной замены для этого контекста не нашла. Лучше не будем гадать на кастрюле.')
                return await reply(m,'\n\n'.join(f"↔ {o['replacement']}\nВкус: {o['taste']}\nТекстура: {o['texture']}\nКак использовать: {o['method']}\nОсторожно: {o['caution']}" for o in options))
            if cmd=='mealplan':
                options=dict(p.split('=',1) for p in shlex.split(arg)) if arg else {}
                plan=await kitchen().meal_plan(m.from_user.id,days=int(options.get('days',7)),people=int(options.get('people',1)),max_minutes=int(options['minutes']) if 'minutes' in options else None,excluded=options.get('exclude','').split(',') if options.get('exclude') else [],meals=options.get('meals','breakfast,lunch,dinner').split(','),budget=options.get('budget'))
                return await reply(m,text(lang,'plan_note')+'\n'+'\n'.join(f"{r['day']} {r['meal']}: #{r['recipe_id']} {r['title']}" for r in plan['days']))
            if cmd=='poll':
                if private or m.chat.id!=getattr(app,'context_target',lambda:app.TARGET_CHAT_ID)() or not m.is_topic_message:raise ValueError('Forum topic required')
                parts=[p.strip() for p in arg.split('|')]
                if parts[0]=='results':return await reply(m,await service().call('poll_results',int(parts[1]),m.chat.id,m.message_thread_id))
                if not await app.is_admin(m.from_user.id,m.bot,m.chat.id):raise ValueError('Admin required')
                category,title,ids,close=parts
                actual=(await app.active_topics()).get(m.message_thread_id)
                if actual!=('media' if category in ('movie','series') else category):raise ValueError('Wrong topic')
                if category not in scope_categories(app,m,await enabled(app,'recipes')):raise ValueError('Wrong topic')
                ident=await service().call('poll_create',category,title,[int(i) for i in ids.split(',')],close,m.from_user.id,m.chat.id,m.message_thread_id)
                rows=await service().call('poll_results',ident,m.chat.id,m.message_thread_id)
                return await reply(m,f'🗳 #{ident} {title}',reply_markup=buttons([[(r['title'][:50],f"x:vote:{ident}:{r['item_id']}")] for r in rows]))
            if cmd=='event':
                if private or m.chat.id!=getattr(app,'context_target',lambda:app.TARGET_CHAT_ID)() or not m.is_topic_message:raise ValueError('Forum topic required')
                if not await app.is_admin(m.from_user.id,m.bot,m.chat.id):raise ValueError('Admin required')
                if m.message_thread_id not in await app.active_topics():raise ValueError('Unknown topic')
                title,when,location,description=[p.strip() for p in arg.split('|')]
                ident=await service().call('event_create',title,when,location,description,m.from_user.id,m.chat.id,m.message_thread_id)
                return await reply(m,f'📅 #{ident} {title}\n{when} Europe/Riga\n{location}\n{description}',reply_markup=buttons([[('✓',f'x:rsvp:{ident}:yes'),('?',f'x:rsvp:{ident}:maybe'),('×',f'x:rsvp:{ident}:no')],[('⏰ opt-in',f'x:rsvp:{ident}:remind'),('🔕',f'x:rsvp:{ident}:silent')]]))
            if cmd=='rate':
                ident,score,*body=shlex.split(arg)
                await service().call('review',m.from_user.id,int(ident),int(score),' '.join(body))
                return await reply(m,text(lang,'saved'))
            if cmd=='reviews':
                if arg.startswith('delete '):await service().call('review_delete',int(arg.split()[1]),m.from_user.id);return await reply(m,text(lang,'saved'))
                return await reply(m,await service().call('reviews',int(arg)))
            if cmd=='review_moderate':
                if not await app.is_admin(m.from_user.id,m.bot,getattr(app,'context_target',lambda:app.TARGET_CHAT_ID)()):raise ValueError('Admin required')
                if not arg:return await reply(m,await service().call('review_queue'))
                ident,user,decision=arg.split()
                if decision not in ('approve','reject'):raise ValueError('Invalid decision')
                await service().call('review_decide',int(ident),int(user),decision=='approve')
                return await reply(m,text(lang,'saved'))
            if cmd=='badges':return await reply(m,await service().call('badges',m.from_user.id,enabled={'on':True,'off':False}.get(arg)))
            if cmd=='ai_status':
                if not await app.is_owner(m.from_user.id):raise ValueError('Owner required')
                metrics=await service().call('metrics')
                metrics['background_tasks']={t.get_name():('stopped' if t.done() else 'running') for t in asyncio.all_tasks() if t.get_name() in ('scheduler','cleanup','avatars','polling')}
                metrics['ai_enabled']=await enabled(app,'ai')
                external_flag=await app.store.setting('ai_external_enabled','')
                metrics['external_requests_enabled']=(external_flag=='true' or
                    (external_flag=='' and await app.store.setting('ai_paid_enabled','false')=='true'))
                return await reply(m,metrics)
            if cmd=='recipe_import':
                if not private:return await reply(m,text(lang,'private'))
                if not arg:return await reply(m,'Использование: /recipe_import https://разрешённый-сайт/рецепт')
                from azella.recipe_import import fetch_recipe_draft, render_recipe_preview, stage_recipe_import
                topics=await app.active_topics()
                recipe_topic=next((ident for ident,category in topics.items() if category=='recipe'),None)
                if recipe_topic is None:return await reply(m,'Импорт временно недоступен: не настроена тема модерации рецептов.')
                allowed_hosts=tuple(h.strip() for h in os.getenv('RECIPE_IMPORT_HOSTS','').split(',') if h.strip())
                draft=await fetch_recipe_draft(arg,allowed_hosts=allowed_hosts)
                preview=await reply(m,render_recipe_preview(draft))
                token=await asyncio.to_thread(stage_recipe_import,app.store.path,draft,user_id=m.from_user.id,chat_id=m.chat.id,
                    topic_id=m.message_thread_id or 0,preview_message_id=preview.message_id,allowed_hosts=allowed_hosts)
                await preview.edit_reply_markup(reply_markup=buttons([[('✅ Отправить модераторам','x:import:'+token),('Отмена','x:import_cancel:'+token)]]))
                return
        except (ValueError,TypeError,KeyError,IndexError,OverflowError) as exc:
            logging.getLogger(__name__).warning('Extension command failed: %s',type(exc).__name__)
            return await reply(m,text(lang,'error'))

    @router.callback_query(F.data.startswith('x:'))
    async def callback(c,state:FSMContext=None):
        if not c.message:return await c.answer('Expired',show_alert=True)
        m=c.message;lang=await language(app,c.from_user.id)
        if not LIMIT.allow(('callback',c.from_user.id)):return await c.answer(text(lang,'error'))
        parts=(c.data or '').split(':')
        try:
            family=parts[1]
            if family=='feedback':
                if not await enabled(app,'ai'):raise ValueError('Disabled')
                ok=await asyncio.to_thread(feedback,app.store.path,c.from_user.id,int(parts[2]),int(parts[3]))
                return await c.answer(text(lang,'saved') if ok else text(lang,'stale'))
            if family=='import':
                if m.chat.type!='private' or not await enabled(app,'recipe_import'):raise ValueError('Disabled')
                if len(parts)!=3:raise ValueError('Invalid import action')
                if parts[2]=='cancel':
                    await m.edit_reply_markup(reply_markup=None)
                    return await c.answer('Черновик отменён')
                topics=await app.active_topics()
                recipe_topic=next((ident for ident,category in topics.items() if category=='recipe'),None)
                if recipe_topic is None:return await c.answer('Нет темы модерации рецептов',show_alert=True)
                from azella.recipe_import import confirm_recipe_import
                ident=await asyncio.to_thread(confirm_recipe_import,app.store.path,parts[2],user_id=c.from_user.id,chat_id=m.chat.id,
                    topic_id=m.message_thread_id or 0,preview_message_id=m.message_id,
                    submission_topic_id=recipe_topic,active_recipe_topic_id=recipe_topic)
                if not ident:return await c.answer(text(lang,'stale'),show_alert=True)
                await m.edit_reply_markup(reply_markup=None)
                for admin_id in app.ADMINS:
                    try:await c.bot.send_message(admin_id,f'🍲 Новая заявка на рецепт #{ident}. Проверьте через /review.',reply_markup=buttons([[('🔍 Проверить',f'mod:check:{ident}')],[('✅ Одобрить',f'mod:approve:{ident}'),('❌ Отклонить',f'mod:reject:{ident}')]]))
                    except Exception:pass
                return await c.answer('Отправлено на модерацию ✓')
            if family=='import_cancel':
                if m.chat.type!='private' or not await enabled(app,'recipe_import'):raise ValueError('Disabled')
                if len(parts)!=3:raise ValueError('Invalid cancellation')
                action=await service().call('consume',parts[2],c.from_user.id,m.chat.id,m.message_thread_id,m.message_id)
                if not action or action[0]!='recipe_import':return await c.answer(text(lang,'stale'),show_alert=True)
                await m.edit_reply_markup(reply_markup=None)
                return await c.answer('Черновик отменён')
            if family=='action':
                if m.chat.type!='private':raise ValueError('Private data only')
                action=await service().call('consume',parts[2],c.from_user.id,m.chat.id,m.message_thread_id,m.message_id)
                if not action:return await c.answer(text(lang,'stale'),show_alert=True)
                kind,payload=action
                if kind=='shop':
                    if not await enabled(app,'shopping'):raise ValueError('Disabled')
                    await kitchen().shopping_add(c.from_user.id,[payload['recipe']],1,parts[2])
                elif kind=='recommend_open':
                    if not await enabled(app,'recommendations'):raise ValueError('Disabled')
                    row=await app.store.get(int(payload['item']))
                    if not row or row['category'] not in scope_categories(app,m,await enabled(app,'recipes')):raise ValueError('Wrong topic')
                    return await app.show_item(m,row,app.actions(row['id'],row['category']))
                elif kind in ('pantry_edit','pantry_remove'):
                    if not await enabled(app,'kitchen'):raise ValueError('Disabled')
                    if kind=='pantry_remove':
                        await kitchen().pantry_remove(c.from_user.id,payload['name'],payload['unit'])
                        await c.answer(text(lang,'saved'))
                        return await pantry_screen(m,c.from_user.id)
                    if state is None:raise ValueError('Input state unavailable')
                    await state.set_state(KitchenFlow.pantry_input)
                    await state.update_data(mode='edit',name=payload['name'],unit=payload['unit'])
                    await c.answer()
                    return await reply(m,'Новое количество | единица | срок YYYY-MM-DD. /cancel отменяет.')
                else:raise ValueError('Unknown action')
            elif family=='shop':
                if m.chat.type!='private' or not await enabled(app,'shopping'):raise ValueError('Disabled')
                if parts[2]=='clearchecked':
                    await kitchen().shopping_clear_checked(c.from_user.id);await c.answer(text(lang,'saved'))
                    return await shopping_screen(m,c.from_user.id)
                if parts[2]=='page':
                    await c.answer();return await shopping_screen(m,c.from_user.id,int(parts[3]))
                method=kitchen().shopping_check if parts[2]=='check' else kitchen().shopping_remove if parts[2]=='remove' else None
                if method is None:raise ValueError('Unknown action')
                await method(c.from_user.id,int(parts[3]))
            elif family=='pantry':
                if m.chat.type!='private' or not await enabled(app,'kitchen'):raise ValueError('Disabled')
                if parts[2]=='page':
                    await c.answer();return await pantry_screen(m,c.from_user.id,int(parts[3]))
                if parts[2]=='expire':
                    await kitchen().pantry_expire(c.from_user.id)
                    await c.answer(text(lang,'saved'));return await pantry_screen(m,c.from_user.id)
                if parts[2]=='add':
                    if state is None:raise ValueError('Input state unavailable')
                    await state.set_state(KitchenFlow.pantry_input);await state.update_data(mode='add')
                    await c.answer()
                    return await reply(m,'Продукт | количество | единица | срок YYYY-MM-DD. /cancel отменяет.')
                raise ValueError('Unknown pantry action')
            elif family=='vote':
                if not await enabled(app,'polls') or m.chat.id!=getattr(app,'context_target',lambda:app.TARGET_CHAT_ID)():raise ValueError('Disabled')
                await service().call('poll_vote',int(parts[2]),c.from_user.id,int(parts[3]),m.chat.id,m.message_thread_id,current_scope=(await app.active_topics()).get(m.message_thread_id))
            elif family=='rsvp':
                if not await enabled(app,'events') or m.chat.id!=getattr(app,'context_target',lambda:app.TARGET_CHAT_ID)() or m.message_thread_id not in await app.active_topics():raise ValueError('Disabled')
                answer=parts[3];reminder=None
                if answer in ('remind','silent'):
                    if not await enabled(app,'reminders'):raise ValueError('Disabled')
                    reminder=answer=='remind';answer='yes'
                counts=await service().call('rsvp',int(parts[2]),c.from_user.id,answer,m.chat.id,m.message_thread_id,reminder=reminder)
                return await c.answer(str(counts)[:180])
            elif family=='quick':
                if not await enabled(app,'ai_quick'):raise ValueError('Disabled')
                key=parts[2]
                if key=='shopping':
                    if m.chat.type!='private' or not await enabled(app,'shopping'):raise ValueError('Private shopping list required')
                    entries=await kitchen().shopping_list(c.from_user.id,limit=20)
                    body='\n'.join(f"{e['category']} · {'✓' if e['checked'] else '□'} {e['name']}: {e['needed']} {e['unit']}" for e in entries)
                    await c.answer()
                    return await reply(m,body or '/shopping add ID,ID SERVINGS')
                category,flag=QUICK[key]
                allowed=scope_categories(app,m,await enabled(app,'recipes'))
                if category and category not in allowed:raise ValueError('Wrong topic')
                await c.answer()
                # Navigator binds to callback actor, not the author (the bot) of the menu.
                proxy=m.model_copy(update={'from_user':c.from_user})
                proxy=proxy.as_(c.bot)
                return await app.navigator.create(proxy,'',{category} if category else allowed)
            elif family=='menu':
                key=parts[2]
                if key=='home':
                    if m.chat.type!='private':raise ValueError('Private menu')
                    from azella.companion_ui import home
                    await c.answer()
                    return await home(app,m,actor=c.from_user.id,edit=True)
                    rows=[]
                    if await enabled(app,'recipes'):rows.append([(text(lang,'recipes'),'x:menu:recipes')])
                    if await enabled(app,'ai_quick'):rows.extend([[(text(lang,'cook'),'x:quick:cook'),(text(lang,'watch'),'x:quick:watch')],[(text(lang,'read'),'x:quick:read'),(text(lang,'visit'),'x:quick:visit')]])
                    personal=[]
                    if await enabled(app,'kitchen'):personal.append((text(lang,'kitchen'),'x:menu:kitchen'))
                    if await enabled(app,'shopping'):personal.append((text(lang,'shopping'),'x:menu:shopping'))
                    if personal:rows.append(personal)
                    await c.answer()
                    return await reply(m,text(lang,'hub')+'\n'+text(lang,'help'),reply_markup=buttons(rows))
                if key=='recipes':
                    if (m.chat.type!='private' and not await enabled(app,'recipes')) or 'recipe' not in scope_categories(app,m,True):raise ValueError('Disabled')
                    await c.answer()
                    proxy=m.model_copy(update={'from_user':c.from_user}).as_(c.bot)
                    return await app.navigator.create(proxy,'',{'recipe'})
                if m.chat.type!='private':raise ValueError('Private data only')
                if key=='kitchen':
                    if not await enabled(app,'kitchen'):raise ValueError('Disabled')
                    await c.answer()
                    return await pantry_screen(m,c.from_user.id)
                elif key=='shopping':
                    if not await enabled(app,'shopping'):raise ValueError('Disabled')
                    await c.answer()
                    return await shopping_screen(m,c.from_user.id)
                else:raise ValueError('Unknown menu action')
                await c.answer()
                return await reply(m,body or ('/kitchen set | name | amount | unit' if key=='kitchen' else '/shopping add ID,ID SERVINGS'))
            else:raise ValueError('Unknown button')
            await c.answer(text(lang,'saved'))
        except (ValueError,TypeError,KeyError,IndexError,OverflowError) as exc:
            logging.getLogger(__name__).warning('Extension callback failed: %s',type(exc).__name__)
            await c.answer(text(lang,'error'),show_alert=True)

    @router.callback_query(F.data.startswith('azs:'))
    async def studio_signed_callback(c):
        from azella.studio.bot_actions import callback
        return await callback(app,c)

    @router.callback_query(F.data.startswith('v1:'))
    async def companion_callback(c,state:FSMContext):
        from azella.companion_ui import callback
        return await callback(app,c,state)

    app.dp.include_router(router)
    app.dp.message.outer_middleware(AIMessages(app))
    return router
