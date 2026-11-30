"""Parse known My Space Telegram Desktop post formats, without guessing metadata."""
import re
from azella.intake import parse_book
from urllib.parse import urlparse

MEDIA_HEADER=re.compile(r"^(.+?)\s*\((18\d{2}|19\d{2}|20\d{2}|21\d{2})\)\s*$")
LABEL=re.compile(r"^(Когда ехать|Что посмотреть|Стоимость)\s*:\s*(.*)$",re.I)
MAP_HOSTS={"maps.google.com","maps.app.goo.gl","google.com","www.google.com","goo.gl"}

_RECIPE_LABELS = {
    "ингредиенты": "ingredients", "ингредиенты базовая версия": "ingredients",
    "как приготовить": "steps", "приготовление": "steps",
    "подача": "serving_notes", "варианты": "variants", "варианты вкусов": "variants",
    "совет": "tips", "советы": "tips",
    "что можно заменить или добавить": "changes",
    "что добавить или изменить": "changes", "что можно изменить": "changes",
}
_AMOUNT_LINE = re.compile(
    r"^\s*(?P<approx>примерно\s+|около\s+|~\s*|≈\s*)?"
    r"(?P<amount>(?:\d+(?:[.,]\d+)?|[½¼¾⅓⅔⅛⅜⅝⅞])"
    r"(?:\s*(?:[-–—]|до)\s*(?:примерно\s+|около\s+)?(?:\d+(?:[.,]\d+)?|[½¼¾⅓⅔⅛⅜⅝⅞]))?)"
    r"\s*(?P<unit>кг|гр?\.?|грамм(?:а|ов)?|мл|л|шт\.?|ч\.?\s*л\.?|ст\.?\s*л\.?|зуб(?:чик(?:а|ов)?)?|пуч(?:ок|ка)?|упак(?:овка)?|стакан(?:а|ов)?|ложк(?:а|и|у))?\s*(?P<name>.+?)\s*$",
    re.IGNORECASE,
)


def _section_heading(line):
    """Recognize known heading variants without treating arbitrary prose as fields."""
    value = re.sub(r"^[^\wА-Яа-яЁё]+", "", line.strip(), flags=re.UNICODE)
    value = re.sub(r"\s*[:：]\s*$", "", value)
    value = re.sub(r"\s*[—–-]\s*", " ", value)
    normalized = " ".join(value.casefold().split())
    for label, key in _RECIPE_LABELS.items():
        if normalized == label or normalized.startswith(label + " "):
            return key
    # Keep custom headings as unknown fields; they are never discarded.
    if line.strip().endswith((":", "：")) and len(value) <= 80:
        return "unknown:" + value.rstrip(":：")
    return None


def _recipe_ingredient(line):
    """Split only a clear leading amount; preserve the full source line verbatim."""
    original = line.strip()
    clean = re.sub(r"^[\s•*–—-]+", "", original)
    match = _AMOUNT_LINE.fullmatch(clean)
    if not match or not match.group("name"):
        return {"name": clean, "amount": "", "unit": "", "source_text": original}
    raw_amount = (match.group("approx") or "") + match.group("amount")
    raw_unit = " ".join((match.group("unit") or "").split())
    result = {"name": match.group("name").strip(), "amount": "", "unit": "",
              "source_text": original}
    if raw_amount and not match.group("approx") and not re.search(r"[-–—]|\bдо\b", raw_amount):
        try:
            from azella.recipes import parse_amount
            amount = parse_amount(raw_amount)
            if amount.is_finite() and amount > 0:
                result["amount"] = format(amount.normalize(), "f")
        except (ValueError, ArithmeticError):
            pass
    if raw_unit:
        aliases = {"г":"g", "гр":"g", "гр.":"g", "кг":"kg", "мл":"ml", "л":"l",
                   "шт":"piece", "шт.":"piece", "ч. л.":"tsp", "ч.л.":"tsp",
                   "ст. л.":"tbsp", "ст.л.":"tbsp"}
        result["unit"] = aliases.get(raw_unit.casefold(), "")
        if not result["unit"]:
            result["original_unit"] = raw_unit
    if not result["amount"] and raw_amount:
        result["amount_text"] = raw_amount.strip()
    return result


def parse_recipe_desktop(message):
    """Build a loss-aware recipe draft from a Telegram Desktop post.

    The archive is a human-reviewed staging source, so this deliberately does
    not invent servings, duration, source URL, or normalize approximate amounts.
    """
    original = text_of(message).strip()
    lines = [line.strip() for line in original.splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        return None
    title = re.sub(r"^\s*(?:🍳|🍽|🥘|🧑‍🍳)\s*", "", lines[0]).strip()
    title = re.sub(r"^(?:рецепт|название)\s*[:：]\s*", "", title, flags=re.I).strip()
    if not title or len(title) > 250:
        return None

    sections = {}
    unknown = {}
    current = None
    preamble = []
    for line in lines[1:]:
        heading = _section_heading(line)
        if heading:
            current = heading
            if heading.startswith("unknown:"):
                unknown.setdefault(heading.removeprefix("unknown:"), [])
            else:
                sections.setdefault(heading, [])
            continue
        if current is None:
            preamble.append(line)
        elif current.startswith("unknown:"):
            unknown.setdefault(current.removeprefix("unknown:"), []).append(line)
        else:
            sections.setdefault(current, []).append(line)

    ingredients = [_recipe_ingredient(line) for line in sections.get("ingredients", []) if line.strip()]
    if not ingredients:
        return None
    payload = {
        "category": "recipe", "title": title,
        "ingredients": ingredients,
        "ingredients_text": "\n".join(i["source_text"] for i in ingredients),
        "original_text": original,
        "source_message_id": message.get("id"),
    }
    for section, field in (("steps", "steps"), ("serving_notes", "serving_notes"),
                           ("variants", "variants"), ("changes", "suggested_changes"),
                           ("tips", "tips")):
        values = sections.get(section, [])
        if values:
            payload[field] = "\n".join(values)
    if preamble:
        payload["unclassified_text"] = "\n".join(preamble)
    if unknown:
        payload["additional_sections"] = {key: "\n".join(values) for key, values in unknown.items()}
    return payload


def text_of(message):
    raw=message.get("text","")
    if isinstance(raw,str): return raw
    if isinstance(raw,list):
        return "".join(x if isinstance(x,str) else str(x.get("text","")) for x in raw if isinstance(x,(str,dict)))
    return ""


def map_link(message):
    urls=[]
    for entity in message.get("text_entities",[]):
        if isinstance(entity,dict):
            if isinstance(entity.get("href"),str): urls.append(entity["href"])
            if entity.get("type")=="link" and isinstance(entity.get("text"),str): urls.append(entity["text"])
    urls+=re.findall(r"https?://[^\s<>]+",text_of(message))
    for url in urls:
        u=urlparse(url.rstrip(".,);"))
        host=(u.hostname or "").lower()
        if u.scheme=="https" and host in MAP_HOSTS and (host not in {"google.com","www.google.com"} or u.path.startswith("/maps")):
            return url.rstrip(".,);")
    return None


def extract_desktop(message,topic):
    if topic == "recipe":
        return parse_recipe_desktop(message)
    lines=[s.strip() for s in text_of(message).splitlines() if s.strip()]
    if not lines: return None
    if topic=="book":
        if len(lines)==1:
            return parse_book(lines[0])
        if len(lines)<2 or len(lines[0])>250 or len(lines[1])>180: return None
        return {"category":"book","title":lines[0],"author":lines[1]}
    if topic=="media":
        m=MEDIA_HEADER.fullmatch(lines[0])
        if not m: return None
        title,year=m.groups()
        result={"category":"movie","title":title,"year":year}
        if len(lines)>1: result["description"]=lines[1]
        if len(lines)>2: result["genres"]=", ".join(x.strip() for x in lines[2].split("·") if x.strip())
        # Without an explicit series marker, classification requires review.
        result["classification_pending"]=True
        return result
    if topic!="place": return None
    result={"category":"place","title":lines[0]}
    if len(lines)>1 and not lines[1].lower().startswith(("открыть","когда ехать:","что посмотреть:","стоимость:")):
        result["location_text"]=lines[1]
    link=map_link(message)
    if link: result["map_url"]=link
    current=None
    fields={"когда ехать":"best_time","что посмотреть":"sights","стоимость":"price"}
    for line in lines[1:]:
        m=LABEL.match(line)
        if m:
            current=fields[m.group(1).lower()]
            if m.group(2): result[current]=m.group(2)
        elif current and not line.lower().startswith(("открыть карту","открыть на карте")):
            result[current]=(result.get(current,"")+"\n"+line).strip()
    # Mixed admission/pricing is not proof that the whole location is free.
    return result
