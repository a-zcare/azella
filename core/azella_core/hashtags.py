"""Safe deterministic tags for Telegram catalog cards.

Tags are searchable Telegram hashtags, not a substitute for structured metadata.
"""
import re
import unicodedata

CATEGORY_TAGS = {"book": "Книги", "movie": "Фильмы", "series": "Сериалы", "place": "Места", "recipe": "Рецепты"}
ALIASES = {"sci-fi": "Фантастика", "научная фантастика": "Фантастика", "пляжи": "Пляж"}
FREE = {"0", "0€", "0 eur", "free", "бесплатно", "бесплатный", "без оплаты", "bezmaksas"}


def hashtag(value):
    value = unicodedata.normalize("NFKC", str(value or "")).strip()
    value = ALIASES.get(value.casefold(), value)
    value = re.sub(r"[^\w]+", "_", value, flags=re.UNICODE).strip("_")
    return value[:64] if value and not value[0].isdigit() else ("T_" + value[:62] if value else "")


def parts(value):
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    if not value:
        return []
    return [x.strip() for x in re.split(r"[,;\n]+", str(value)) if x.strip()]


def is_free(payload):
    price = str(payload.get("price", "")).strip().casefold()
    return price in FREE or payload.get("free") is True


def hashtags(category, payload, limit=18):
    if category not in CATEGORY_TAGS:
        raise ValueError("Unknown category")
    values = [CATEGORY_TAGS[category]]
    if category == "book":
        values += parts(payload.get("author"))
        values += parts(payload.get("genres"))
    elif category in ("movie", "series"):
        values += parts(payload.get("director"))
        values += parts(payload.get("genres"))
    elif category == "recipe":
        values += parts(payload.get("meal"))
    else:
        values += parts(payload.get("country"))
        values += parts(payload.get("city"))
        values += parts(payload.get("type"))
        if is_free(payload):
            values.append("Бесплатно")
        values += parts(payload.get("sights"))
    values += parts(payload.get("tags"))
    result=[]
    seen=set()
    for value in values:
        tag=hashtag(value)
        if tag and tag.casefold() not in seen:
            result.append("#"+tag)
            seen.add(tag.casefold())
        if len(result)>=limit:
            break
    return " ".join(result)
