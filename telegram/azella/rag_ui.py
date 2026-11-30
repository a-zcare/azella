"""Explicit one-use document-to-provider consent, independent of upload consent."""
import asyncio
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from azella_core.ai_providers import configured_provider
from azella.ai_runtime import call_ai
from azella.cleanup import classified
from azella.documents import DocumentStore
from azella.features import Features
from azella_core.personality import Style
from azella.rag import DocumentProvider, snapshot, references, validate_answer


def build_rag_router(app):
    router = Router(name='document_answers')
    store = DocumentStore(app.store.path)
    features = Features(app.store.path)

    def private(message, user):
        return message.chat.type == 'private' and message.chat.id == user

    async def reply(message, text, **kwargs):
        return await classified(message.answer(text, parse_mode=None, **kwargs), 'protected')

    @router.message(Command('document_answer'))
    async def preview(message):
        if not message.from_user or not private(message, message.from_user.id):
            return await reply(message, 'Ответы по документам доступны только в личном чате.')
        parts = (message.text or '').split(maxsplit=1)
        try:
            kind, _ = configured_provider()
            if kind not in ('gemini', 'ollama'):
                return await reply(message, 'Для ответа по документам настрой Gemini или Ollama. Локальный поиск: /document_search')
            if len(parts) != 2:
                return await reply(message, 'Пример: /document_answer договор')
            sources = await asyncio.to_thread(snapshot, store, message.from_user.id, message.chat.id, parts[1])
            if not sources:
                return await reply(message, 'Совпадений нет. Попробуй точные слова: /document_search')
            sent = await reply(message, 'Передать эти фрагменты провайдеру ' + kind + ' для ответа? '
                'Это отдельное разовое согласие. Цитаты не гарантируют достоверность ответа.\n\n'
                + '\n\n'.join(f"[D{r['id']}:F{r['fragment']}] {r['name']}\n{r['body']}" for r in sources))
            token = await features.call('action', message.from_user.id, message.chat.id, 0, sent.message_id,
                'document_answer', {'query': parts[1], 'refs': references(sources), 'provider': kind})
            await sent.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text='Передать и ответить', callback_data='rag:yes:' + token),
                InlineKeyboardButton(text='Отмена', callback_data='rag:no:' + token)]]))
        except (ValueError, PermissionError):
            await reply(message, 'Нужно согласие на хранение /documents enable и вопрос до 300 символов.')

    @router.callback_query(F.data.startswith('rag:'))
    async def confirm(callback):
        m = callback.message
        if not m or not private(m, callback.from_user.id):
            return await callback.answer('Только личный чат', show_alert=True)
        action = await features.call('consume', callback.data.split(':')[-1], callback.from_user.id,
                                    m.chat.id, 0, m.message_id)
        if not action or action[0] != 'document_answer':
            return await callback.answer('Подтверждение устарело', show_alert=True)
        await callback.answer()
        await m.edit_reply_markup(reply_markup=None)
        if not callback.data.startswith('rag:yes:'):
            return await reply(m, 'Отменено. Фрагменты не переданы.')
        payload = action[1]
        try:
            sources = await asyncio.to_thread(snapshot, store, callback.from_user.id, m.chat.id, payload['query'])
            kind, provider = configured_provider()
            if references(sources) != payload['refs'] or kind != payload['provider'] or kind not in ('gemini', 'ollama'):
                raise ValueError('Sources or provider changed')
            result = await call_ai(app.store, callback.from_user.id, 'rag:' + callback.data.split(':')[-1],
                payload['query'], provider=DocumentProvider(provider, sources), style=Style(sarcasm=False), local=kind == 'ollama')
            if result.blocked:
                return await reply(m, 'Ответ недоступен: проверь настройки ИИ и лимиты. Фрагменты автоматически повторно не отправляются.')
            await reply(m, validate_answer(result.text, sources) + '\n\nПроверь вывод по исходным фрагментам: цитирование не гарантирует точность.')
        except (ValueError, PermissionError):
            await reply(m, 'Источники изменились, согласие отозвано или ответ не содержит корректных ссылок. Повтори /document_answer.')
    return router
