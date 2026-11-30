"""Wall-clock weekly recurrence with explicit DST handling and no catch-up flood."""
from datetime import datetime, timedelta, timezone
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def validate_schedule(raw):
    if not isinstance(raw,dict): raise ValueError('Некорректное расписание')
    zone=raw.get('timezone','Europe/Riga')
    try: ZoneInfo(zone)
    except (ZoneInfoNotFoundError,TypeError,ValueError): raise ValueError('Неизвестный часовой пояс') from None
    weekdays=raw.get('weekdays')
    if not isinstance(weekdays,list) or not weekdays or len(weekdays)>7 or any(type(d)is not int or not 0<=d<=6 for d in weekdays):
        raise ValueError('Выбери дни недели')
    clock=raw.get('time','')
    if not isinstance(clock,str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]',clock):
        raise ValueError('Время в формате ЧЧ:ММ')
    return dict(timezone=zone,weekdays=sorted(set(weekdays)),time=clock)


def next_weekly(raw, after):
    schedule=validate_schedule(raw)
    if after.tzinfo is None: raise ValueError('Нужна дата с часовым поясом')
    zone=ZoneInfo(schedule['timezone']);local=after.astimezone(zone)
    hour,minute=map(int,schedule['time'].split(':'))
    for offset in range(15):
        day=local.date()+timedelta(days=offset)
        if day.weekday() not in schedule['weekdays']: continue
        naive=datetime(day.year,day.month,day.day,hour,minute)
        # A nonexistent spring time moves forward to the first valid minute.
        # A repeated autumn time uses the first occurrence once, never both folds.
        for shift in range(1441):
            value=(naive+timedelta(minutes=shift)).replace(tzinfo=zone,fold=0)
            utc=value.astimezone(timezone.utc)
            if utc.astimezone(zone).replace(tzinfo=None)==value.replace(tzinfo=None):
                if utc>after.astimezone(timezone.utc): return utc
                break
    raise ValueError('Следующее время расписания не найдено')
