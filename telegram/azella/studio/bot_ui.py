"""Studio cards reuse existing favorite/status IDs and scoped recipe actions."""
import asyncio
import hashlib
import json
import os
from pathlib import Path


async def command(app,message,cmd,arg):
    from azella.extension_ui import reply
    if message.chat.type!='private' or message.chat.id!=message.from_user.id:
        return await reply(message,'Команда доступна только в личном чате.')
    from azella.studio.repository import Repository
    if not os.getenv('STUDIO_DATABASE_URL'):return await reply(message,'Studio ещё не подключена.')
    repo=Repository(os.environ['STUDIO_DATABASE_URL'])
    try:
        if cmd=='studio_link':
            if not 10<=len(arg)<=100:raise ValueError('Скопируй команду связывания из настроек профиля Studio.')
            await asyncio.to_thread(repo.redeem_link,arg,message.from_user.id)
            return await reply(message,'Telegram подтверждён. Избранное, покупки и коллекции доступны в Studio.')
        users=await asyncio.to_thread(repo.query,'SELECT id,role,capabilities,telegram_id,group_scopes FROM studio_users WHERE telegram_id=%s AND enabled',(message.from_user.id,))
        if not users:return await reply(message,'Сначала свяжи Telegram через настройки профиля Studio.')
        if cmd=='studio_add':
            from azella.studio.accounts import allows
            if not allows(users[0],'library'):raise ValueError('Нужны права редактирования библиотеки')
            from azella.studio.capture import capture
            return await reply(message,await capture(repo,users[0]['id'],message,arg))
        return await collection_command(app,message,repo,users[0],arg)
    except ValueError as exc:return await reply(message,str(exc))
    except Exception:return await reply(message,'Не удалось выполнить действие Studio. Попробуй позже.')


async def collection_command(app,message,repo,user,arg):
    """Reuse one private command for scoped collection cards and private progress."""
    from azella.extension_ui import reply
    from azella import modules
    from azella.studio import library2 as lib
    from azella.studio.library_transfers import read_source,source_images
    root=modules.database();args=arg.split()
    if args and args[0]=='menu':
        from azella.studio.bot_actions import issue
        from azella.extension_ui import buttons
        rows=[]
        for action,label in [('saved','Сохранённые поиски'),('recommendations','Продолжить / рекомендации'),('jobs','Мои задания'),('review','Предложения метаданных')]:
            token=await asyncio.to_thread(issue,repo,root,user,{'action':action});rows.append([(label,token)])
        return await reply(message,'Личная библиотека · кнопки действуют пять минут',reply_markup=buttons(rows))
    if args and args[0] in ('search','assistant','jobs'):
        from azella.studio.library_transfers import resolve_library
        if args[0]=='jobs':
            from azella.studio.platform_automation import overview
            resolve_library(root,user,{'kind':'global'},write=True)
            report=await asyncio.to_thread(overview,repo,user)
            body='Задания Studio (последние 100):\n'+'\n'.join(f"#{j['id']} · {j['status']} · {j['title'][:70]}" for j in report['enrichment'][:15])
            return await reply(message,body+'\nУправление и подтверждение — в Studio. Публикации не изменены.')
        from azella.studio.library_assistant import answer
        question=arg.partition(' ')[2].strip()
        report=await asyncio.to_thread(answer,repo,root,user,question)
        body=report['notice']+'\n'+'\n'.join(f"#{r['id']} · {r['title'][:90]}" for r in report['result']['rows'][:15])
        if report.get('duplicates'):body+='\nКандидатов дубликатов в выборке: '+str(len(report['duplicates']))
        return await reply(message,body+'\nОткрывай карточки и подтверждай изменения в Studio.')
    if not args:
        rows=await asyncio.to_thread(lib.collections,repo,root,user)
        body='Твои коллекции:\n'+'\n'.join(f'{r["id"]} · {r["name"][:70]}'+('…' if len(r['name'])>70 else '') for r in rows[:20])
        if len(rows)>20:body+='\nОстальные коллекции — в Studio.'
        return await reply(message,body+'\nОткрыть: /studio_collections ID' if rows else 'Коллекций пока нет. Создай первую в Studio.')
    if len(args)>3 or any(not a.isdecimal() for a in args[:2]):raise ValueError('Используй /studio_collections ID [запись] [planned|in_progress|completed]')
    cid=int(args[0])
    if len(args)==1:
        result=await asyncio.to_thread(lib.collection_records,repo,root,user,cid,0,20)
        body='Записи коллекции:\n'+'\n'.join(f'{r["id"]} · {r["title"][:70]}'+('…' if len(r['title'])>70 else '') for r in result['rows'])
        if result['has_more']:body+='\nОстальные записи — в Studio.'
        return await reply(message,body+f'\nОткрыть карточку: /studio_collections {cid} ID')
    ident=int(args[1]);collection,library=await asyncio.to_thread(lib.collection_access,repo,root,user,cid)
    # Check actual membership, including smart filters, in addition to library access.
    from azella.studio.unified_search import search
    if collection['mode']=='smart':
        result=await asyncio.to_thread(search,repo,root,user,libraries=[lib.public_selector(library)],record_ids=[ident],filters=collection['filters'])
        belongs=bool(result['rows'])
    else:
        table='studio_collection_items' if library['kind']=='global' else 'studio_collection_refs'
        column='item_id' if library['kind']=='global' else 'record_id'
        belongs=bool(await asyncio.to_thread(repo.query,'SELECT 1 FROM '+table+' WHERE collection_id=%s AND '+column+'=%s',(cid,ident)))
    if not belongs:raise ValueError('Запись недоступна в этой коллекции')
    row=await asyncio.to_thread(read_source,repo,root,library,ident)
    if len(args)==3:
        if args[2] not in ('planned','in_progress','completed'):raise ValueError('Статусы: planned, in_progress, completed')
        selector=lib.public_selector(library)
        current=await asyncio.to_thread(lib.personal,repo,root,user,selector,ident)
        await asyncio.to_thread(lib.personal,repo,root,user,selector,ident,dict(revision=current['revision'],status=args[2],viewed=True))
        return await reply(message,'Твой личный статус сохранён.')
    from azella.catalog_publishing import rendered_card
    from azella.media import send_card
    from aiogram.types import BufferedInputFile
    payload=row['payload'];kind=payload.get('_studio_kind',row['category'])
    rendered=rendered_card(dict(kind=kind,title=payload['title'],description=payload.get('description',''),attributes=payload,sources=payload.get('sources',[])),payload.get('tags',[]))
    photo=None
    if modules.enabled('media',root,library.get('group_id',0)) and row.get('media'):
        first=dict(row,media=row['media'][:1]);images=await asyncio.to_thread(source_images,root,library,first)
        if images:photo=BufferedInputFile(images[0]['content'],filename='azella.webp')
    # Only verified managed photos are passed. Never fetch legacy user-controlled URLs here.
    await send_card(message.answer,message.answer_photo,kind,{},preserve_full=True,rendered=rendered,photo_override=photo)
    if os.getenv('BOT_TOKEN') or os.getenv('STUDIO_CALLBACK_SECRET'):
        from azella.studio.bot_actions import issue
        from azella.extension_ui import buttons
        selector=lib.public_selector(library)
        complete=await asyncio.to_thread(issue,repo,root,user,dict(action='progress',library=selector,id=ident))
        duplicates=await asyncio.to_thread(issue,repo,root,user,dict(action='duplicates',library=selector,id=ident))
        return await reply(message,'Подтвердить личную отметку или посмотреть кандидатов:',reply_markup=buttons([[('Отметить завершённым',complete)],[('Проверить дубликаты',duplicates)]]))
    return await reply(message,f'Личный статус: /studio_collections {cid} {ident} completed')


async def send_result(app,message,item,local,repo):
    from azella.extension_ui import reply
    from azella.main import actions
    from azella.studio.recommendations import render
    from azella_core.catalog_storage import transaction
    def record():
        with transaction(app.store.path) as db:
            db.execute('INSERT OR REPLACE INTO recommendations(user_id,item_id) VALUES(?,?)',(message.from_user.id,local['id']))
    await asyncio.to_thread(record)
    async def picture(caption,buttons=None):
        media=await asyncio.to_thread(repo.query,"SELECT digest FROM studio_media WHERE id IN (SELECT media_id FROM studio_item_media WHERE item_id=%s) AND mime IN ('image/jpeg','image/png','image/webp') ORDER BY (id=%s) DESC NULLS LAST,id LIMIT 1",(item['id'],item.get('primary_media_id')))
        try:
            from aiogram.types import FSInputFile
            from azella.media import photo_for,MediaError
            photo=None
            if media:
                key=media[0]['digest'];path=Path(os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'))/key
                if path.stat().st_size<=12*1024*1024:
                    data=await asyncio.to_thread(path.read_bytes)
                    if hashlib.sha256(data).hexdigest()==key:photo=FSInputFile(path)
            if photo is None:photo=photo_for(json.loads(local['payload']))
            if photo:
                from azella.cleanup import classified
                return await classified(message.answer_photo(photo,caption=caption,parse_mode=None,reply_markup=buttons),'random_result')
        except (OSError,MediaError):return None
    if local['category']=='recipe' and message.chat.type=='private':
        from azella.recipe_ui import render_recipe,send
        parts=render_recipe(local,'ru')
        payload={'id':local['id'],'lang':'ru'}
        rows=[[('❤️ В избранное','save',payload)]]
        await picture(item['title'][:450])
        if json.loads(local['payload']).get('ingredients') and await app.store.setting('shopping_enabled','false')=='true':rows.append([('🛒 Ингредиенты в покупки','shopping',payload)])
        for body in parts[:-1]:await reply(message,body)
        sent=await send(app,message,message.from_user.id,parts[-1],rows)
        base=actions(local['id'],'recipe')
        controls=sent.reply_markup.inline_keyboard if getattr(sent,'reply_markup',None) else []
        # Preserve the recipe's scoped favorite/shopping controls and add standard status actions.
        from aiogram.types import InlineKeyboardMarkup
        await sent.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=controls+base.inline_keyboard[1:]))
        return sent
    body=render(item);buttons=actions(local['id'],local['category'])
    if await picture(body if len(body.encode('utf-16-le'))//2<=1000 else item['title'][:450],buttons if len(body.encode('utf-16-le'))//2<=1000 else None):
        if len(body.encode('utf-16-le'))//2<=1000:return
    return await reply(message,body,reply_markup=buttons)
