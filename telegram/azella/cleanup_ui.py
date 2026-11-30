"""Human readable cleanup diagnostics and actor-bound dismiss controls."""
from datetime import datetime
from zoneinfo import ZoneInfo
from aiogram import Router,F
from aiogram.types import InlineKeyboardButton as Button,InlineKeyboardMarkup as Markup
from aiogram.exceptions import TelegramBadRequest,TelegramForbiddenError
from azella.cleanup import classified
from azella.features import Features


def status_text(status):
    cfg=status.get('settings',{})
    enabled=cfg.get('cleanup_enabled')=='true' and cfg.get('cleanup_dry_run')=='false'
    lines=['🧹 Очистка сообщений','',
           'Автоудаление: '+('включено' if enabled else 'выключено — только проверка'),
           'Расписание: ежедневно в 04:30 по Риге.']
    if status.get('next_run'):
        try:
            when=datetime.fromisoformat(status['next_run']).astimezone(ZoneInfo('Europe/Riga'))
            lines.append('Следующая проверка: '+when.strftime('%d.%m.%Y в %H:%M'))
        except (ValueError,TypeError):pass
    counts=status.get('counts',{})
    lines.append('Защищённых сообщений в учёте: '+str(counts.get('protected',0)))
    last=status.get('last_run')
    if last:
        lines.extend(['','Последний запуск: '+('проверка без удаления' if last.get('dry_run') else 'очистка'),
            f"Подходило: {last.get('candidates',0)} · Удалено: {last.get('deleted',0)} · Ошибок: {last.get('errors',0)}"])
    else:lines.append('Очистка ещё не запускалась.')
    lines.extend(['','Защищённые сообщения не удаляются. Команды пользователей сейчас не очищаются.',
        'Временные ответы и меню удаляются после срока хранения: обычно 12–24 часа.',
        'Ручной запуск: /cleanup_now (с подтверждением, без включения автоочистки).',
        'Сообщения вне журнала учёта не удаляются.'])
    return '\n'.join(lines)


def result_text(result):
    mode={'invalid_confirmation':'Подтверждение устарело или уже использовано', 'dry_run':'Проверка без удаления','busy':'Очистка уже выполняется','already_run':'Проверка уже выполнена','permission_denied':'Не хватает прав Telegram','cooldown':'Пауза из-за ограничения Telegram','disabled':'Удаление выключено','lease_lost':'Очистка остановлена','failed':'Не удалось завершить очистку','completed':'Очистка завершена'}.get(result.get('status'),'Результат очистки')
    total=int(result.get('candidates',0) or 0)
    deleted=int(result.get('deleted',0) or 0)
    errors=int(result.get('errors',0) or 0)
    skipped=int(result.get('skipped',0) or 0)
    processed=min(total,deleted+errors+skipped)
    remaining=max(0,total-processed)
    percent=round(processed*100/total) if total else 100
    return (f"🧹 {mode}\nНайдено: {total}\nУдалено: {deleted} (подтверждено Telegram)\n"
            f"Пропущено: {skipped}\nОшибок: {errors}\nОсталось обработать: {remaining}\n"
            f"Обработано: {processed}/{total} ({percent}%)")


async def send_status(app,message):
    sent=await classified(message.answer(status_text(await app.cleanup_manager.status()),parse_mode=None),'diagnostic_message')
    token=await Features(app.store.path).call('action',message.from_user.id,sent.chat.id,
        sent.message_thread_id or 0,sent.message_id,'cleanup_dismiss',{})
    rows=[[Button(text='🧹 Очистить временные сообщения',callback_data='cleanup_view:'+token)],
          [Button(text='🗑 Удалить этот ответ',callback_data='cleanup_dismiss:'+token)]]
    await sent.edit_reply_markup(reply_markup=Markup(inline_keyboard=rows))
    return sent


async def send_manual_preview(app,message,actor_id):
    token,rows=await app.cleanup_manager.prepare_confirmation(message.bot,actor_id,manual=True)
    if not rows:
        return await classified(message.answer(
            '🧹 Просроченных временных сообщений для удаления нет. '
            'Каталог, закрепления и сообщения вне журнала учёта сохраняются.',
            parse_mode=None),'diagnostic_message')
    details='\n'.join(f"• {r['message_id']} · {r['message_type']} · тема {r['topic_id']}" for r in rows[:20])
    body=(f'🧹 Ручная очистка: {len(rows)} сообщений в группе {app.cleanup_manager.chat_id}.\n'
          f'{details}\n\nУдалятся только просроченные временные сообщения из этого списка. '
          'Каталог и защищённые сообщения сохраняются. Автоочистка не включается. '
          'Подтверждение действует 5 минут.')
    controls=Markup(inline_keyboard=[[Button(text='Подтвердить разовое удаление',
        callback_data='cleanup_manual_confirm:'+token)],
        [Button(text='Отмена',callback_data='cleanup_manual_cancel:'+token)]])
    return await classified(message.answer(body,reply_markup=controls,parse_mode=None),'diagnostic_message')


def install(app):
    router=Router(name='cleanup_status_ui')
    @router.callback_query(F.data.startswith('cleanup_dismiss:')|F.data.startswith('cleanup_view:'))
    async def callback(c):
        m=c.message
        if not m or not await app.cleanup_authorized(c.from_user.id,c.bot,m.chat.id):
            return await c.answer('Нет доступа',show_alert=True)
        if c.data.startswith('cleanup_view:') and not await app.cleanup_authorized(c.from_user.id,c.bot,m.chat.id,change=True):
            return await c.answer('Недостаточно прав для запуска очистки',show_alert=True)
        token=c.data.partition(':')[2]
        # Both controls are one-use and belong to the requesting actor.
        if c.data.startswith('cleanup_view:'):
            claimed=await Features(app.store.path).call('consume',token,c.from_user.id,m.chat.id,m.message_thread_id or 0,m.message_id)
            if not claimed or claimed[0]!='cleanup_dismiss':return await c.answer('Кнопка устарела или принадлежит другому пользователю',show_alert=True)
            await c.answer()
            return await send_manual_preview(app,m,c.from_user.id)
        claimed=await Features(app.store.path).call('consume',token,c.from_user.id,m.chat.id,m.message_thread_id or 0,m.message_id)
        if not claimed or claimed[0]!='cleanup_dismiss':return await c.answer('Кнопка устарела или принадлежит другому пользователю',show_alert=True)
        chat=await c.bot.get_chat(m.chat.id)
        pinned=getattr(chat,'pinned_message',None)
        if pinned and pinned.message_id==m.message_id:return await c.answer('Ответ закреплён — удаление отменено',show_alert=True)
        try:
            await m.delete()
        except (TelegramBadRequest,TelegramForbiddenError):
            return await c.answer('Telegram не разрешил удалить ответ',show_alert=True)
        await c.answer('Ответ удалён')
    app.dp.include_router(router)
    return router
