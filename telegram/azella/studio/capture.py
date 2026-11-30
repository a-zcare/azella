"""Explicit private-chat capture into a Studio draft; no inferred metadata or scraping."""
import io
import json
from azella.studio.domain import MAX_FILE, slug, validate_item
from azella.studio.quality import safe_url


def draft_data(kind,title,body,chat_id,message_id):
    kind=slug(kind)
    title=title.strip() or next((s.strip() for s in body.splitlines() if s.strip()),f'Материал из Telegram #{message_id}')
    if len(title)>300:title=title[:299]+'…'
    urls=[]
    for word in body.split():
        value=word.strip('()[]<>,.;')
        if safe_url(value) and value not in urls:urls.append(value)
    item=validate_item(dict(kind=kind,title=title,description=body,attributes={
        '_telegram_capture':{'chat_id':chat_id,'message_id':message_id}},tags=[],sources=[{'url':u} for u in urls[:30]]))
    return item


class BoundedBuffer(io.BytesIO):
    def write(self,data):
        if self.tell()+len(data)>MAX_FILE:raise ValueError('Фото превышает 12 МБ')
        return super().write(data)


async def capture(repo,actor,message,arg):
    import asyncio
    import os
    from azella.studio.media import validate,store
    parts=arg.split(maxsplit=1)
    if not parts:raise ValueError('Ответь на сообщение: /studio_add movie Название. Типы: movie, series, anime, recipe, place, article, book или свой тип из Studio.')
    kind=parts[0];title=parts[1].strip() if len(parts)>1 else ''
    source=message.reply_to_message
    if source is None:raise ValueError('Отправь текст, ссылку или фото, затем ответь на это сообщение командой /studio_add article Название.')
    body=source.text or source.caption or ''
    value=draft_data(kind,title,body,message.chat.id,source.message_id)
    types=await asyncio.to_thread(repo.query,'SELECT name FROM studio_types WHERE name=%s',(value['kind'],))
    if not types:raise ValueError('Сначала создай этот тип в Studio.')
    asset=None
    if source.photo:
        photo=source.photo[-1]
        if photo.file_size and photo.file_size>MAX_FILE:raise ValueError('Фото превышает 12 МБ')
        buffer=BoundedBuffer()
        try:
            await message.bot.download(photo,destination=buffer)
            asset=await asyncio.to_thread(validate,'telegram-photo.jpg',buffer.getvalue())
        finally:buffer.close()
    def create():
        with repo.connection() as db:
            # Recheck grants in the same transaction that captures user-selected content.
            from azella.studio.accounts import allows
            user=db.execute('SELECT id,role,capabilities FROM studio_users WHERE id=%s AND enabled',(actor,)).fetchone()
            if not user or not allows(user,'library'):raise ValueError('Нужны права редактирования библиотеки')
            db.execute('SELECT pg_advisory_xact_lock(1891700143)')
            previous=db.execute("SELECT id FROM studio_items WHERE attributes->'_telegram_capture'=%s::jsonb",
                (json.dumps(value['attributes']['_telegram_capture']),)).fetchone()
            if previous:return None
            ident=repo._put(db,value,preserve_duplicates=True)
            if ident:
                db.execute("UPDATE studio_items SET editorial_state='needs_info' WHERE id=%s",(ident,))
                repo.audit(db,actor,'telegram_draft_captured',{'id':ident,'message_id':source.message_id})
            return ident
    ident=await asyncio.to_thread(create)
    if not ident:return 'Это исходное сообщение уже сохранено в Studio. Другая запись с таким же названием допускается.'
    note=''
    if asset:
        try:
            filename,data,mime=asset
            digest=await asyncio.to_thread(store,os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'),filename,data)
            media=await asyncio.to_thread(repo.media,digest,filename,mime,len(data),{'item_id':ident},actor)
            associated=await asyncio.to_thread(repo.query,'SELECT item_id FROM studio_media WHERE id=%s',(media,))
            if associated[0]['item_id']!=ident:note=' Фото уже есть в медиатеке и не перепривязано.'
            else:note=' Фото сохранено; укажи его автора и лицензию в Studio.'
        except Exception:
            note=' Карточка сохранена, но фото прикрепить не удалось. Добавь его через Studio.'
    return f'Сохранила черновик #{ident}: {value["title"]}. Статус «Нужно дополнить». Открой его в Studio, проверь тип и заполни поля.'+note
