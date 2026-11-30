"""Actor-bound, expiring catalog browsing. Never edits catalog publications."""
import asyncio
import json
import secrets
import time

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from aiogram.exceptions import TelegramBadRequest
from azella.cleanup import classified
from azella_core.core import card, LABELS
from azella.media import photo_for, MediaError, excerpt

DDL='''CREATE TABLE IF NOT EXISTS navigation_sessions (
token TEXT PRIMARY KEY,user_id INTEGER NOT NULL,chat_id INTEGER NOT NULL,
topic_id INTEGER NOT NULL,message_id INTEGER NOT NULL,query TEXT NOT NULL,
categories TEXT NOT NULL,filters TEXT NOT NULL,results TEXT NOT NULL,
page INTEGER NOT NULL DEFAULT 0,current_id INTEGER,expires_at REAL NOT NULL,
last_click REAL NOT NULL DEFAULT 0)'''
PAGE_SIZE=6


# Card payloads retain their original language; navigation follows private preferences.
COPY = {
    'ru': dict(results='🔎 Результаты: {count} · страница {page}/{pages}', empty='🔎 Ничего не найдено. Попробуй другое название, жанр или город.', back='◀️ Назад', next='Далее ▶️', all='Все категории', home='🏠 Главное меню', favorite='⭐ В избранное', done='👁 Отметить', shopping='🛒 В список покупок', previous_item='◀️ Предыдущая', next_item='Следующая ▶️', results_back='Назад к результатам', saved='Сохранено ✓', busy='Слишком много активных поисков. Продолжи один из открытых результатов.'),
    'en': dict(results='🔎 Results: {count} · page {page}/{pages}', empty='🔎 Nothing found. Try another title, genre or city.', back='◀️ Back', next='Next ▶️', all='All categories', home='🏠 Main menu', favorite='⭐ Save to favorites', done='👁 Mark as done', shopping='🛒 Add to shopping list', previous_item='◀️ Previous', next_item='Next ▶️', results_back='Back to results', saved='Saved ✓', busy='Too many active searches. Continue one of your open results.'),
    'lv': dict(results='🔎 Rezultāti: {count} · lapa {page}/{pages}', empty='🔎 Nekas nav atrasts. Izmēģini citu nosaukumu, žanru vai pilsētu.', back='◀️ Atpakaļ', next='Tālāk ▶️', all='Visas kategorijas', home='🏠 Galvenā izvēlne', favorite='⭐ Saglabāt izlasē', done='👁 Atzīmēt kā pabeigtu', shopping='🛒 Pievienot pirkumu sarakstam', previous_item='◀️ Iepriekšējā', next_item='Nākamā ▶️', results_back='Atpakaļ uz rezultātiem', saved='Saglabāts ✓', busy='Pārāk daudz aktīvu meklējumu. Turpini kādu no atvērtajiem rezultātiem.'),
}
CATEGORY_LABELS = {
    'ru': LABELS,
    'en': dict(movie='Films', series='Series', book='Books', recipe='Recipes', place='Places'),
    'lv': dict(movie='Filmas', series='Seriāli', book='Grāmatas', recipe='Receptes', place='Vietas'),
}


class Navigator:
    def __init__(self,store):
        self.store=store
        self.lock=asyncio.Lock()

    async def language(self, state):
        return 'ru'

    async def purge(self):
        async with self.lock:
            await self.store.db.execute('DELETE FROM navigation_sessions WHERE expires_at<=?',(time.time(),))
            await self.store.db.execute('DELETE FROM avatar_gallery WHERE expires_at<=?',(time.time(),))
            await self.store.db.commit()

    async def create(self,message,query='',categories=None,filters=None,*,item_ids=None):
        from azella.modules import enabled
        if not await asyncio.to_thread(enabled,'library',self.store.path,message.chat.id):
            return await classified(message.answer('Библиотека выключена администратором'),'search_result')
        if categories and 'recipe' in categories and not await asyncio.to_thread(enabled,'recipes',self.store.path,message.chat.id):categories=set(categories)-{'recipe'}
        if categories is not None and not categories:return await classified(message.answer('Этот раздел выключен'),'search_result')
        copy=COPY[await self.language(dict(chat_id=message.chat.id,user_id=message.from_user.id))]
        categories=sorted(categories or {'movie','series','book','place'})
        if set(categories)-{'movie','series','book','place','recipe'}: raise ValueError('Invalid category')
        query=query[:256]
        async with self.store.db.execute('SELECT COUNT(*) FROM navigation_sessions WHERE user_id=? AND expires_at>?',(message.from_user.id,time.time())) as cursor:
            if (await cursor.fetchone())[0]>=20:
                return await classified(message.answer(copy['busy']),'search_result')
        rows=await self.store.search(query=query,categories=categories,filters=filters,limit=1000)
        if item_ids is not None:
            rows=[row for row in rows if row['id'] in item_ids]
        token=secrets.token_urlsafe(12)
        state=dict(token=token,user_id=message.from_user.id,chat_id=message.chat.id,
            topic_id=message.message_thread_id or 0,message_id=0,query=query,
            categories=json.dumps(categories),filters=json.dumps(dict(filters or {}, **({'_personal_ids':sorted(item_ids)} if item_ids is not None else {}))),
            results=json.dumps([r['id'] for r in rows]),page=0,current_id=None,
            expires_at=time.time()+3600,last_click=0)
        text,markup=await self.results_view(state)
        sent=await classified(message.answer(text,reply_markup=markup),'search_result')
        state['message_id']=sent.message_id
        async with self.lock:
            await self.store.db.execute('DELETE FROM navigation_sessions WHERE expires_at<=?',(time.time(),))
            keys=list(state)
            await self.store.db.execute(f'INSERT INTO navigation_sessions({",".join(keys)}) VALUES({",".join("?" for _ in keys)})',tuple(state.values()))
            await self.store.db.commit()
        return token

    @staticmethod
    def button(state,label,action):
        return InlineKeyboardButton(text=label[:60],callback_data=f'ui:{state["token"]}:{action}')

    async def results_view(self,state):
        language=await self.language(state)
        copy=COPY[language];labels=CATEGORY_LABELS[language]
        ids=json.loads(state['results']);page=state['page']
        pages=max(1,(len(ids)+PAGE_SIZE-1)//PAGE_SIZE)
        state['page']=page=max(0,min(page,pages-1))
        text=copy['results'].format(count=len(ids),page=page+1,pages=pages) if ids else copy['empty']
        buttons=[]
        for ident in ids[page*PAGE_SIZE:(page+1)*PAGE_SIZE]:
            row=await self.store.get(ident)
            if row:
                buttons.append([self.button(state,f'{labels[row["category"]]} · {row["title"]}',f'i{ident}')])
        navigation=[]
        if page>0: navigation.append(self.button(state,copy['back'],f'p{page-1}'))
        if page+1<pages: navigation.append(self.button(state,copy['next'],f'p{page+1}'))
        if navigation: buttons.append(navigation)
        selected=json.loads(state['categories'])
        buttons.append([self.button(state,labels[c],f'c{c}') for c in selected])
        buttons.append([self.button(state,copy['all'],'call')])
        if state['chat_id'] > 0:
            buttons.append([InlineKeyboardButton(text=copy['home'],callback_data='x:menu:home')])
        return text,InlineKeyboardMarkup(inline_keyboard=buttons)

    async def item_view(self,state,ident):
        copy=COPY[await self.language(state)]
        row=await self.store.get(ident)
        if not row or row['category'] not in json.loads(state['categories']): return None
        data=json.loads(row['payload'])
        rendered=card(row['category'],data)
        try: image=photo_for(data)
        except MediaError: image=None
        ids=json.loads(state['results']);position=ids.index(ident)
        buttons=[[self.button(state,copy['favorite'],'fav'),self.button(state,copy['done'],'done')]]
        private_chat = state['chat_id'] > 0
        if row['category']=='recipe' and private_chat and await self.store.setting('shopping_enabled','false')=='true':
            buttons.append([self.button(state,copy['shopping'],'shop')])
        if row['category']=='place' and data.get('map_url'):
            from azella_core.providers import map_identity
            try: map_identity(data['map_url'])
            except ValueError: pass
            else: buttons.append([InlineKeyboardButton(text='📍 Google Maps',url=data['map_url'])])
        navigation=[]
        if position>0: navigation.append(self.button(state,copy['previous_item'],f'i{ids[position-1]}'))
        if position+1<len(ids): navigation.append(self.button(state,copy['next_item'],f'i{ids[position+1]}'))
        if navigation: buttons.append(navigation)
        buttons.append([self.button(state,copy['results_back'],'back')])
        if private_chat:
            buttons.append([InlineKeyboardButton(text=copy['home'],callback_data='x:menu:home')])
        markup=InlineKeyboardMarkup(inline_keyboard=buttons)
        return (excerpt(rendered,1024) if image else excerpt(rendered,4000)),markup,image

    async def callback(self,callback,allowed_categories):
        parts=(callback.data or '').split(':')
        if len(parts)!=3: return await callback.answer('Кнопка устарела',show_alert=True)
        _,token,action=parts
        async with self.lock:
            async with self.store.db.execute('SELECT * FROM navigation_sessions WHERE token=?',(token,)) as cursor:
                found=await cursor.fetchone()
            message=callback.message
            if not found or not message:
                return await callback.answer('Поиск устарел. Открой /search заново.',show_alert=True)
            state=dict(found)
            from azella.modules import enabled
            if 'recipe' in json.loads(state['categories']) and not await asyncio.to_thread(enabled,'recipes',self.store.path,message.chat.id):
                return await callback.answer('Рецепты выключены. Открой новый поиск.',show_alert=True)
            if state['expires_at']<=time.time() or (state['user_id'],state['chat_id'],state['topic_id'],state['message_id'])!=(callback.from_user.id,message.chat.id,message.message_thread_id or 0,message.message_id):
                return await callback.answer('Поиск устарел или открыт другим пользователем.',show_alert=True)
            # Forum bindings can change while a session exists.
            if not set(json.loads(state['categories']))<=set(allowed_categories):
                return await callback.answer('Недоступно в этой теме',show_alert=True)
            if time.time()-state['last_click']<0.5: return await callback.answer('Подожди секунду')
            async with self.store.db.execute('SELECT 1 FROM publications WHERE chat_id=? AND message_id=?',(message.chat.id,message.message_id)) as cursor:
                if await cursor.fetchone(): return await callback.answer('Постоянная публикация защищена',show_alert=True)
            ids=json.loads(state['results']);image=None
            if action.startswith('i') and action[1:].isdigit():
                ident=int(action[1:])
                if ident not in ids: return await callback.answer('Карточка не найдена',show_alert=True)
                view=await self.item_view(state,ident)
                if not view: return await callback.answer('Карточка удалена или изменена. Вернись к результатам.',show_alert=True)
                state['current_id']=ident
                text,markup,image=view
            elif action in {'fav','done','shop'}:
                ident=state['current_id']
                row=await self.store.get(ident) if ident else None
                if not row or row['category'] not in allowed_categories: return await callback.answer('Карточка не найдена',show_alert=True)
                if action=='fav': await self.store.favorite(callback.from_user.id,ident)
                elif action=='done': await self.store.status(callback.from_user.id,ident,'done')
                else:
                    if callback.message.chat.type!='private' or row['category']!='recipe' or await self.store.setting('shopping_enabled','false')!='true':
                        return await callback.answer('Список покупок недоступен здесь',show_alert=True)
                    from azella.kitchen import Kitchen
                    await Kitchen(self.store.path).shopping_add(callback.from_user.id,[ident],1,f'nav:{token}:{ident}')
                await self.store.db.execute('UPDATE navigation_sessions SET last_click=? WHERE token=?',(time.time(),token));await self.store.db.commit()
                return await callback.answer(COPY[await self.language(state)]['saved'])
            elif action=='back' or action.startswith('p') and action[1:].isdigit():
                if action!='back': state['page']=int(action[1:])
                state['current_id']=None
                text,markup=await self.results_view(state)
            elif action.startswith('c'):
                selected=action[1:]
                original=set(allowed_categories)
                if selected!='all' and selected not in original: return await callback.answer('Недоступная категория',show_alert=True)
                # Allowed categories, not the last filter, determine category scope.
                categories=original if selected=='all' else {selected}
                state['categories']=json.dumps(sorted(categories))
                filters=json.loads(state['filters'])
                personal_ids=filters.pop('_personal_ids',None)
                rows=await self.store.search(query=state['query'],categories=categories,filters=filters,limit=1000)
                if personal_ids is not None:rows=[r for r in rows if r['id'] in personal_ids]
                state.update(results=json.dumps([r['id'] for r in rows]),page=0,current_id=None)
                text,markup=await self.results_view(state)
            else: return await callback.answer('Неизвестное действие',show_alert=True)
            await callback.answer()
            # Text/photo transitions cannot always be edited by Telegram.
            # A replacement is a temporary UI response, never a publication.
            try:
                if image and message.photo:
                    sent=await classified(message.edit_media(InputMediaPhoto(media=image,caption=text),reply_markup=markup),'search_result')
                elif not image and not message.photo:
                    sent=await classified(message.edit_text(text,reply_markup=markup),'search_result')
                else: raise ValueError('Media transition')
            except (TelegramBadRequest,ValueError):
                if image:
                    sent=await classified(message.answer_photo(image,caption=text,reply_markup=markup),'search_result')
                else:
                    sent=await classified(message.answer(text,reply_markup=markup),'search_result')
            state['message_id']=sent.message_id
            state['last_click']=time.time()
            keys=['message_id','categories','results','page','current_id','last_click']
            await self.store.db.execute('UPDATE navigation_sessions SET '+','.join(k+'=?' for k in keys)+' WHERE token=?',tuple(state[k] for k in keys)+(token,))
            await self.store.db.commit()
