"""Strict, side-effect-free input parsing for the three curated forum topics."""
import re
from urllib.parse import urlparse

MEDIA = re.compile(r'^\s*(фильм|сериал)\s+(.+?)\s*\((18\d{2}|19\d{2}|20\d{2}|21\d{2})\)\s*$', re.I | re.S)
BOOK = re.compile(r'^\s*(?:книга\s+)?(.+?)\s+[—–-]\s+(.+?)\s*$', re.I | re.S)
GOOGLE_HOSTS = {'maps.google.com', 'www.google.com', 'google.com', 'maps.app.goo.gl', 'goo.gl'}

def parse_media(text):
    match = MEDIA.fullmatch(text or '')
    if not match: return None
    kind, title, year = match.groups()
    title = ' '.join(title.split())
    if not title or len(title) > 200: return None
    return {'category': 'movie' if kind.lower() == 'фильм' else 'series', 'title': title, 'year': year}

def parse_book(text):
    match = BOOK.fullmatch(text or '')
    if not match: return None
    title, author = (' '.join(x.split()) for x in match.groups())
    if not title or not author or len(title) > 200 or len(author) > 160: return None
    return {'category': 'book', 'title': title, 'author': author}

def parse_place(text):
    urls = re.findall(r'https?://[^\s<>]+', text or '')
    if not urls: return None
    maps = []
    website = None
    for url in urls:
        parsed = urlparse(url.rstrip('.,);'))
        host = (parsed.hostname or '').lower()
        if parsed.scheme != 'https': continue
        if host in GOOGLE_HOSTS and (host != 'www.google.com' and host != 'google.com' or parsed.path.startswith('/maps') or parsed.path.startswith('/url')):
            maps.append(url.rstrip('.,);'))
        elif host and website is None:
            website = url.rstrip('.,);')
    if len(maps) != 1: return None
    return {'category': 'place', 'title': 'Место по ссылке (требует проверки)', 'map_url': maps[0], **({'website': website} if website else {})}

def topic_for(message, topic_map):
    if message.chat.type != 'supergroup' or not message.is_topic_message: return None
    return topic_map.get(message.message_thread_id)
