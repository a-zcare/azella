"""Private, explicit-consent Gemini image adapter. Register before photo catchalls."""
import asyncio
import io
import warnings

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from azella_core.ai_providers import GeminiProvider, configured_provider
from azella.ai_runtime import call_ai
from azella.cleanup import classified
from azella.companion_storage import CompanionStore
from azella.features import Features
from azella_core.personality import Style

MAX_BYTES = 5 * 1024 * 1024
MAX_PIXELS = 16_000_000


class LimitedBuffer(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > MAX_BYTES:
            raise ValueError('Image exceeds 5 MB')
        return super().write(data)


def _sanitize_image(data):
    from PIL import Image
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
        raise ValueError('Invalid image size')
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in ('JPEG', 'PNG', 'WEBP') or image.width * image.height > MAX_PIXELS:
                raise ValueError('Unsupported or oversized image')
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            image.thumbnail((1024, 1024))
            clean = image.convert('RGB')
            # New pixel-only image strips EXIF, ICC and other metadata.
            stripped = Image.new('RGB', clean.size)
            stripped.paste(clean)
            with LimitedBuffer() as output:
                stripped.save(output, format='JPEG', quality=85)
                return output.getvalue()


def sanitize_image(data):
    try:
        return _sanitize_image(data)
    except (OSError, SyntaxError, Warning) as exc:
        raise ValueError('Image cannot be safely decoded') from exc


def private(message, actor=None):
    return bool(message and message.from_user and message.chat.type == 'private'
                and message.chat.id == (actor or message.from_user.id))


def image_provider():
    kind, provider = configured_provider()
    if kind != 'gemini' or not isinstance(provider, GeminiProvider) or (not __import__('azella_core.api.client',fromlist=['configured']).configured() and (not provider.api_key or not provider.model)):
        raise ValueError('Gemini image analysis is not configured')
    return provider


class ImageRequest:
    def __init__(self, bot, file_id, question, provider):
        self.bot, self.file_id, self.question, self.provider = bot, file_id, question, provider

    async def core_payload(self,question,style):
        import base64
        with LimitedBuffer() as buffer:
            async with asyncio.timeout(20):await self.bot.download(self.file_id,destination=buffer)
            image=await asyncio.to_thread(sanitize_image,buffer.getvalue())
        return {'mode':'image','mime':'image/jpeg','media_base64':base64.b64encode(image).decode()}

    async def generate(self, question, style):
        # Called only after call_ai has checked flags, quotas and reserved budget.
        with LimitedBuffer() as buffer:
            async with asyncio.timeout(20):
                await self.bot.download(self.file_id, destination=buffer)
                image = await asyncio.to_thread(sanitize_image, buffer.getvalue())
                return await self.provider.generate_image(self.question, image, 'image/jpeg', style)


async def reply(message, text):
    return await classified(message.answer(text, parse_mode=None), 'protected')


async def edit(message, text):
    return await classified(message.edit_text(text, parse_mode=None), 'protected')


def build_image_router(store):
    actions = Features(store.path)
    router = Router(name='private_images')

    @router.message(Command('photo'))
    async def help_photo(message):
        await reply(message, 'Пришли фото в личный чат. Перед отправкой фото и подписи в Gemini я отдельно спрошу согласие. Максимум 5 МБ; не отправляй секреты.')

    @router.message(F.photo, F.chat.type == 'private')
    async def upload(message):
        if not private(message):
            return
        photo = message.photo[-1]
        if not photo.file_size or photo.file_size > MAX_BYTES:
            return await reply(message, 'Максимум 5 МБ. Файл неизвестного размера не принимается.')
        try:
            image_provider()
        except ValueError:
            return await reply(message, 'Анализ фото недоступен: Gemini не настроен. Фото не скачивалось и не отправлялось ИИ.')
        consent = await reply(message, 'Отправить это фото и подпись в Gemini для анализа? Фото будет уменьшено, метаданные удалены. Файл локально не сохраняется. Ответ ИИ может ошибаться.')
        try:
            token = await actions.call('action', message.from_user.id, message.chat.id, 0, consent.message_id,
                'image_analysis', {'file_id': photo.file_id, 'caption': (message.caption or 'Опиши изображение.')[:700]})
        except ValueError:
            return await edit(consent, 'Слишком много запросов. Попробуй позже.')
        await classified(consent.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text='Отправить в Gemini', callback_data='image:yes:'+token),
            InlineKeyboardButton(text='Отмена', callback_data='image:no:'+token)]])), 'protected')

    @router.callback_query(F.data.startswith('image:'))
    async def confirm(callback):
        message = callback.message
        if not private(message, callback.from_user.id):
            return await callback.answer('Только твой личный чат.', show_alert=True)
        parts = (callback.data or '').split(':')
        if len(parts) != 3 or parts[1] not in ('yes', 'no'):
            return await callback.answer('Некорректная кнопка.', show_alert=True)
        action = await actions.call('consume', parts[2], callback.from_user.id, message.chat.id, 0, message.message_id)
        if not action or action[0] != 'image_analysis':
            return await callback.answer('Согласие истекло или уже использовано.', show_alert=True)
        await callback.answer()
        if parts[1] == 'no':
            return await edit(message, 'Отменено. Фото не отправлялось ИИ.')
        try:
            provider = image_provider()
            payload = action[1]
            question = payload['caption']
            preferences = await asyncio.to_thread(CompanionStore(store.path).preferences, callback.from_user.id, message.chat.id)
            result = await call_ai(store, callback.from_user.id, 'image:'+parts[2], question,
                provider=ImageRequest(callback.bot, payload['file_id'], question, provider), style=Style(sarcasm=False, language=preferences['ai_language']))
            text = result.text if not result.blocked else 'Анализ не выполнен: ИИ выключен, лимит исчерпан или сервис/файл недоступен. Отправь фото заново, чтобы повторить с новым согласием.'
        except (ValueError, KeyError):
            text = 'Gemini не настроен. Фото не отправлялось ИИ.'
        await edit(message, text[:3900])

    return router
