"""Private command-free navigation. Uses existing catalog and moderation flows."""
import asyncio
import hashlib
from azella.features import Features
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup
from azella.cleanup import classified
from azella.companion_storage import CompanionStore
from azella.digital_safety import analyze, render

COPY={
'ru': dict(watch='🎬 Смотреть',read='📚 Читать',cook='🍳 Рецепты',places='📍 Места',search='🔎 Найти',mine='❤️ Моё',settings='⚙️ Настройки',home='🏠 Главное меню',cancel='Отмена',hello='Я Azella — виртуальная помощница с характером. Помогу выбрать фильм, книгу, рецепт или место.\n\nМожешь просто написать мне. Если внешний ИИ включён, ему передаются только текущий вопрос и сведения открытой карточки, если вопрос о ней, а также настройки тона. Переписка и предпочтения не отправляются.',choose='Выбери раздел или напиши вопрос.',find='Напиши название, жанр, город или ингредиент.',safety='🛡 Проверить сообщение',safety_input='Пришли текст подозрительного сообщения. Проверю его локально, без открытия ссылок и внешнего ИИ.',favorites='⭐ Избранное',history='👁 Мои отметки',memory='🧠 Память',export='📤 Мои настройки',forget='Удалить память и настройки',confirm='Подтвердить удаление',language='Язык меню',ai_language='Язык ответов ИИ',sarcasm='Сарказм',flirt='Флирт',memory_enabled='Личная память',on='Вкл.',off='Выкл.',saved='Сохранено ✓',empty='Пока пусто.',memory_note='Сохраняются только предпочтения, которые ты введёшь сам, на срок до 90 дней. Переписка не сохраняется и память не отправляется внешнему ИИ.',interests='Мои интересы',food_preferences='Предпочтения в еде',memory_input='Напиши предпочтения (до 500 символов). Не отправляй пароли и другие секреты.',disabled='Раздел пока выключен владельцем.',cleared='Память и настройки удалены.',error='Не удалось выполнить действие. Попробуй ещё раз.'),
'en': dict(watch='🎬 Watch',read='📚 Read',cook='🍳 Recipes',places='📍 Places',search='🔎 Find',mine='❤️ My space',settings='⚙️ Settings',home='🏠 Main menu',cancel='Cancel',hello='I am Azella, a virtual assistant with personality. I can help you pick a film, book, recipe or place.\n\nJust send me a message. If external AI is enabled, your current question, visible details of an open card when relevant, your selected reply language, and tone settings are sent to the provider. Conversations, interests and food preferences are not sent.',choose='Choose a section or send a question.',find='Send a title, genre, city or ingredient.',safety='🛡 Check a message',safety_input='Send suspicious message text. I will check it locally without opening links or external AI.',favorites='⭐ Favorites',history='👁 My marks',memory='🧠 Memory',export='📤 My settings',forget='Delete memory and settings',confirm='Confirm deletion',language='Menu language',ai_language='AI reply language',sarcasm='Sarcasm',flirt='Flirting',memory_enabled='Personal memory',on='On',off='Off',saved='Saved ✓',empty='Nothing here yet.',memory_note='Only preferences you explicitly enter are saved, for up to 90 days. Conversations are not saved and memory is not sent to external AI.',interests='My interests',food_preferences='Food preferences',memory_input='Enter preferences (up to 500 characters). Do not send passwords or secrets.',disabled='The owner has disabled this section.',cleared='Memory and settings deleted.',error='Could not complete this action. Try again.'),
'lv': dict(watch='🎬 Skatīties',read='📚 Lasīt',cook='🍳 Receptes',places='📍 Vietas',search='🔎 Atrast',mine='❤️ Mans',settings='⚙️ Iestatījumi',home='🏠 Galvenā izvēlne',cancel='Atcelt',hello='Es esmu Azella — virtuāla palīdze ar raksturu. Palīdzēšu izvēlēties filmu, grāmatu, recepti vai vietu.\n\nVari vienkārši rakstīt man. Ja ārējais MI ir ieslēgts, pakalpojuma sniedzējam nosūta tavu pašreizējo jautājumu, atvērtās kartītes redzamo informāciju (ja jautājums ir par to), izvēlēto atbilžu valodu un toņa iestatījumus. Sarunas, intereses un ēdiena preferences netiek nosūtītas.',choose='Izvēlies sadaļu vai uzraksti jautājumu.',find='Ievadi nosaukumu, žanru, pilsētu vai sastāvdaļu.',safety='🛡 Pārbaudīt ziņojumu',safety_input='Atsūti aizdomīga ziņojuma tekstu. Pārbaudīšu lokāli bez saišu atvēršanas un ārējā MI.',favorites='⭐ Izlase',history='👁 Manas atzīmes',memory='🧠 Atmiņa',export='📤 Mani iestatījumi',forget='Dzēst atmiņu un iestatījumus',confirm='Apstiprināt dzēšanu',language='Izvēlnes valoda',ai_language='MI atbilžu valoda',sarcasm='Sarkasms',flirt='Flirts',memory_enabled='Personīgā atmiņa',on='Iesl.',off='Izsl.',saved='Saglabāts ✓',empty='Pagaidām tukšs.',memory_note='Tiek glabātas tikai paša ievadītās preferences līdz 90 dienām. Sarunas netiek saglabātas un atmiņa netiek nosūtīta ārējam MI.',interests='Manas intereses',food_preferences='Ēdiena preferences',memory_input='Ievadi preferences (līdz 500 rakstzīmēm). Nesūti paroles vai noslēpumus.',disabled='Īpašnieks ir izslēdzis šo sadaļu.',cleared='Atmiņa un iestatījumi izdzēsti.',error='Darbība neizdevās. Mēģini vēlreiz.')}


def markup(rows):
    return Markup(inline_keyboard=[[Button(text=label,callback_data='v1:'+action) for label,action in row] for row in rows])


def home_markup(lang='ru'):
    c=COPY['ru']
    result=markup([[(c['watch'],'watch'),(c['read'],'read')],[(c['cook'],'cook'),(c['places'],'places')],[(c['search'],'search'),(c['mine'],'mine')],[(c['settings'],'settings')]])
    result.inline_keyboard.append([Button(text='🗂 Заметки и задачи',callback_data='hub:page:0')])
    result.inline_keyboard.insert(2,[Button(text='🎲 Случайное',callback_data='v1:random')])
    result.inline_keyboard.insert(3,[Button(text='🎲 Чем заняться?',callback_data='v1:activity'),Button(text='🤔 Да / нет / возможно',callback_data='v1:decision')])
    return result


async def owner_check(app,user):
    check=getattr(app,'is_owner',None)
    return bool(check and await check(user))


async def prefs(app,user,chat):
    return await asyncio.to_thread(CompanionStore(app.store.path).preferences,user,chat)


async def screen(message,body,buttons,edit=False):
    if edit and not message.photo:
        try:return await classified(message.edit_text(body,reply_markup=buttons,parse_mode=None),'protected')
        except TelegramBadRequest as exc:
            if 'message is not modified' in str(exc).lower():return None
    return await classified(message.answer(body,reply_markup=buttons,parse_mode=None),'protected')


async def home_screen(app,message,body,buttons,edit=False):
    """Keep one home menu per private chat and register it for safe editing."""
    if edit and not message.photo:
        try:
            return await classified(message.edit_text(body,reply_markup=buttons,parse_mode=None),'menu')
        except TelegramBadRequest as exc:
            if 'message is not modified' in str(exc).lower(): return None
    manager=getattr(app,'cleanup_manager',None)
    previous=await manager.latest_menu(message.chat.id,None) if manager else None
    if previous:
        try:
            return await classified(message.bot.edit_message_text(body,chat_id=message.chat.id,
                message_id=previous,reply_markup=buttons,parse_mode=None),'menu')
        except TelegramBadRequest as exc:
            if 'message is not modified' in str(exc).lower(): return None
    return await classified(message.answer(body,reply_markup=buttons,parse_mode=None),'menu')


async def home(app,message,*,welcome=False,actor=None,edit=False):
    user=actor or message.from_user.id
    from azella.recipe_ui import input_state
    await asyncio.to_thread(input_state,app.store.path,user,message.chat.id,None,True)
    await asyncio.to_thread(CompanionStore(app.store.path).input,user,message.chat.id,True)
    p=await prefs(app,user,message.chat.id)
    c=COPY[p['language']]
    from azella.modules import callback_module,enabled
    markup=home_markup(p['language']);rows=[]
    for row in markup.inline_keyboard:
        visible=[]
        for button in row:
            module=callback_module(button.callback_data or '')
            if not module or await asyncio.to_thread(enabled,module,app.store.path,message.chat.id):visible.append(button)
        if visible:rows.append(visible)
    markup.inline_keyboard=rows
    from azella.workspace_menu import render as workspace_markup
    markup=await workspace_markup(app,message,user) or markup
    if message.chat.type=='private' and await owner_check(app,user):
        from azella.owner_panel import entry_button
        markup=Markup(inline_keyboard=[*markup.inline_keyboard,[entry_button()]])
    return await home_screen(app,message,c['hello'] if welcome else c['choose'],markup,edit)


async def settings_screen(app,message,*,actor=None,edit=False):
    user=actor or message.from_user.id
    p=await prefs(app,user,message.chat.id);copy=COPY[p['language']]
    rows=[]
    for key in ('sarcasm','flirt','memory_enabled'):
        rows.append([(copy[key]+': '+copy['on' if p[key] else 'off'],'set:'+key+':'+str(1-p[key]))])
    rows.extend([[(copy['safety'],'safety'),(copy['memory'],'memory')],[(copy['home'],'home')]])
    buttons=markup(rows)
    if message.chat.type=='private' and await owner_check(app,user):
        from azella.owner_panel import entry_button
        buttons.inline_keyboard.insert(-1,[entry_button()])
    return await screen(message,copy['settings'],buttons,edit)


async def callback(app,c,state=None):
    m=c.message
    if not m or m.chat.type!='private' or m.chat.id!=c.from_user.id:
        return await c.answer('Private chat required',show_alert=True)
    db=CompanionStore(app.store.path);user=c.from_user.id;chat=m.chat.id
    p=await prefs(app,user,chat);copy=COPY[p['language']]
    parts=(c.data or '').split(':');action=parts[1] if len(parts)>1 else ''
    back=markup([[(copy['home'],'home')]])
    try:
        if action=='random':
            await c.answer()
            return await screen(m,'Что предложить?',app.random_markup(recipes=True),True)
        if action in ('activity','decision'):
            await c.answer()
            return await app.roll_chance(m,user,action)
        if action in ('home','cancel'):
            await asyncio.to_thread(db.input,user,chat,True)
            if state:await state.clear()
            await c.answer()
            return await home(app,m,actor=user,edit=True)
        if action in ('watch','read','cook','places'):
            categories={'watch':{'movie','series'},'read':{'book'},'cook':{'recipe'},'places':{'place'}}[action]
            if action=='cook':
                from azella.recipe_ui import open_screen
                await c.answer()
                return await open_screen(app,m,actor=user,lang=p['language'])
            await c.answer()
            proxy=m.model_copy(update={'from_user':c.from_user}).as_(c.bot)
            return await app.navigator.create(proxy,'',categories)
        if action in ('search','safety','interests','food_preferences'):
            if action in ('interests','food_preferences') and not p['memory_enabled']:
                return await c.answer(copy['disabled'],show_alert=True)
            await asyncio.to_thread(db.set_input,user,chat,action)
            await c.answer()
            return await screen(m,copy['find'] if action=='search' else copy['safety_input'] if action=='safety' else copy['memory_input'],markup([[(copy['cancel'],'cancel')]]),True)
        if action=='mine':
            rows=[[(copy['favorites'],'favorites'),(copy['history'],'history')],[(copy['memory'],'memory')],[(copy['home'],'home')]]
            await c.answer();return await screen(m,copy['mine'],markup(rows),True)
        if action in ('favorites','history'):
            rows=await app.store.list_user('favorites' if action=='favorites' else 'statuses',user)
            await c.answer()
            proxy=m.model_copy(update={'from_user':c.from_user}).as_(c.bot)
            categories={'movie','series','book','place'}
            categories.add('recipe')
            return await app.navigator.create(proxy,'',categories,item_ids={row['id'] for row in rows})
        if action in ('settings','set'):
            if action=='set':
                if len(parts)!=4:raise ValueError('Invalid preference')
                key,value=parts[2:]
                if key in ('language','ai_language') and value!='ru':
                    return await c.answer('Интерфейс и ответы Azella доступны только на русском языке.',show_alert=True)
                await asyncio.to_thread(db.configure,user,chat,key,value if key in ('language','ai_language') else int(value))
                p=await prefs(app,user,chat);copy=COPY[p['language']]
            await c.answer()
            return await settings_screen(app,m,actor=user,edit=True)
        if action=='memory':
            memories=await asyncio.to_thread(db.memories,user,chat)
            body=copy['memory_note']+'\n\n'+('\n'.join(copy[r['key']]+': '+r['value'] for r in memories) or copy['empty'])
            rows=[]
            if p['memory_enabled']:rows.append([(copy['interests'],'interests'),(copy['food_preferences'],'food_preferences')])
            rows.extend([[(copy['export'],'export')],[(copy['forget'],'forget')],[(copy['home'],'home')]])
            await c.answer();return await screen(m,body,markup(rows),True)
        if action=='export':
            body=await asyncio.to_thread(db.export,user,chat)
            await c.answer();return await screen(m,body,back,True)
        if action=='forget':
            snapshot=await asyncio.to_thread(db.export,user,chat)
            token=await Features(app.store.path).call('action',user,chat,m.message_thread_id,m.message_id,'companion_forget',{'digest':hashlib.sha256(snapshot.encode()).hexdigest()})
            await c.answer();return await screen(m,copy['forget']+'?',markup([[(copy['confirm'],'forget_yes:'+token)],[(copy['cancel'],'cancel')]]),True)
        if action=='forget_yes':
            if len(parts)!=3:raise ValueError('Missing confirmation')
            claimed=await Features(app.store.path).call('consume',parts[2],user,chat,m.message_thread_id,m.message_id)
            snapshot=await asyncio.to_thread(db.export,user,chat)
            if not claimed or claimed[0]!='companion_forget' or claimed[1]['digest']!=hashlib.sha256(snapshot.encode()).hexdigest():raise ValueError('Expired or changed confirmation')
            await asyncio.to_thread(db.forget,user,chat)
            await c.answer();return await screen(m,copy['cleared'],home_markup(p['language']),True)
        raise ValueError('Unknown button')
    except (ValueError,PermissionError,KeyError,IndexError):
        return await c.answer(copy['error'],show_alert=True)


async def consume_input(app,message):
    if message.chat.type!='private' or not message.from_user:return False
    user=message.from_user.id;chat=message.chat.id
    db=CompanionStore(app.store.path)
    kind=await asyncio.to_thread(db.input,user,chat)
    if not kind:return False
    p=await prefs(app,user,chat);copy=COPY[p['language']]
    value=(message.text or '').strip()
    try:
        if kind=='search':
            if not 1<=len(value)<=256:raise ValueError('Invalid search')
            categories={'movie','series','book','place'}
            categories.add('recipe')
            await app.navigator.create(message,value,categories)
        elif kind=='safety':
            body=render(analyze(value),p['language'])
            await screen(message,body,home_markup(p['language']))
        else:
            await asyncio.to_thread(db.remember,user,chat,kind,value)
            await screen(message,copy['saved'],home_markup(p['language']))
        await asyncio.to_thread(db.input,user,chat,True)
    except (ValueError,PermissionError):
        await screen(message,copy['error'],markup([[(copy['cancel'],'cancel')]]))
    return True
