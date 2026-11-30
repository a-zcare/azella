"""Private Telegram self-service backed by verified Telegram service credentials."""
import io
import json
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import BufferedInputFile
from .client import request


def build_router():
    router=Router(name='core_platform_self_service')
    @router.message(Command('ai_memory','platform_link','platform_unlink','platform_data'))
    async def control(message):
        if not message.from_user or message.chat.type!='private' or message.chat.id!=message.from_user.id:return
        parts=(message.text or '').split(maxsplit=1);cmd=parts[0].split('@')[0][1:];arg=parts[1] if len(parts)>1 else ''
        data={'user_id':str(message.from_user.id),'private':True};path=''
        if cmd=='ai_memory':
            if arg not in ('on','off','clear'):return await message.answer('Память Core: /ai_memory on, /ai_memory off или /ai_memory clear. Память выключена по умолчанию и шифруется при явном включении.',parse_mode=None)
            data.update(operation='clear' if arg=='clear' else 'configure',enabled=arg=='on');path='/core/v1/ai/memory'
        elif cmd=='platform_link':
            data.update(code=arg);path='/core/v1/identity/complete' if arg else '/core/v1/identity/start'
        elif cmd=='platform_unlink':path='/core/v1/identity/unlink'
        else:
            data.update(operation='delete' if arg=='DELETE MY PLATFORM DATA' else 'export',confirmation=arg);path='/core/v1/privacy'
        try:
            value=await request(path,data)
            if cmd=='platform_data' and data['operation']=='export':
                return await message.answer_document(BufferedInputFile(json.dumps(value,ensure_ascii=False,default=str).encode(),filename='azella-platform-data.json'))
            if value.get('code'):return await message.answer('Введи этот одноразовый код в личном диалоге Discord командой /link: '+value['code'],parse_mode=None)
            await message.answer('Настройки платформы сохранены.',parse_mode=None)
        except Exception:
            await message.answer('Операция недоступна. Проверь доступ Core и настройки. Данные и права автоматически не объединялись.',parse_mode=None)
    return router
