"""Validated photo selection and safe Telegram card delivery."""
import ipaddress
import logging
import os
from pathlib import Path
import re
import unicodedata
from html.parser import HTMLParser
from urllib.parse import urlsplit

from aiogram.types import FSInputFile
from azella_core.core import card
from azella.cleanup import classified


class MediaError(ValueError):
    pass


def local_photo(value, media_dir=None):
    root_value = media_dir or os.getenv('MEDIA_DIRECTORY')
    if not root_value or not isinstance(value, str) or not value or '\\' in value or '\x00' in value:
        raise MediaError('Local media is not configured or invalid')
    path = Path(value)
    if '..' in path.parts:
        raise MediaError('Local media traversal is forbidden')
    try:
        root = Path(root_value).resolve(strict=True)
        if not root.is_dir():
            raise MediaError('Invalid media directory')
        candidate = path if path.is_absolute() else root / path
        # Disallow symlinks anywhere below the allowlisted root.
        relative = candidate.relative_to(root)
        current = root
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                raise MediaError('Symlink media is forbidden')
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise MediaError('Media is outside the configured directory')
        if resolved.suffix.lower() not in {'.jpg', '.jpeg', '.png', '.webp'} or not 0 < resolved.stat().st_size <= 10_000_000:
            raise MediaError('Invalid photo format or size')
        return FSInputFile(resolved, filename='azella-photo' + resolved.suffix.lower())
    except (OSError, ValueError) as exc:
        if isinstance(exc, MediaError):
            raise
        raise MediaError('Local media is unavailable or outside the configured directory') from None


def public_image_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        raise MediaError('Invalid image URL')
    try:
        url = urlsplit(value)
        host = (url.hostname or '').lower()
        if url.scheme != 'https' or not host or url.username or url.password or url.port not in (None, 443):
            raise MediaError('Invalid image URL')
        if host == 'localhost' or host.endswith(('.localhost', '.local', '.internal')):
            raise MediaError('Nonpublic image URL')
        try:
            if not ipaddress.ip_address(host).is_global:
                raise MediaError('Nonpublic image URL')
        except ValueError as exc:
            if isinstance(exc, MediaError):
                raise
        return value
    except ValueError:
        raise MediaError('Invalid image URL') from None


def studio_photo(value):
    """Only a content-addressed image beneath the configured shared Studio root."""
    import hashlib
    if not isinstance(value,str) or not re.fullmatch(r'[a-f0-9]{64}',value):
        raise MediaError('Invalid managed image digest')
    root=Path(os.getenv('STUDIO_MEDIA_DIRECTORY','data/studio-media'))
    path=root/value
    try:
        if root.is_symlink() or path.is_symlink() or not path.is_file() or not 0<path.stat().st_size<=500*1024:
            raise MediaError('Managed image unavailable')
        if hashlib.sha256(path.read_bytes()).hexdigest()!=value:raise MediaError('Managed image integrity failure')
        from PIL import Image,UnidentifiedImageError
        try:
            with Image.open(path,formats=['JPEG','PNG','WEBP']) as image:
                if image.width*image.height>20_000_000:raise MediaError('Managed image exceeds pixel limit')
                image.verify()
        except (UnidentifiedImageError,OSError,ValueError):raise MediaError('Invalid managed image') from None
        return FSInputFile(path,filename='azella-photo.webp')
    except OSError:raise MediaError('Managed image unavailable') from None


def photo_for(payload, media_dir=None):
    if payload.get('_studio_media_digest') and type(payload.get('_studio_id')) is int:
        return studio_photo(payload['_studio_media_digest'])
    if payload.get('file_id'):
        value = payload['file_id']
        if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,512}', value):
            raise MediaError('Invalid Telegram file ID')
        return value
    if payload.get('local_image'):
        return local_photo(payload['local_image'], media_dir)
    if payload.get('image_url'):
        return public_image_url(payload['image_url'])
    return None


class PlainCard(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.links = [], []

    def handle_data(self, text):
        self.parts.append(text)

    def handle_starttag(self, tag, attrs):
        if tag in {'br', 'p', 'div', 'li'} and self.parts and not self.parts[-1].endswith('\n'):
            self.parts.append('\n')
        if tag == 'a':
            self.links.append(dict(attrs).get('href', ''))

    def handle_endtag(self, tag):
        if tag in {'p', 'div', 'li'} and self.parts and not self.parts[-1].endswith('\n'):
            self.parts.append('\n')
        if tag == 'a' and self.links:
            self.parts.append(' (' + self.links.pop() + ')')


def plain_card(rendered):
    parser = PlainCard()
    parser.feed(rendered)
    return ''.join(parser.parts)


def excerpt(rendered, limit):
    """Truncate plain text, never break HTML entities/tags or expose media paths."""
    text = plain_card(rendered)
    return text if len(text) <= limit else text[:limit - 60] + '\n… Полная карточка доступна через /search.'


async def send_card(send_text, send_photo, category, payload, *, media_dir=None,
                    viewing=False, message_type='protected', submission_id=None, change_id=None,
                    preserve_full=False, rendered=None, photo_override=None, single_photo=False, **kwargs):
    if message_type=='permanent_catalog' and not single_photo:
        # Legacy direct sends must be reviewed through the managed outbox.
        # They cannot bypass primary-image, caption, mapping and receipt checks.
        raise MediaError('Catalog publication requires the reviewed single-photo outbox')
    rendered = rendered if rendered is not None else card(category, payload)
    if single_photo:
        from azella.telegram_caption import validate
        validate(rendered)
        photo=photo_override if photo_override is not None else photo_for(payload,media_dir)
        if photo is None:raise MediaError('Missing primary image')
        return await classified(send_photo(photo,caption=rendered,parse_mode=None,**kwargs),message_type,submission_id=submission_id,change_id=change_id)
    if preserve_full:
        photo=photo_override if photo_override is not None else photo_for(payload,media_dir)
        parts=full_card_parts(rendered,photo=bool(photo))
        sent=None
        for index,part in enumerate(parts):
            if photo and index==0:
                sent=await classified(send_photo(photo,caption=part,parse_mode=None,**kwargs),message_type,submission_id=submission_id,change_id=change_id)
            else:
                sent=await classified(send_text(part,parse_mode=None,**kwargs),message_type,submission_id=submission_id,change_id=change_id)
        return sent
    try:
        photo = photo_for(payload, media_dir)
    except MediaError:
        if not viewing:
            raise
        logging.warning('Catalog local/remote media rejected')
        # Retain working HTTPS rendering when a legacy local reference is unavailable.
        try:
            photo = public_image_url(payload['image_url']) if payload.get('image_url') else None
        except MediaError:
            photo = None
    if photo:
        short = len(rendered) <= 1024
        caption = rendered if short else excerpt(rendered, 1024)
        try:
            sent = await classified(send_photo(photo, caption=caption, parse_mode='HTML' if short else None, **kwargs), message_type, submission_id=submission_id, change_id=change_id)
        except Exception:
            if not viewing:
                raise
            logging.warning('Catalog photo delivery failed')
        else:
            if not viewing or short:
                return sent
    if len(rendered) <= 4000:
        return await classified(send_text(rendered, parse_mode='HTML', **kwargs), message_type, submission_id=submission_id, change_id=change_id)
    if not viewing:
        return await classified(send_text(excerpt(rendered, 4000), parse_mode=None, **kwargs), message_type, submission_id=submission_id, change_id=change_id)
    text = plain_card(rendered)
    for start in range(0, len(text), 4000):
        sent = await classified(send_text(text[start:start + 4000], parse_mode=None, **kwargs), message_type, submission_id=submission_id, change_id=change_id)
    return sent


def full_card_parts(rendered,*,photo=False):
    """Split decoded text at semantic boundaries, reserving continuation-link space.

    Limits are conservative UTF-16 budgets (caption 1024, message 4096; continuations reserve 128).
    Separators stay with the preceding part, so joining parts is lossless.
    An exceptional token longer than a whole message is split only as a last
    resort, without separating combining marks or joined emoji.
    """
    text=plain_card(rendered).strip()
    if not text:return []
    result=[];limit=1024 if photo else 4096
    while text:
        units=0;end=0
        for char in text:
            size=2 if ord(char)>0xffff else 1
            if units+size>limit:break
            units+=size;end+=1
        if end==len(text):
            result.append(text);break
        # A short caption need not split a word that fits in a text message.
        prefix=text[:end]
        cut=0
        for pattern in (r'\n\s*\n', r'\n', r'(?<=[.!?…])\s+', r'\s+'):
            boundaries=[m.end() for m in re.finditer(pattern,prefix) if prefix[:m.start()].strip()]
            if boundaries:
                cut=boundaries[-1];break
        if not cut:
            cut=end
            while cut and (unicodedata.combining(text[cut]) or text[cut]=='\u200d'
                           or text[cut-1]=='\u200d' or '\ufe00'<=text[cut]<='\ufe0f'
                           or '\U0001f3fb'<=text[cut]<='\U0001f3ff'):
                cut-=1
            if not cut:raise MediaError('A Unicode cluster exceeds the Telegram limit')
        part=text[:cut]
        if part.strip():result.append(part)
        text=text[cut:];limit=3968
    return result
