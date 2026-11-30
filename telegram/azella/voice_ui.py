"""Opt-in short Telegram voice transcription. Explicit consent, shared AI quotas, no actions from audio."""
import asyncio
import io
from types import SimpleNamespace
from aiogram import F,Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton as Button,InlineKeyboardMarkup as Markup
from azella import modules
from azella_core.ai_providers import GeminiProvider,configured_provider
from azella.ai_runtime import call_ai
from azella.cleanup import classified
from azella.features import Features
from azella_core.personality import Style

MAX_BYTES=2*1024*1024
MAX_SECONDS=30
PROMPT='Расшифруй речь из аудио дословно на исходном языке. Неразборчивое отметь [неразборчиво]. Только расшифровка, без ответа на речь.'


class BoundedAudio(io.BytesIO):
    def write(self,value):
        if self.tell()+len(value)>MAX_BYTES:raise ValueError('Аудио больше 2 МБ')
        return super().write(value)


def provider():
    kind,value=configured_provider()
    if kind!='gemini' or not isinstance(value,GeminiProvider) or (not __import__('azella_core.api.client',fromlist=['configured']).configured() and (not value.api_key or not value.model)):raise ValueError('Нужен настроенный Gemini')
    return value


class VoiceRequest:
    def __init__(self,bot,file_id,model):self.bot,self.file_id,self.model=bot,file_id,model
    async def core_payload(self,question,style):
        import base64
        with BoundedAudio() as buffer:
            async with asyncio.timeout(20):await self.bot.download(self.file_id,destination=buffer)
            content=buffer.getvalue()
        if not content.startswith(b'OggS'):raise ValueError('Expected OGG')
        return {'mode':'audio','mime':'audio/ogg','media_base64':base64.b64encode(content).decode()}

    async def generate(self,question,style):
        # call_ai reserves quota/budget before downloading anything.
        with BoundedAudio() as buffer:
            async with asyncio.timeout(20):await self.bot.download(self.file_id,destination=buffer)
            data=buffer.getvalue()
        if not data.startswith(b'OggS'):raise ValueError('Нужна голосовая запись OGG')
        return await self.model.generate_audio(PROMPT,data,'audio/ogg',Style(sarcasm=False,flirt=False))


async def reply(message,text,**kwargs):return await classified(message.answer(text,parse_mode=None,**kwargs),'protected')


def private(message,user):return bool(message and message.chat.type=='private' and message.chat.id==user)


def build_voice_router(store):
    router=Router(name='short_voice_transcription');actions=Features(store.path)
    @router.message(Command('voice'))
    async def help_voice(message):
        await reply(message,'Пришли голосовое в личный чат: до 30 секунд и 2 МБ, OGG. Перед скачиванием и передачей в Gemini я спрошу согласие. Расшифровку можно проверить и сохранить как заметку или задачу. Нужны включённые модули голосовых и AI, провайдер и лимиты.')

    @router.message(F.voice,F.chat.type=='private')
    async def upload(message):
        if not message.from_user or not private(message,message.from_user.id):return
        if not await asyncio.to_thread(modules.enabled,'voice',store.path):return await reply(message,'Голосовые выключены в админ-панели.')
        voice=message.voice
        seconds=await asyncio.to_thread(modules.setting,'voice_seconds',store.path)
        if not 0<voice.duration<=seconds or not voice.file_size or not 0<voice.file_size<=MAX_BYTES or voice.mime_type not in (None,'audio/ogg','audio/opus'):
            return await reply(message,f'Нужна короткая голосовая запись OGG: до {seconds} секунд и 2 МБ. Аудио не скачивалось.')
        try:provider()
        except ValueError:return await reply(message,'Gemini не настроен. Аудио не скачивалось.')
        sent=await reply(message,'Передать это голосовое в Gemini для расшифровки? Используются общие AI-лимиты и бюджет. Аудио не сохраняется локально; текст можно будет проверить перед сохранением.')
        try:
            token=await actions.call('action',message.from_user.id,message.chat.id,0,sent.message_id,'voice_transcription',{'file_id':voice.file_id})
        except ValueError:return await sent.edit_text('Слишком много открытых запросов. Попробуй позже.',parse_mode=None)
        await sent.edit_reply_markup(reply_markup=Markup(inline_keyboard=[[Button(text='Передать и расшифровать',callback_data='voice:yes:'+token),Button(text='Отмена',callback_data='voice:no:'+token)]]))

    @router.callback_query(F.data.startswith('voice:'))
    async def confirm(callback):
        message=callback.message
        if not private(message,callback.from_user.id):return await callback.answer('Только твой личный чат',show_alert=True)
        if not await asyncio.to_thread(modules.enabled,'voice',store.path):return await callback.answer('Голосовые выключены',show_alert=True)
        parts=(callback.data or '').split(':')
        if len(parts)!=3 or parts[1] not in ('yes','no'):return await callback.answer('Кнопка устарела',show_alert=True)
        action=await actions.call('consume',parts[2],callback.from_user.id,message.chat.id,0,message.message_id)
        if not action or action[0]!='voice_transcription':return await callback.answer('Согласие истекло или уже использовано',show_alert=True)
        await callback.answer()
        await message.edit_reply_markup(reply_markup=None)
        if parts[1]=='no':return await message.edit_text('Отменено. Аудио не скачивалось и не отправлялось.',parse_mode=None)
        try:
            model=provider()
            result=await call_ai(store,callback.from_user.id,'voice:'+parts[2],PROMPT,
                provider=VoiceRequest(callback.bot,action[1]['file_id'],model),style=Style(sarcasm=False,flirt=False))
            if result.blocked:return await message.edit_text('Не удалось расшифровать: проверь AI, лимиты и настройки провайдера. Для повтора пришли запись заново и подтверди передачу.',parse_mode=None)
            sent=await reply(message,'Расшифровка · проверь текст, возможны ошибки или сокращение:\n\n'+result.text)
            if await asyncio.to_thread(modules.enabled,'organizer',store.path):
                from azella.organizer_ui import save_preview
                await asyncio.to_thread(save_preview,store.path,callback.from_user.id,SimpleNamespace(message_id=sent.message_id,text=result.text,caption=None,photo=[]))
                await sent.edit_reply_markup(reply_markup=Markup(inline_keyboard=[[Button(text='Сохранить заметкой',callback_data=f'hub:save:{sent.message_id}:note'),Button(text='Создать задачу',callback_data=f'hub:save:{sent.message_id}:task')]]))
        except (ValueError,KeyError):return await message.edit_text('Расшифровка недоступна. Проверь конфигурацию и пришли запись заново для нового согласия.',parse_mode=None)
    return router
