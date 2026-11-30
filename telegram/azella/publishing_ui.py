"""Explicit group-only controls; all actual cards go through the shared outbox."""
import asyncio
import os
from aiogram import F
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton,InlineKeyboardMarkup
from azella import catalog_publishing as publishing

HELP='/publish preview [категория или ID]\n/publish test ID\n/publish new [категория]\n/publish all [категория]\n/publish status\n/publish retry ID CONFIRM\n/publish pause\n/publish resume CONFIRM\n\nnew — только ещё не публиковавшиеся; all — недостающие версии, до 500 за подтверждение. Неопределённые отправки сверяются в Studio.'


def install(app):
    async def context(message,actor,bot):
        if message.chat.id!=publishing.configured_destination() or not await app.is_admin(actor,bot,message.chat.id):raise PermissionError()
        dsn=os.getenv('STUDIO_DATABASE_URL')
        if not dsn:raise ValueError('Сначала настрой подключение Studio к общей очереди')
        from azella.studio.repository import Repository
        repo=Repository(dsn)
        rows=await asyncio.to_thread(repo.query,'SELECT id FROM studio_users WHERE telegram_id=%s AND enabled',(actor,))
        if not rows:raise ValueError('Свяжи свой Telegram с учётной записью Studio через /studio_link')
        await asyncio.to_thread(publishing.require_actor,repo,rows[0]['id'])
        return repo,rows[0]['id']

    @app.dp.message(Command('publish'))
    async def command(message):
        if message.chat.id!=publishing.configured_destination() or not message.from_user:return
        try:
            repo,actor=await context(message,message.from_user.id,message.bot)
            args=(message.text or '').split()[1:];operation=args[0] if args else 'status'
            if operation=='status':
                data=await asyncio.to_thread(publishing.status,repo,actor)
                counts=', '.join(str(row['status'])+': '+str(row['count']) for row in data['counts']) or 'пуста'
                return await message.answer('Публикации Azella → '+str(publishing.configured_destination())+'\n'+('Пауза' if data['settings']['paused'] or not data['settings']['enabled'] else 'Включены')+'\nОчередь: '+counts+'\n\n'+HELP)
            if operation=='pause':
                await asyncio.to_thread(publishing.configure,repo,actor,{'paused':True,'confirmation':'PUBLISH'})
                return await message.answer('Новые отправки приостановлены. Уже начатый запрос может завершиться.')
            if operation=='resume':
                if args[1:]!=['CONFIRM']:return await message.answer('Включить отправку накопленной очереди только в эту группу: /publish resume CONFIRM')
                await asyncio.to_thread(publishing.configure,repo,actor,{'enabled':True,'paused':False,'confirmation':'PUBLISH'})
                return await message.answer('Очередь включена. Для работы воркера нужен STUDIO_PUBLISHING_ENABLED=true.')
            if operation=='retry':
                if len(args)!=3 or args[2]!='CONFIRM':return await message.answer('Повторить подтверждённо неудавшееся задание: /publish retry ID CONFIRM. Неопределённые отправки — сверка в Studio.')
                await asyncio.to_thread(publishing.retry,repo,actor,int(args[1]))
                return await message.answer('Задание возвращено в общую очередь.')
            if operation not in ('preview','new','all','test'):return await message.answer(HELP)
            mode='new' if operation=='preview' else operation
            ident=int(args[1]) if len(args)>1 and args[1].isdigit() else None
            category=args[1] if len(args)>1 and ident is None else None
            if ident is not None and operation=='preview':
                data=await asyncio.to_thread(publishing.item_preview,repo,actor,ident)
                return await message.answer('Предпросмотр · тема '+str(data['topic_id'])+' · частей '+str(len(data['parts']))+'\n\n'+data['parts'][0],parse_mode=None)
            plan=await asyncio.to_thread(publishing.preview,repo,actor,mode,category=category,item_id=ident)
            body='Только группа '+str(publishing.configured_destination())+'\nЗаписей: '+str(plan['count'])+'\n'+'\n'.join('#'+str(row['id'])+' · '+row['title'][:100]+' → '+str(row['topic_id']) for row in plan['rows'][:20])
            if operation=='preview' or not plan['count']:return await message.answer(body+'\nДля постановки в очередь: /publish new, /publish all или /publish test ID',parse_mode=None)
            markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='Подтвердить постановку '+str(plan['count'])+' записей',callback_data='catalogpub:'+plan['token'])]])
            await message.answer(body+'\nОтправка начнётся только при включённой очереди. Предпросмотр действует 5 минут.',reply_markup=markup,parse_mode=None)
        except PermissionError:return
        except (ValueError,KeyError) as exc:await message.answer(str(exc)[:500],parse_mode=None)
        except Exception:await message.answer('Очередь публикаций временно недоступна. Проверь настройки Studio.')

    @app.dp.callback_query(F.data.startswith('catalogpub:'))
    async def confirm(callback):
        if not callback.message or callback.message.chat.id!=publishing.configured_destination():return await callback.answer('Другая область недоступна',show_alert=True)
        try:
            repo,actor=await context(callback.message,callback.from_user.id,callback.bot)
            result=await asyncio.to_thread(publishing.enqueue,repo,actor,callback.data.partition(':')[2],'PUBLISH')
            await callback.answer('Добавлено в очередь: '+str(result['count']),show_alert=True)
            await callback.message.edit_reply_markup(reply_markup=None)
        except (PermissionError,ValueError):await callback.answer('Предпросмотр недоступен, истёк или права изменились',show_alert=True)
        except Exception:await callback.answer('Очередь временно недоступна',show_alert=True)
