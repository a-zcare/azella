from azella_core.hashtags import hashtags
import html
import re

CATEGORIES = {"place": "📍 Место", "book": "📚 Книга", "movie": "🎬 Фильм", "series": "📺 Сериал", "recipe": "🍳 Рецепт"}
LABELS = {"place": "Места", "book": "Книги", "movie": "Фильмы", "series": "Сериалы", "recipe": "Рецепты"}
ALIASES = {"sci-fi": "Фантастика", "научная фантастика": "Фантастика", "морской": "Море", "пляжи": "Пляж", "детективы": "Детектив"}

CARD_SCHEMAS = {
    "recipe": [("description", "📝 Описание"), ("ingredients_text", "🥕 Ингредиенты"), ("steps", "🍳 Приготовление"), ("source", "📎 Источник")],
    "place": [("country", "🇺🇳 Страна"), ("city", "📍 Город"), ("address", "🏠 Адрес"), ("location_text", "📍 Местоположение"), ("type", "🏷 Тип"), ("description", "👀 Что посмотреть"), ("sights", "🔎 Объекты"), ("best_time", "🌤 Когда ехать"), ("price", "💶 Стоимость"), ("website", "🌐 Сайт")],
    "book": [("author", "✍️ Автор"), ("year", "📅 Год"), ("genres", "🏷 Жанры"), ("description", "📝 Описание")],
    "movie": [("original_title", "🌐 Оригинал"), ("year", "📅 Год"), ("genres", "🎭 Жанры"), ("director", "🎬 Режиссёр"), ("runtime", "⏱ Длительность"), ("rating", "⭐ Рейтинг"), ("description", "📝 Описание")],
    "series": [("original_title", "🌐 Оригинал"), ("year", "📅 Годы"), ("genres", "🎭 Жанры"), ("director", "🎬 Режиссёр"), ("seasons", "📺 Сезонов"), ("status", "📡 Статус"), ("rating", "⭐ Рейтинг"), ("description", "📝 Описание")],
}

def tags(category, values):
    found = [LABELS[category]]
    for value in values:
        value = ALIASES.get(value.strip().lower(), value.strip())
        value = re.sub(r"[^\wа-яА-ЯёЁ]+", "", value, flags=re.UNICODE)
        if value and value.casefold() not in {x.casefold() for x in found}:
            found.append(value)
    return " ".join("#" + x for x in found[:7])

def card(category, d):
    def field(key, label):
        value = str(d.get(key) or "").strip()
        if category == 'recipe' and key == 'ingredients_text':
            from azella.recipes import display_ingredients_text
            value = display_ingredients_text(value)
        return f"{label}: {html.escape(value)}" if value else None
    title = html.escape(str(d.get("title") or "Без названия"))
    label = "🎌 Аниме" if d.get("_studio_kind") == "anime" else CATEGORIES[category]
    if d.get('_studio_kind')=='article':label='📄 Разное'
    lines = [f"<b>{label} — {title}</b>"]
    schema=[('description','📝 Описание'),('content','📄 Текст'),('url','📎 Ссылка')] if d.get('_studio_kind')=='article' else CARD_SCHEMAS[category]
    lines.extend(v for key, label in schema if (v := field(key, label)))
    if category == "recipe":
        details = []
        if d.get('servings_known', 'servings' in d):
            details.append(f"🍽 Порции: {html.escape(str(d.get('servings', 1)))}")
        if d.get('preparation_minutes_known', 'preparation_minutes' in d):
            details.append(f"⏱ Минут: {html.escape(str(d.get('preparation_minutes', 0)))}")
        if details:
            lines.append(" · ".join(details))
    if category == "place" and d.get("map_url"):
        url = str(d["map_url"])
        if url.startswith(("https://maps.google.com/", "https://www.google.com/maps/", "https://maps.app.goo.gl/")):
            lines.append(f'<a href="{html.escape(url, quote=True)}">🗺 Открыть карту</a>')
    raw_tags = d.get("tags", [])
    if isinstance(raw_tags, str):
        raw_tags = [x.strip() for x in raw_tags.split(",")]
    if d.get('_studio_kind')=='article':
        from azella_core.hashtags import hashtag
        lines.append(' '.join(dict.fromkeys('#'+hashtag(t) for t in ['Разное']+list(raw_tags) if hashtag(t))))
    else:lines.append(hashtags(category, d))
    return "\n\n".join(lines)

def parse_entry(text):
    """Manual input format: first line title; other lines 'field: value'."""
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    if not lines:
        raise ValueError("Empty entry")
    result = {"title": lines[0]}
    aliases = {"название":"title", "страна":"country", "город":"city", "адрес":"address", "тип":"type", "что посмотреть":"description", "описание":"description", "стоимость":"price", "сайт":"website", "карта":"map_url", "автор":"author", "год":"year", "жанры":"genres", "жанр":"genres", "длительность":"runtime", "рейтинг":"rating", "сезонов":"seasons", "статус":"status", "оригинал":"original_title", "теги":"tags", "фото":"image_url", "обложка":"image_url", "постер":"image_url", "режиссёр":"director", "режиссер":"director", "когда ехать":"best_time", "объекты":"sights", "достопримечательности":"sights", "бесплатно":"free"}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            key = aliases.get(k.strip().lower())
            if key:
                result[key] = v.strip()
    return result
