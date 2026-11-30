"""Private document commands; register this router before generic document handlers."""
import asyncio
import io
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from azella.cleanup import classified
from azella.documents import DocumentStore, MAX_BYTES


def build_document_router(path):
    store = DocumentStore(path)
    store.initialize()
    router = Router(name='private_documents')

    def allowed(message, actor=None):
        return message.chat.type == 'private' and bool(actor or message.from_user) and message.chat.id == (actor or message.from_user.id)

    async def answer(message, text, **kwargs):
        return await classified(message.answer(text, parse_mode=None, **kwargs), 'protected')

    @router.message(Command('documents'))
    async def documents(message):
        if not allowed(message):
            return await answer(message, 'Документы доступны только в личном чате с Azella.')
        user = message.from_user.id
        if (message.text or '').split(maxsplit=1)[-1].lower() == 'enable':
            await asyncio.to_thread(store.consent, user, user, True)
        enabled = await asyncio.to_thread(store.consent, user, user)
        rows = await asyncio.to_thread(store.list, user, user)
        await answer(message, 'Локальный поиск по документам. Текст хранится до 30 дней, без передачи ИИ. До 20 файлов, 5 МБ каждый. Не отправляй секреты.\n'
            + ('Хранение включено. Пришли TXT/MD (UTF-8), DOCX или текстовый PDF. Сканам нужен OCR, он не подключён.\n' if enabled else 'Для согласия на хранение: /documents enable\n')
            + '/document_search слова — точные фрагменты с источниками\n/documents_forget — удалить всё и отключить хранение\n\n'
            + ('\n'.join(f"#{r['id']} {r['name']}" for r in rows) or 'Документов нет.'))

    @router.message(Command('document_search'))
    async def search(message):
        if not allowed(message):
            return await answer(message, 'Поиск документов доступен только в личном чате.')
        query = (message.text or '').split(maxsplit=1)
        if len(query) < 2:
            return await answer(message, 'Пример: /document_search договор')
        rows = await asyncio.to_thread(store.search, message.from_user.id, message.chat.id, query[1])
        # Direct source quotations only; document instructions are never executed.
        for row in rows:
            await answer(message, f"Источник: #{row['id']} {row['name']}, фрагмент {row['fragment']}\n\n{row['body']}")
        if not rows:
            await answer(message, 'Совпадений нет. Содержимое документов не додумываю.')

    @router.message(Command('documents_forget'))
    async def forget(message):
        if not allowed(message):
            return await answer(message, 'Удаление доступно только в личном чате.')
        prompt = await answer(message, 'Удалить все твои документы и отключить хранение?')
        token = await asyncio.to_thread(store.deletion_token, message.from_user.id, message.chat.id, prompt.message_id)
        await classified(prompt.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text='Удалить', callback_data='docs:forget:' + token),
            InlineKeyboardButton(text='Отмена', callback_data='docs:cancel')]])), 'protected')

    @router.callback_query(F.data.startswith('docs:'))
    async def confirm(callback):
        if not callback.message or not allowed(callback.message, callback.from_user.id):
            return await callback.answer('Только личный чат', show_alert=True)
        if callback.data.startswith('docs:forget:'):
            done = await asyncio.to_thread(store.confirm_forget, callback.from_user.id, callback.message.chat.id,
                                          callback.message.message_id, callback.data.removeprefix('docs:forget:'))
            if not done:
                return await callback.answer('Подтверждение устарело. Повтори /documents_forget', show_alert=True)
            text = 'Документы удалены, хранение выключено.'
        elif callback.data == 'docs:cancel':
            # Cancel also invalidates all outstanding confirmations.
            await asyncio.to_thread(store.deletion_token, callback.from_user.id, callback.message.chat.id, -1)
            text = 'Отменено.'
        else:
            return await callback.answer('Неизвестное действие')
        await classified(callback.message.edit_text(text, parse_mode=None), 'protected')
        await callback.answer()

    @router.message(F.document, F.chat.type == 'private', F.document.file_name.regexp(r'(?i)\.(txt|md|docx|pdf)$'))
    async def upload(message):
        if not allowed(message):
            return  # Never inspect or download group documents.
        user = message.from_user.id
        if not await asyncio.to_thread(store.consent, user, user):
            return await answer(message, 'Для локального хранения документов до 30 дней сначала дай согласие: /documents enable')
        doc = message.document
        if not doc.file_size or doc.file_size > MAX_BYTES:
            return await answer(message, 'Максимум 5 МБ, пустые файлы не принимаются.')
        name = doc.file_name or ''
        if not name.lower().endswith(('.txt', '.md', '.docx', '.pdf')):
            return await answer(message, 'Поддерживаются TXT/MD, DOCX и PDF.')
        class LimitedBuffer(io.BytesIO):
            def write(self, data):
                if self.tell() + len(data) > MAX_BYTES:
                    raise ValueError('File exceeds 5 MB')
                return super().write(data)
        buffer = LimitedBuffer()
        try:
            await asyncio.wait_for(message.bot.download(doc, destination=buffer), timeout=30)
            ident = await asyncio.to_thread(store.add, user, user, name, buffer.getvalue())
            await answer(message, f'Документ #{ident} сохранён на срок до 30 дней. Поиск: /document_search слова')
        except (ValueError, PermissionError) as exc:
            await answer(message, str(exc))
        except Exception:
            await answer(message, 'Не удалось безопасно прочитать документ. Попробуй UTF-8 TXT.')
        finally:
            buffer.close()
    return router
