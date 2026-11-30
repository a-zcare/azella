"""Genre suggestions include saved custom values without a rigid genre schema."""
import re
import unicodedata

PRESETS = {
    'movie': ['Драма','Комедия','Триллер','Фантастика','Фэнтези','Приключения','Боевик','Детектив','Ужасы','Мелодрама','Документальный','Исторический','Семейный','Анимация'],
    'series': ['Драма','Комедия','Триллер','Детектив','Фантастика','Фэнтези','Криминал','Исторический','Документальный'],
    'anime': ['Приключения','Фэнтези','Фантастика','Комедия','Драма','Романтика','Повседневность','Сёнэн','Сэйнэн','Исэкай','Спорт','Мистика'],
    'book': ['Фантастика','Фэнтези','Детектив','Триллер','Роман','Классика','Биография','История','Наука','Психология','Бизнес','Саморазвитие','Нон-фикшн','Поэзия'],
}


def suggestions(kind, values):
    found = {}
    for value in [PRESETS.get(kind, []), *values]:
        if isinstance(value, str):
            value = re.split(r'[,;\n·]', value)
        if not isinstance(value, list):
            continue
        for name in value:
            if not isinstance(name, str):
                continue
            name = ' '.join(unicodedata.normalize('NFKC', name).split())
            if 1 <= len(name) <= 100:
                found.setdefault(name.casefold(), name)
    return sorted(found.values(), key=str.casefold)[:500]
