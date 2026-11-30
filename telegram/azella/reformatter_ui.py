"""Private administrator maintenance, explicit batches, no Telegram post edits."""
import asyncio
import json
import os
import sqlite3

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from azella.cleanup import classified
from azella.features import Features
from azella.permissions import PermissionService, Role
from azella.reformatter import CatalogReformatter, ReformatError

HELP = ('/reformat analyze — анализ и план\n/reformat preview ID — diff\n'
        '/reformat status ID — прогресс\n/reformat apply ID — подтверждение первого пакета\n'
        '/reformat step ID — следующий пакет (25)\n/reformat pause ID\n'
        '/reformat resume ID\n/reformat cancel ID\n/reformat rollback ID — подтверждение отката\n'
        'Пакеты запускаются вручную; после перезапуска продолжи через status и step. '
        'Старые Telegram-публикации не изменяются.')


def install(app):
    router = Router(name='azella_reformatter')

    async def allowed(message, user, bot):
        if not message or message.chat.type != 'private' or message.chat.id != user:
            return False
        scope = getattr(app,'context_target',lambda:app.TARGET_CHAT_ID)()
        if not scope or scope >= 0:
            return False
        if os.getenv('DEMO_MODE', '').lower() in {'1', 'true', 'yes'} or getattr(app, 'DEMO_MODE', False):
            return False
        if await app.store.setting('demo_mode', 'false') == 'true':
            return False
        if not await app.is_admin(user, bot, scope):
            return False
        permission = PermissionService(app.store.path, app.OWNER_ID, app.ADMINS)
        return await asyncio.to_thread(permission.role, user, scope) >= Role.ADMIN

    def service():
        return CatalogReformatter(app.store.path, media_dir=os.getenv('MEDIA_DIRECTORY') or None)

    async def operation(name, *args, **kwargs):
        # Opening the database and all work stay off the event loop.
        return await asyncio.to_thread(lambda: getattr(service(), name)(*args, **kwargs))

    async def send(message, value, **kwargs):
        body = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
        return await classified(message.answer(body[:3900], parse_mode=None, **kwargs), 'protected')

    async def confirmation(message, user, action, job):
        sent = await send(message, f"{action}: {job['id']}\n{job['counts']}\nПодтвердить для основной группы {getattr(app,'context_target',lambda:app.TARGET_CHAT_ID)()}?")
        token = await Features(app.store.path).call('action', user, message.chat.id, message.message_thread_id,
            sent.message_id, 'reformat_' + action, {'job': job['id'], 'digest': job['digest'], 'scope': getattr(app,'context_target',lambda:app.TARGET_CHAT_ID)()})
        await sent.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text='Подтвердить', callback_data='rf:yes:' + token),
            InlineKeyboardButton(text='Отмена', callback_data='rf:no:' + token)]]))

    @router.message(Command('reformat'))
    async def command(message):
        if not message.from_user or not await allowed(message, message.from_user.id, message.bot):
            return await send(message, 'Нет доступа. Команда доступна администратору в личном чате.')
        parts = (message.text or '').split()
        try:
            if len(parts) == 2 and parts[1] == 'analyze':
                return await send(message, await operation('analyze', actor_id=message.from_user.id))
            if len(parts) != 3:
                return await send(message, HELP)
            name, job_id = parts[1:]
            if name == 'status':
                result = await operation('report', job_id)
            elif name == 'preview':
                rows = await operation('preview', job_id)
                # Deterministic compact diffs; full preview remains available from the API.
                result = '\n\n'.join(f"#{r['item_id']} {r['status']} {r['issues']}\n{r['diff']}" for r in rows)
                if len(result) > 3900:
                    await classified(message.answer_document(BufferedInputFile(result.encode('utf-8'), filename='azella-reformat-preview.txt'), caption='Полный diff плана ' + job_id), 'protected')
                    result = result[:3650] + '\n… Полный diff приложен файлом. Проверь его перед apply.'
                result = result or 'Изменений нет.'
            elif name in {'apply', 'rollback'}:
                job = await operation('report', job_id)
                if name == 'apply' and job['status'] != 'preview':
                    return await send(message, 'План уже подтверждён. /reformat step ID — следующий пакет.')
                return await confirmation(message, message.from_user.id, name, job)
            elif name == 'step':
                result = await operation('batch', job_id, limit=25)
            elif name in {'pause', 'resume', 'cancel'}:
                result = await operation('control', job_id, name)
            else:
                return await send(message, HELP)
            return await send(message, result)
        except (ReformatError, ValueError, OSError, sqlite3.Error):
            return await send(message, 'Операция не выполнена. Проверь статус, конфликтующие записи и доступность базы; данные не удалены.')

    @router.callback_query(F.data.startswith('rf:'))
    async def callback(query):
        if not await allowed(query.message, query.from_user.id, query.bot):
            return await query.answer('Нет доступа', show_alert=True)
        parts = (query.data or '').split(':')
        if len(parts) != 3 or parts[1] not in {'yes', 'no'}:
            return await query.answer('Кнопка устарела')
        action = await Features(app.store.path).call('consume', parts[2], query.from_user.id,
            query.message.chat.id, query.message.message_thread_id, query.message.message_id)
        if not action or action[0] not in {'reformat_apply', 'reformat_rollback'}:
            return await query.answer('Кнопка устарела')
        await query.message.edit_reply_markup(reply_markup=None)
        if parts[1] == 'no':
            return await query.answer('Отменено')
        payload = action[1]
        if payload.get('scope') != getattr(app,'context_target',lambda:app.TARGET_CHAT_ID)():
            return await query.answer('Целевая группа изменилась', show_alert=True)
        try:
            await query.answer('Обрабатываю пакет…')
            if action[0] == 'reformat_apply':
                await operation('confirm', payload['job'], digest=payload['digest'], confirmed=True)
                result = await operation('batch', payload['job'], limit=25)
            else:
                result = await operation('rollback', payload['job'], confirmed=True)
            return await send(query.message, result)
        except (ReformatError, ValueError, OSError, sqlite3.Error):
            return await send(query.message, 'Операция не выполнена. Проверь /reformat status ID; для повтора нужно новое подтверждение.')

    app.dp.include_router(router)
    return router
