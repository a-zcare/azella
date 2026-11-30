"""Opt-in, allowlisted recipe metadata drafts. Never saves, executes, or calls AI.

Remote pages contribute only a name and ingredient names. Instructions and media
remain excluded; an owner must edit and review the draft before saving/publishing.
"""
import ipaddress
import json
import re
import secrets
import socket
import time
from html.parser import HTMLParser
from urllib.parse import urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import DefaultResolver

from azella.recipes import normalize_recipe, parse_recipe_text

MAX_BYTES = 200_000
TIMEOUT_SECONDS = 8
MAX_STEPS = 8
MAX_STEP_CHARS = 240
MAX_STEPS_CHARS = 1200


class RecipeImportError(ValueError):
    pass


def _public_address(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if getattr(address, 'ipv4_mapped', None):
        address = address.ipv4_mapped
    return address.is_global and not address.is_multicast


class PublicResolver(AbstractResolver):
    """Return only checked DNS answers to the connector, preventing DNS rebinding."""
    def __init__(self):
        self.resolver = DefaultResolver()

    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        answers = await self.resolver.resolve(host, port, family=family)
        if not answers or any(not _public_address(answer['host']) for answer in answers):
            raise RecipeImportError('Recipe host resolves to a non-public address')
        return answers

    async def close(self):
        await self.resolver.close()


def validate_source_url(url, allowed_hosts=()):
    if not isinstance(url, str) or len(url) > 2048 or any(ord(c) < 33 for c in url):
        raise RecipeImportError('Invalid source URL')
    try:
        parsed = urlsplit(url)
        port = parsed.port
        host = (parsed.hostname or '').encode('idna').decode('ascii').lower()
        allowed = {h.encode('idna').decode('ascii').lower() for h in allowed_hosts}
    except (ValueError, UnicodeError, AttributeError) as exc:
        raise RecipeImportError('Invalid source URL or allowlist') from exc
    if (parsed.scheme != 'https' or not host or host not in allowed or
            parsed.username is not None or parsed.password is not None or
            port not in (None,443) or parsed.fragment or '%' in host or '\\' in url):
        raise RecipeImportError('Source must be an explicitly allowed HTTPS host')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        # No literal IPs, including public IPs: allowlist entries identify publishers.
        raise RecipeImportError('IP address sources are not supported')
    return host


class _JSONLD(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.active = False
        self.parts = []
        self.documents = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == 'script':
            self.active = dict(attrs).get('type','').casefold().split(';')[0].strip() == 'application/ld+json'
            self.parts = []

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == 'script' and self.active:
            self.documents.append(''.join(self.parts))
            self.active = False
            self.parts = []


def _recipe_object(value):
    pending = [(value,0)]
    visited = 0
    while pending:
        current,depth = pending.pop()
        visited += 1
        if depth > 20 or visited > 10000:
            raise RecipeImportError('Structured data is too complex')
        if isinstance(current,dict):
            types = current.get('@type',[])
            if isinstance(types,str):
                types = [types]
            if isinstance(types,list) and any(t in ('Recipe','https://schema.org/Recipe','http://schema.org/Recipe') for t in types if isinstance(t,str)):
                return current
            pending.extend((v,depth+1) for v in current.values() if isinstance(v,(list,dict)))
        elif isinstance(current,list):
            pending.extend((v,depth+1) for v in current if isinstance(v,(dict,list)))
    return None


_AMOUNT = re.compile(
    r'^\s*(?P<amount>\d+(?:[.,]\d+)?(?:\s*/\s*\d+)?)\s*'
    r'(?P<unit>кг|kg|г|гр|g|мл|ml|л|l|шт\.?|pcs|piece|ч\.\s*л\.?|tsp|ст\.\s*л\.?|tbsp)'
    r'\s*(?:\s+|$)(?P<name>.+?)\s*$', re.IGNORECASE)
_UNITS = {
    'кг':'kg','kg':'kg','г':'g','гр':'g','g':'g','мл':'ml','ml':'ml','л':'l','l':'l',
    'шт':'piece','шт.':'piece','pcs':'piece','piece':'piece',
    'ч.л.':'tsp','ч. л.':'tsp','tsp':'tsp','ст.л.':'tbsp','ст. л.':'tbsp','tbsp':'tbsp',
}


def _ingredient(value):
    """Parse only an explicit leading amount and known unit; preserve uncertain text."""
    match = _AMOUNT.fullmatch(value)
    if not match:
        return dict(name=value.strip(), amount='', unit='')
    amount = match.group('amount').replace(',', '.')
    unit = _UNITS[re.sub(r'\s+', '', match.group('unit').casefold())]
    if unit == 'tsp' and match.group('unit').casefold().startswith('ч'):
        unit = 'tsp'
    if unit == 'tbsp' and match.group('unit').casefold().startswith('ст'):
        unit = 'tbsp'
    # Fractions are converted only when the syntax is an unambiguous numeric fraction.
    if '/' in amount:
        numerator, denominator = (int(x.strip()) for x in amount.split('/', 1))
        if denominator == 0:
            return dict(name=value.strip(), amount='', unit='')
        amount = format(numerator / denominator, '.6f').rstrip('0').rstrip('.')
    return dict(name=match.group('name').strip(), amount=amount, unit=unit)


def _short_steps(value):
    """Extract short structured steps only; never copy descriptions or unbounded prose."""
    if isinstance(value, str):
        # Schema.org commonly uses a prose paragraph here. Import only separately
        # structured HowToStep entries to avoid copying publisher instructions.
        return ''
    elif isinstance(value, (list, dict)):
        steps = []
        for step in (value if isinstance(value, list) else [value]):
            if isinstance(step, str):
                steps.append(step)
            elif isinstance(step, dict):
                nested = step.get('itemListElement')
                if isinstance(nested, list):
                    steps.extend(x.get('text', '') if isinstance(x, dict) else x
                                 for x in nested if isinstance(x, (dict, str)))
                else:
                    steps.append(step.get('text', ''))
    else:
        return ''
    output = []
    remaining = MAX_STEPS_CHARS
    for step in steps:
        if not isinstance(step, str):
            continue
        clean = ' '.join(step.split())
        if not clean:
            continue
        # A long paragraph is omitted as a whole; avoid silently truncating instructions.
        if len(clean) > MAX_STEP_CHARS or len(clean) > remaining:
            continue
        output.append(clean)
        remaining -= len(clean) + 1
        if len(output) >= MAX_STEPS:
            break
    return '\n'.join(f'{i}. {step}' for i, step in enumerate(output, 1))


def _duration_minutes(value):
    if not isinstance(value, str) or len(value) > 64:
        return 0
    match = re.fullmatch(r'PT(?:(\d{1,3})H)?(?:(\d{1,4})M)?', value.upper())
    if not match or not any(match.groups()):
        return 0
    hours, minutes = (int(x or 0) for x in match.groups())
    total = hours * 60 + minutes
    return total if 0 <= total <= 10080 else 0


def _licensed_image(recipe):
    """Return an image URL only if the structured record declares a known open license.

    The importer never downloads image bytes. Attribution/source verification remains
    a human moderation task.
    """
    license_text = recipe.get('license')
    if not isinstance(license_text, str):
        return ''
    if not re.search(r'creativecommons\.org/(?:licenses|publicdomain)/|public domain', license_text, re.I):
        return ''
    image = recipe.get('image')
    if isinstance(image, dict):
        image = image.get('url')
    if isinstance(image, list):
        image = next((x.get('url') if isinstance(x, dict) else x for x in image
                      if isinstance(x, (str, dict))), '')
    if not isinstance(image, str) or len(image) > 2048:
        return ''
    try:
        parsed = urlsplit(image)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
            return ''
    except ValueError:
        return ''
    return image


def draft_from_document(body, content_type, source):
    """Extract minimal factual metadata; no page instructions, images, or prose."""
    if len(body) > MAX_BYTES:
        raise RecipeImportError('Recipe response is too large')
    try:
        text = body.decode('utf-8-sig')
    except UnicodeError as exc:
        raise RecipeImportError('Recipe source must be UTF-8') from exc
    if content_type == 'text/html':
        parser = _JSONLD()
        parser.feed(text)
        documents = parser.documents
    elif content_type in ('application/json','application/ld+json','text/plain'):
        documents = [text]
    else:
        raise RecipeImportError('Unsupported recipe content type')
    recipe = None
    for document in documents[:100]:
        try:
            value = json.loads(document)
        except (ValueError,RecursionError):
            continue
        recipe = _recipe_object(value)
        if recipe is not None:
            break
    if recipe is None:
        raise RecipeImportError('No structured recipe metadata found')
    name = recipe.get('name')
    ingredients = recipe.get('recipeIngredient')
    if not isinstance(name,str) or not name.strip() or len(name)>200:
        raise RecipeImportError('Invalid recipe name')
    if not isinstance(ingredients,list) or not 1 <= len(ingredients) <= 100:
        raise RecipeImportError('Invalid recipe ingredients')
    if any(not isinstance(v,str) or not v.strip() or len(v)>240 for v in ingredients):
        raise RecipeImportError('Invalid recipe ingredient name')
    parsed_ingredients = [_ingredient(v) for v in ingredients]
    if any(len(item['name']) > 120 for item in parsed_ingredients):
        raise RecipeImportError('Invalid recipe ingredient name')
    servings = recipe.get('recipeYield', 1)
    if isinstance(servings, list):
        servings = servings[0] if servings else 1
    if isinstance(servings, str):
        # Accept a plain serving count only; ranges and descriptive yields need review.
        match = re.fullmatch(r'\s*(\d{1,4})\s*(?:servings?|порц(?:ий|ии|ия)?)?\s*', servings, re.I)
        servings = int(match.group(1)) if match else 1
    if isinstance(servings, bool) or not isinstance(servings, int) or not 1 <= servings <= 1000:
        servings = 1
    minutes = _duration_minutes(recipe.get('totalTime'))
    category = recipe.get('recipeCategory', '')
    if isinstance(category, list):
        category = ', '.join(x.strip() for x in category if isinstance(x, str) and x.strip())
    if not isinstance(category, str):
        category = ''
    category = category[:160]
    steps = _short_steps(recipe.get('recipeInstructions'))
    payload = dict(title=name.strip(), category='recipe', source=source,
        ingredients=parsed_ingredients, servings=servings, preparation_minutes=minutes,
        steps=steps, source_verification='allowlisted HTTPS host; authorship not verified',
        needs_steps=not bool(steps), needs_review=True,
        import_notice='Metadata draft only. Review all fields and source permissions before moderation.')
    if category:
        payload['tags'] = [category]
        payload['recipe_category'] = category
    licensed_image = _licensed_image(recipe)
    if licensed_image:
        payload['licensed_image_url'] = licensed_image
    try:
        return normalize_recipe(payload)
    except (TypeError, ValueError) as exc:
        raise RecipeImportError('Invalid structured recipe metadata') from exc


def render_recipe_preview(draft, *, max_chars=3500):
    """Build plain text (no Telegram markup) for a bounded user confirmation preview."""
    from azella.recipes import normalize_recipe
    if type(max_chars) is not int or not 500 <= max_chars <= 3900:
        raise RecipeImportError('Invalid preview size')
    try:
        recipe = normalize_recipe(draft)
    except (TypeError, ValueError) as exc:
        raise RecipeImportError('Invalid recipe draft') from exc

    def plain(value, limit):
        value = ' '.join(str(value or '').replace('\x00',' ').split())
        return value[:limit]

    title = plain(recipe.get('title'), 200)
    lines = [f'🍲 {title}', 'Ingredients:']
    for item in recipe['ingredients'][:30]:
        quantity = ' '.join(x for x in (item['amount'], item['unit']) if x)
        lines.append('• ' + plain(' '.join(x for x in (quantity,item['name']) if x), 200))
    if len(recipe['ingredients']) > 30:
        lines.append(f'… and {len(recipe["ingredients"])-30} more')
    lines.append(f'Servings: {recipe["servings"]} · Minutes: {recipe["preparation_minutes"]}')
    if recipe['steps']:
        lines.append('Steps:')
        lines.append(plain(recipe['steps'], MAX_STEPS_CHARS))
    if recipe.get('recipe_category'):
        lines.append('Category: ' + plain(recipe['recipe_category'], 160))
    lines.append('Source: ' + plain(recipe.get('source'), 500))
    lines.append('This is a draft. Confirming sends it to moderator review.')
    result = '\n'.join(lines)
    return result if len(result) <= max_chars else result[:max_chars-1].rstrip() + '…'


def stage_recipe_import(path, draft, *, user_id, chat_id, topic_id, preview_message_id,
                        allowed_hosts=(), now=None):
    """Persist a user-bound preview confirmation in the existing feature_actions table.

    Call after the preview Telegram message exists so its message ID can be bound.
    The caller must still check the recipe_import feature flag and private-chat policy.
    """
    from azella_core.catalog import normalize
    from azella_core.catalog_storage import transaction
    if (type(user_id) is not int or user_id <= 0 or type(chat_id) is not int
            or chat_id != user_id):
        raise RecipeImportError('Recipe imports require a private user chat')
    if type(topic_id) is not int or topic_id < 0 or type(preview_message_id) is not int or preview_message_id <= 0:
        raise RecipeImportError('Invalid preview context')
    if not isinstance(draft, dict) or draft.get('needs_review') is not True:
        raise RecipeImportError('Only reviewed import drafts can be staged')
    source = draft.get('source')
    validate_source_url(source, allowed_hosts)
    # Whitelist catalog fields; no caller-supplied moderation state or media file IDs.
    payload = normalize('recipe', draft)
    payload.update(needs_review=True, import_notice='Metadata draft; moderator review required.')
    for key in ('image', 'image_url', 'local_image', 'photo', 'media'):
        payload.pop(key, None)
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    if len(encoded.encode('utf-8')) > 12_000:
        raise RecipeImportError('Recipe preview is too large')
    token = secrets.token_urlsafe(18)
    current = time.time() if now is None else float(now)
    with transaction(path) as db:
        db.execute('DELETE FROM feature_actions WHERE expires<?', (current,))
        if db.execute('SELECT COUNT(*) FROM feature_actions WHERE user_id=?', (user_id,)).fetchone()[0] >= 30:
            raise RecipeImportError('Too many pending previews')
        db.execute('INSERT INTO feature_actions(token,user_id,chat_id,topic_id,message_id,action,payload,expires,used) '
                   'VALUES(?,?,?,?,?,?,?,?,0)',
                   (token,user_id,chat_id,topic_id,preview_message_id,'recipe_import',encoded,current+900))
    return token


def confirm_recipe_import(path, token, *, user_id, chat_id, topic_id, preview_message_id,
                         submission_topic_id, active_recipe_topic_id, now=None):
    """Atomically consume a bound confirmation and queue one pending recipe submission.

    Duplicate submissions, concurrent confirmations and replayed callbacks cannot create
    a second record. The moderation queue remains the only publication path.
    """
    from azella_core.catalog import normalize
    from azella_core.catalog_storage import is_duplicate, source_item_ids, transaction
    if not isinstance(token, str) or not 20 <= len(token) <= 64:
        return None
    if (type(user_id) is not int or user_id <= 0 or type(chat_id) is not int or chat_id != user_id
            or type(topic_id) is not int or topic_id < 0 or type(preview_message_id) is not int
            or preview_message_id <= 0 or type(submission_topic_id) is not int or submission_topic_id <= 0
            or type(active_recipe_topic_id) is not int or active_recipe_topic_id <= 0
            or submission_topic_id != active_recipe_topic_id):
        return None
    current = time.time() if now is None else float(now)
    with transaction(path) as db:
        row = db.execute('SELECT * FROM feature_actions WHERE token=? AND user_id=? AND chat_id=? '
                         'AND topic_id=? AND message_id=? AND action=? AND expires>? AND used=0',
                         (token,user_id,chat_id,topic_id,preview_message_id,'recipe_import',current)).fetchone()
        if row is None:
            return None
        payload = json.loads(row['payload'])
        source = payload.get('source')
        # The preview is immutable and bound, but revalidate its stored source and payload.
        if not isinstance(source, str) or not payload.get('needs_review'):
            return None
        payload = normalize('recipe', payload)
        payload['source_text'] = source
        if source_item_ids(db, chat_id, preview_message_id) or db.execute(
                'SELECT 1 FROM submissions WHERE source_chat_id=? AND source_message_id=?',
                (chat_id,preview_message_id)).fetchone():
            db.execute('UPDATE feature_actions SET used=1 WHERE token=? AND used=0', (token,))
            return None
        if is_duplicate(db, 'recipe', payload):
            db.execute('UPDATE feature_actions SET used=1 WHERE token=? AND used=0', (token,))
            return None
        cur = db.execute('INSERT INTO submissions(user_id,category,payload,source_chat_id,source_message_id,topic_id,status) '
                         "VALUES(?, 'recipe', ?, ?, ?, ?, 'pending')",
                         (user_id,json.dumps(payload,ensure_ascii=False,sort_keys=True,separators=(',',':')),
                          chat_id,preview_message_id,submission_topic_id))
        db.execute('UPDATE feature_actions SET used=1 WHERE token=? AND used=0', (token,))
        db.execute('INSERT INTO audit_log(action,actor_id,details) VALUES(?,?,?)',
                   ('recipe_import_queued',user_id,json.dumps({'submission_id':cur.lastrowid},separators=(',',':'))))
        return cur.lastrowid


def draft_from_text(text):
    """Explicit user input is inert data, not LLM instructions; no persistence."""
    if not isinstance(text,str) or len(text)>20000:
        raise RecipeImportError('Recipe text is too large')
    return dict(parse_recipe_text(text),needs_review=True)


async def fetch_recipe_draft(url, allowed_hosts=()):
    validate_source_url(url, allowed_hosts)
    resolver = PublicResolver()
    connector = aiohttp.TCPConnector(resolver=resolver,use_dns_cache=False,force_close=True)
    try:
        async with aiohttp.ClientSession(connector=connector,trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
                timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)) as session:
            async with session.get(url,allow_redirects=False,headers={
                    'Accept':'application/ld+json, application/json, text/html',
                    'User-Agent':'AzellaRecipeDraft/1'}) as response:
                if response.status != 200:
                    raise RecipeImportError('Recipe source did not return HTTP 200; redirects are disabled')
                content_type=response.headers.get('Content-Type','').split(';')[0].strip().lower()
                if content_type not in ('text/html','application/json','application/ld+json','text/plain'):
                    raise RecipeImportError('Unsupported recipe content type')
                if response.content_length is not None and response.content_length > MAX_BYTES:
                    raise RecipeImportError('Recipe response is too large')
                chunks=[]
                size=0
                async for chunk in response.content.iter_chunked(8192):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise RecipeImportError('Recipe response is too large')
                    chunks.append(chunk)
                return draft_from_document(b''.join(chunks),content_type,url)
    except (aiohttp.ClientError,TimeoutError,OSError) as exc:
        raise RecipeImportError('Could not safely retrieve recipe source') from exc
    finally:
        await resolver.close()
