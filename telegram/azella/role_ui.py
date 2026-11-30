"""Role grants require an actor-bound, expiring, one-use confirmation."""
import asyncio
from aiogram import Router,F
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton,InlineKeyboardMarkup
from azella.features import Features
from azella.permissions import PermissionService,Role
from azella.cleanup import classified


def install(app):
    router=Router(name='azella_roles')
    def service():return PermissionService(app.store.path,app.OWNER_ID,app.ADMINS)

    @router.message(Command('roles'))
    async def roles(m):
        if not m.from_user or m.chat.type!='private' or m.chat.id!=m.from_user.id:return
        scope=getattr(app,'context_target',lambda:app.TARGET_CHAT_ID)()
        if not scope or not await asyncio.to_thread(service().allows,m.from_user.id,scope,'roles'):
            return await classified(m.answer('Недостаточно прав.'),'protected')
        parts=(m.text or '').split()
        if len(parts)!=3 or not parts[1].isascii() or not parts[1].isdigit() or parts[2].upper() not in ('USER','MODERATOR','ADMIN'):
            return await classified(m.answer('/roles USER_ID USER|MODERATOR|ADMIN — изменение роли в основной группе после подтверждения.'),'protected')
        target=int(parts[1]);role=parts[2].upper()
        actor_role=await asyncio.to_thread(service().role,m.from_user.id,scope)
        if target<=0 or target==m.from_user.id or (role=='ADMIN' and actor_role!=Role.OWNER):
            return await classified(m.answer('Нельзя назначить эту роль.'),'protected')
        sent=await classified(m.answer(f'Назначить {role} пользователю {target} в группе {scope}?'),'protected')
        token=await Features(app.store.path).call('action',m.from_user.id,m.chat.id,m.message_thread_id,sent.message_id,'role_grant',{'target':target,'role':role,'chat':scope})
        await sent.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text='Подтвердить',callback_data='role:yes:'+token),
            InlineKeyboardButton(text='Отмена',callback_data='role:no:'+token)]]))

    @router.callback_query(F.data.startswith('role:'))
    async def confirm(c):
        if not c.message or c.message.chat.type!='private' or c.message.chat.id!=c.from_user.id:
            return await c.answer('Нет доступа',show_alert=True)
        parts=(c.data or '').split(':')
        if len(parts)!=3 or parts[1] not in ('yes','no'):return await c.answer('Кнопка устарела')
        if not await asyncio.to_thread(service().allows,c.from_user.id,getattr(app,'context_target',lambda:app.TARGET_CHAT_ID)(),'roles'):
            return await c.answer('Нет доступа',show_alert=True)
        action=await Features(app.store.path).call('consume',parts[2],c.from_user.id,c.message.chat.id,c.message.message_thread_id,c.message.message_id)
        if not action or action[0]!='role_grant':return await c.answer('Кнопка устарела')
        payload=action[1]
        if parts[1]=='no':
            await c.message.edit_reply_markup(reply_markup=None);return await c.answer('Отменено')
        try:
            if payload['chat']!=getattr(app,'context_target',lambda:app.TARGET_CHAT_ID)():raise PermissionError('Chat changed')
            await asyncio.to_thread(service().assign,c.from_user.id,payload['chat'],payload['target'],payload['role'],confirmed=True)
        except (ValueError,PermissionError):return await c.answer('Роль не изменена: проверь права и пользователя.',show_alert=True)
        await c.message.edit_reply_markup(reply_markup=None)
        return await c.answer('Роль изменена')

    app.dp.include_router(router)
    return router
