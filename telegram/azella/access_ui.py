"""Private bot admission before legacy handlers, AI and workspace selection."""
import asyncio
import os
from html import escape
from aiogram import BaseMiddleware
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from azella.platform_access import AccessEngine, enabled, PUBLIC

PRIVATE_TEXT = 'Azella — приватный платный бот. Для использования необходимо получить доступ.'


def keyboard(buttons):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=text,callback_data=value)] for text,value in buttons])


def engine_for(app):
    root = getattr(app.store,'root',app.store)
    return AccessEngine(root.path,app.OWNER_ID)


async def send_request(app, event, engine):
    user=event.from_user
    try:
        ident,created=await asyncio.to_thread(engine.request,user.id,user.username or '')
    except PermissionError:
        await event.answer('Доступ заблокирован.',show_alert=True);return
    except ValueError:
        await event.answer('Повторить запрос можно после периода ожидания.',show_alert=True);return
    await event.answer('Заявка отправлена.' if created else 'Заявка уже ожидает рассмотрения.',show_alert=True)
    if created:
        target=os.getenv('OWNER_NOTIFICATION_CHAT_ID','').strip()
        if not target or not target.lstrip('-').isdigit(): target=str(app.OWNER_ID or '')
        if not target or not int(target): return
        await event.bot.send_message(int(target),f'Заявка Azella #{ident}\nTelegram ID: {user.id}\n@{escape(user.username or "—")}',reply_markup=keyboard([('Одобрить',f'azaccess:choose:{ident}'),('Отклонить',f'azaccess:reject:{ident}')]))


class PrivateAccessMiddleware(BaseMiddleware):
    def __init__(self,app):self.app=app

    async def __call__(self,handler,event,data):
        if not enabled(): return await handler(event,data)
        app=self.app;engine=engine_for(app)
        # Initialization is idempotent and additive; boot initializes once. Tests
        # and independent embedding should initialize explicitly before dispatch.
        message=getattr(event,'message',None) if type(event).__name__=='CallbackQuery' else event
        user=getattr(event,'from_user',None)
        chat=getattr(message,'chat',None)
        if not chat or not user: return None
        group=chat.id if chat.type!='private' else None
        if group is not None:
            identity=await asyncio.to_thread(engine.identity,'group',group)
            if engine._active(identity,__import__('time').time()):
                await event.bot.leave_chat(group)
                return None
        if group is not None and await asyncio.to_thread(engine.claim_group_members_refresh,group):
            try:
                count=await event.bot.get_chat_member_count(group)
                await asyncio.to_thread(engine.update_group_members,group,count)
            except Exception:
                # Explicit member-limited plans fail closed once observation expires.
                pass
        raw=getattr(event,'data','') or ''
        text=getattr(message,'text','') or ''
        command=text.split(' ',1)[0].split('@')[0].lstrip('/') if text.startswith('/') else 'read'
        if raw.startswith('azaccess:'):
            parts=raw.split(':')
            if raw=='azaccess:request':
                if group is not None: return None
                return await send_request(app,event,engine)
            if user.id!=app.OWNER_ID:
                await event.answer('Недостаточно прав.',show_alert=True);return None
            if len(parts)!=3: return None
            operation,ident=parts[1],int(parts[2])
            if operation=='choose':
                await event.message.answer('Выбери срок подарочного доступа. Платные условия и планы настраиваются в Studio.',reply_markup=keyboard([('1 день',f'azaccess:day:{ident}'),('7 дней',f'azaccess:week:{ident}'),('30 дней',f'azaccess:month:{ident}'),('1 год',f'azaccess:year:{ident}'),('Бессрочно',f'azaccess:lifetime:{ident}')]))
                await event.answer();return None
            if operation in ('reject','day','week','month','year','lifetime'):
                duration,unit={'reject':(1,'days'),'day':(1,'days'),'week':(7,'days'),'month':(30,'days'),'year':(1,'years'),'lifetime':(1,'lifetime')}[operation]
                target=await asyncio.to_thread(engine.decide,user.id,ident,operation!='reject',amount=duration,unit=unit)
                await event.answer('Решение сохранено.')
                await event.bot.send_message(target,'Доступ одобрен. Открой /access и отправь общий User Password в личном чате.' if operation!='reject' else 'Заявка отклонена. Позже можно подать её снова.')
                return None
            return None
        if group is None and command=='emergency':
            supplied=text.partition(' ')[2]
            success=await asyncio.to_thread(engine.authenticate,user.id,supplied,emergency=True)
            try:await message.delete()
            except Exception:pass
            await message.answer('Доступ владельца восстановлен.' if success else 'Восстановление недоступно.')
            return None
        # Informational commands never reveal another identity's data and remain
        # available after expiration, allowing renewal without opening content.
        if group is None and command in PUBLIC:
            identity=await asyncio.to_thread(engine.identity,'user',user.id)
            blocked=identity and identity.get('blocked_until') is not None and (identity['blocked_until']==-1 or identity['blocked_until']>__import__('time').time())
            if blocked:
                await message.answer('Доступ заблокирован.');return None
            if command in ('start','help','access'):
                decision=await asyncio.to_thread(engine.authorize,user.id,'read')
                if decision.allowed and command!='access': return await handler(event,data)
                if decision.reason=='password':
                    await message.answer('Отправь User Password отдельным сообщением в этом личном чате. Пароль не публикуй в группе.')
                else:await message.answer(PRIVATE_TEXT,reply_markup=keyboard([('Запросить доступ','azaccess:request')]))
            elif command=='subscription':
                rows=await asyncio.to_thread(engine.subscriptions,'user',user.id)
                if not rows:await message.answer('Активная подписка не назначена.')
                else:
                    from datetime import datetime,timezone
                    row=rows[0];until=datetime.fromtimestamp(row['expires'],timezone.utc).strftime('%Y-%m-%d %H:%M UTC') if row['expires'] else 'бессрочно'
                    await message.answer(f'Подписка: {escape(row["terms"].get("name","Доступ"))}\nДо: {until}\nПриостановлена: {bool(row["suspended"])}')
            elif command=='renew':
                await asyncio.to_thread(engine.request_renewal,user.id)
                await message.answer('Запрос на продление сохранён. Оплата и продление подтверждаются владельцем; автоматическое списание не выполняется.')
            elif command=='donate':
                url=await asyncio.to_thread(engine.setting,'donation_url','')
                markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='Поддержать Azella',url=url)]]) if url else None
                await message.answer('Поддержать Azella можно по настроенной владельцем ссылке.' if url else 'Пожертвования пока не подключены.',reply_markup=markup)
            elif command=='usage':
                usage=await asyncio.to_thread(engine.usage,user.id)
                resources=await asyncio.to_thread(engine.resource_usage,user.id)
                await message.answer(f'За текущий месяц UTC:\nСообщения: {usage["messages"]}\nAI-запросы: {usage["ai_requests"]}\nЗарезервировано токенов: {usage["tokens_reserved"]}\nИмпортировано: {resources["monthly"]["imports"]}\nИзображения: {resources["monthly"]["media"]}\nХранилище: {resources["storage_bytes"]} байт\nРезерв токенов — верхняя оценка, а не фактическая стоимость.')
            return None
        identity=await asyncio.to_thread(engine.identity,'user',user.id)
        if group is None and identity and not identity['authenticated'] and text and not text.startswith('/'):
            success=await asyncio.to_thread(engine.authenticate,user.id,text)
            try:await message.delete()
            except Exception:pass
            await message.answer('Пароль принят. Доступ действует в пределах подписки и разрешений.' if success else 'Пароль не принят или доступ недоступен. После нескольких попыток подожди 15 минут.')
            return None
        # Callback content remains governed by existing server-side handler role
        # checks and command/module policy, plus admission and subscriptions here.
        minimum='User'
        if type(event).__name__=='CallbackQuery':
            from azella.bot_commands import callback_command
            command=callback_command(raw) or 'read'
        if text.startswith('/') or type(event).__name__=='CallbackQuery':
            from azella.bot_commands import CATALOG
            entry=CATALOG.get(command)
            if entry is None and command not in PUBLIC and text.startswith('/'):
                if user.id!=app.OWNER_ID:
                    await message.answer('Команда недоступна.');return None
            if entry:minimum={'owner':'Owner','admins':'Admin'}.get(entry['audience'],'User')
        if user.id==app.OWNER_ID and (await asyncio.to_thread(engine.setting,'emergency_stop',False) or await asyncio.to_thread(engine.setting,'maintenance',False)):
            from azella.bot_commands import CATALOG
            entry=CATALOG.get(command)
            from azella.modules import bot_module
            if not entry or entry.get('audience') not in ('owner','admins') or bot_module(command) in ('ai','imports'):
                if type(event).__name__=='CallbackQuery':await event.answer('Azella временно на обслуживании.',show_alert=True)
                elif group is None:await message.answer(await asyncio.to_thread(engine.setting,'maintenance_message','Azella временно на обслуживании.'))
                return None
        decision=await asyncio.to_thread(engine.authorize,user.id,command,group_id=group,minimum=minimum)
        if not decision.allowed:
            if type(event).__name__=='CallbackQuery':await event.answer('Доступ недоступен: '+decision.reason,show_alert=True)
            elif group is None:
                if decision.reason=='maintenance':await message.answer(await asyncio.to_thread(engine.setting,'maintenance_message','Azella временно на обслуживании.'))
                else:await message.answer(PRIVATE_TEXT,reply_markup=keyboard([('Запросить доступ','azaccess:request')]))
            return None
        event_key='bot:'+str(chat.id)+':'+str(user.id)+':'+str(getattr(event,'id',None) or getattr(message,'message_id',None))+(':'+str(getattr(message,'edit_date','')) if type(event).__name__!='CallbackQuery' else '')
        reservation=await asyncio.to_thread(engine.consume,user.id,command,event_key,group_id=group,messages=1)
        if not reservation.allowed:
            if reservation.reason!='duplicate':
                if type(event).__name__=='CallbackQuery':await event.answer('Лимит исчерпан: '+reservation.reason,show_alert=True)
                elif group is None:await message.answer('Лимит исчерпан: '+reservation.reason)
            return None
        return await handler(event,data)


def install(app):
    middleware=PrivateAccessMiddleware(app)
    # Register before workspace middleware so unknown groups can be left.
    for observer in (app.dp.message,app.dp.callback_query,app.dp.edited_message):observer.outer_middleware(middleware)
    @app.dp.my_chat_member()
    async def membership(event):
        if not enabled() or event.chat.type=='private':return
        identity=await asyncio.to_thread(engine_for(app).identity,'group',event.chat.id)
        if engine_for(app)._active(identity,__import__('time').time()):await event.bot.leave_chat(event.chat.id)


async def subscription_tick(engine,bot):
    """One bounded scheduler pass; free renewal never initiates paid billing."""
    if not enabled():return
    await asyncio.to_thread(engine.renew_due_free)
    notices=await asyncio.to_thread(engine.claim_expiration_notices)
    for notice in notices:
        from datetime import datetime,timezone
        expires=datetime.fromtimestamp(notice['expires'],timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        try:
            await bot.send_message(notice['subject'],f'Azella: подписка #{notice["subscription_id"]} истекает {expires}. До окончания — не более {notice["threshold"]} дн. Для продления используй /renew. Автоматического списания без подтверждённой оплаты нет.')
        except Exception:
            # Delivery may have succeeded despite timeout. Manual review, no retry.
            await asyncio.to_thread(engine.notice_result,notice['subscription_id'],'uncertain')
        else:await asyncio.to_thread(engine.notice_result,notice['subscription_id'],'sent')
