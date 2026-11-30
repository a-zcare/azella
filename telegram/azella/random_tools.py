"""Small deterministic mappings for Telegram's native animated dice."""
import json

ACTIVITY_OPTIONS = (
    ('🏠 Устроить уютный вечер дома', '🛋 Полежать и отдохнуть без чувства вины'),
    ('🚶 Выйти на прогулку', '💬 Встретиться с другом или позвонить близким'),
    ('🍳 Приготовить что-нибудь новое', '🥗 Выбрать рецепт и приготовить ужин'),
    ('📚 Поучиться 20 минут', '📖 Почитать книгу'),
    ('🧘 Сделать разминку', '🧹 Навести порядок в одном небольшом уголке'),
    ('🎬 Посмотреть фильм', '📺 Посмотреть серию сериала'),
)
ACTIVITIES = tuple(options[0] for options in ACTIVITY_OPTIONS)
DECISIONS = ('Да ✅', 'Да ✅', 'Нет ❌', 'Нет ❌', 'Возможно 🤔', 'Возможно 🤔')


def validate_activities(value):
    if not isinstance(value,(list,tuple)) or len(value)!=6:
        raise ValueError('Нужны 6 пар занятий')
    rows=[]
    for pair in value:
        if not isinstance(pair,(list,tuple)) or len(pair)!=2:
            raise ValueError('У каждой грани два занятия')
        if any(not isinstance(v,str) or not 1<=len(v.strip())<=160 or '\n' in v or '\r' in v for v in pair):
            raise ValueError('Занятие: 1–160 символов без перевода строки')
        rows.append(tuple(v.strip() for v in pair))
    return tuple(rows)


def load_activities(raw):
    try:return validate_activities(json.loads(raw)) if raw else ACTIVITY_OPTIONS
    except (ValueError,TypeError):return ACTIVITY_OPTIONS


def replace_activity(raw,number,text):
    if type(number)is not int or not 1<=number<=12:
        raise ValueError('Номер занятия: 1–12')
    rows=[list(pair) for pair in load_activities(raw)]
    rows[(number-1)//2][(number-1)%2]=text
    return json.dumps(validate_activities(rows),ensure_ascii=False)


def dice_result(value, mode='activity', variant=0, options=None):
    if type(value) is not int or not 1 <= value <= 6:
        raise ValueError('Кубик должен показать число от 1 до 6')
    if mode == 'activity':
        if type(variant) is not int or variant not in (0,1):
            raise ValueError('Неизвестный вариант занятия')
        options=validate_activities(options) if options is not None else ACTIVITY_OPTIONS
        return f'🎲 Выпало {value}\n{options[value - 1][variant]}'
    if mode == 'decision':
        return f'🎲 {DECISIONS[value - 1]}\nИгровой ответ; решение остаётся за тобой.'
    raise ValueError('Неизвестный режим кубика')
