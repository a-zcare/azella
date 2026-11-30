"""Pure parsing for live source messages; persistence remains in Storage."""
from azella_core.core import parse_entry
from azella.intake import parse_book, parse_media, parse_place


def parse_topic(scope, text, *, existing_category=None):
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    if not lines:
        return None
    structured = parse_entry(text)
    if scope=='recipe':
        from azella.recipes import parse_recipe_text
        try:return dict(parse_recipe_text(text),category='recipe')
        except ValueError:return None
    if scope in ('media', 'movie', 'series'):
        payload = parse_media(lines[0])
        if not payload:
            return None
        if scope != 'media' and payload['category'] != scope:
            return None
        fields = {k: v for k, v in structured.items() if k != 'title'}
        # Header is authoritative for kind, title and year; labels add other known fields.
        fields.pop('year', None)
        payload.update(fields)
        return payload
    if scope == 'book':
        payload = parse_book(lines[0])
        if payload:
            payload.update({k: v for k, v in structured.items() if k not in ('title', 'author')})
        elif structured.get('author'):
            payload = dict(structured, category='book')
        elif len(lines) == 2 and ':' not in lines[1]:
            payload = {'category': 'book', 'title': lines[0], 'author': lines[1]}
        else:
            return None
        return payload
    if scope == 'place':
        payload = parse_place(text)
        if not payload:
            return None
        if not lines[0].startswith(('http://', 'https://', 'Карта:')):
            payload['title'] = structured['title']
        payload.update({k: v for k, v in structured.items() if k not in ('title', 'map_url')})
        return payload
    return None


def source_fields(message, text):
    result = {'source_chat_id': message.chat.id, 'source_message_id': message.message_id,
              'source_topic_id': message.message_thread_id, 'source_text': text}
    if message.photo:
        result['file_id'] = message.photo[-1].file_id
        result['file_unique_id'] = message.photo[-1].file_unique_id
    return result
