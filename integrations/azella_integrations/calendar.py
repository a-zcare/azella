"""Calendar connectors: Google Calendar API, Microsoft Graph (Outlook) and CalDAV.

All return ``Event`` objects with timezone-aware datetimes. ``conflicts``
finds overlapping events; ``daily_agenda`` renders a short summary.
"""
from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass, field

from defusedxml.ElementTree import fromstring as safe_fromstring  # no entity expansion / external entities
from zoneinfo import ZoneInfo

import httpx

UTC = dt.UTC


@dataclass
class Event:
    id: str
    title: str
    start: dt.datetime
    end: dt.datetime
    location: str = ''
    description: str = ''
    all_day: bool = False
    attendees: list[str] = field(default_factory=list)
    calendar: str = 'primary'
    etag: str = ''

    def to_dict(self) -> dict:
        d = self.__dict__.copy()
        d['start'], d['end'] = self.start.isoformat(), self.end.isoformat()
        return d


def parse_dt(value: str, tz: str = 'UTC') -> dt.datetime:
    if len(value) == 10:
        return dt.datetime.fromisoformat(value).replace(tzinfo=ZoneInfo(tz))
    parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=ZoneInfo(tz))


def conflicts(events: list[Event], candidate: Event | None = None) -> list[tuple[Event, Event]]:
    timed = sorted((e for e in events if not e.all_day), key=lambda e: e.start)
    pairs = []
    if candidate is not None:
        return [(candidate, e) for e in timed if e.id != candidate.id and e.start < candidate.end and candidate.start < e.end]
    for i, a in enumerate(timed):
        for b in timed[i + 1:]:
            if b.start >= a.end:
                break
            pairs.append((a, b))
    return pairs


def daily_agenda(events: list[Event], tz: str = 'UTC') -> str:
    if not events:
        return 'No events.'
    zone = ZoneInfo(tz)
    lines = []
    for e in sorted(events, key=lambda e: e.start):
        when = 'all day' if e.all_day else f'{e.start.astimezone(zone):%H:%M}–{e.end.astimezone(zone):%H:%M}'
        lines.append(f'• {when} {e.title}' + (f' ({e.location})' if e.location else ''))
    clashes = conflicts(events)
    if clashes:
        lines.append('Conflicts: ' + '; '.join(f'{a.title} / {b.title}' for a, b in clashes))
    return '\n'.join(lines)


class GoogleCalendarConnector:
    API = 'https://www.googleapis.com/calendar/v3'
    kind = 'google_calendar'

    def __init__(self, oauth, client: httpx.AsyncClient | None = None, calendar: str = 'primary'):
        self.oauth, self.calendar = oauth, calendar
        self.client = client or httpx.AsyncClient(timeout=30)

    async def _req(self, method, path, **kw):
        token = await self.oauth.access_token()
        r = await self.client.request(method, self.API + path, headers={'Authorization': f'Bearer {token}'}, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f'Google Calendar error HTTP {r.status_code}')
        return r.json() if r.content else {}

    @staticmethod
    def _parse(item: dict, calendar: str) -> Event:
        start, end = item.get('start', {}), item.get('end', {})
        all_day = 'date' in start
        return Event(item['id'], item.get('summary', '(no title)'), parse_dt(start.get('dateTime') or start['date'], start.get('timeZone', 'UTC')),
                     parse_dt(end.get('dateTime') or end['date'], end.get('timeZone', 'UTC')), item.get('location', ''),
                     item.get('description', ''), all_day, [a.get('email', '') for a in item.get('attendees', [])],
                     calendar, item.get('etag', ''))

    async def list_events(self, start: dt.datetime, end: dt.datetime, limit: int = 100) -> list[Event]:
        events, token = [], None
        while len(events) < limit:
            params = {'timeMin': start.isoformat(), 'timeMax': end.isoformat(), 'singleEvents': 'true',
                      'orderBy': 'startTime', 'maxResults': min(250, limit)}
            if token:
                params['pageToken'] = token
            data = await self._req('GET', f'/calendars/{self.calendar}/events', params=params)
            events += [self._parse(i, self.calendar) for i in data.get('items', []) if i.get('status') != 'cancelled']
            token = data.get('nextPageToken')
            if not token:
                break
        return events[:limit]

    @staticmethod
    def _body(title, start, end, location='', description='', attendees=None):
        body = {'summary': title, 'start': {'dateTime': start.isoformat()}, 'end': {'dateTime': end.isoformat()}}
        if location:
            body['location'] = location
        if description:
            body['description'] = description
        if attendees:
            body['attendees'] = [{'email': a} for a in attendees]
        return body

    async def create_event(self, title, start, end, location='', description='', attendees=None) -> Event:
        data = await self._req('POST', f'/calendars/{self.calendar}/events', json=self._body(title, start, end, location, description, attendees),
                               params={'sendUpdates': 'none'})
        return self._parse(data, self.calendar)

    async def update_event(self, event_id: str, **changes) -> Event:
        body = {}
        if 'title' in changes:
            body['summary'] = changes['title']
        for k in ('start', 'end'):
            if k in changes:
                body[k] = {'dateTime': changes[k].isoformat()}
        for k in ('location', 'description'):
            if k in changes:
                body[k] = changes[k]
        data = await self._req('PATCH', f'/calendars/{self.calendar}/events/{event_id}', json=body, params={'sendUpdates': 'none'})
        return self._parse(data, self.calendar)

    async def delete_event(self, event_id: str) -> dict:
        await self._req('DELETE', f'/calendars/{self.calendar}/events/{event_id}', params={'sendUpdates': 'none'})
        return {'deleted': event_id}


class GraphCalendarConnector:
    API = 'https://graph.microsoft.com/v1.0/me'
    kind = 'outlook_calendar'

    def __init__(self, oauth, client: httpx.AsyncClient | None = None):
        self.oauth = oauth
        self.client = client or httpx.AsyncClient(timeout=30)

    async def _req(self, method, path, **kw):
        token = await self.oauth.access_token()
        r = await self.client.request(method, self.API + path, headers={'Authorization': f'Bearer {token}', 'Prefer': 'outlook.timezone="UTC"'}, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f'Microsoft Graph error HTTP {r.status_code}')
        return r.json() if r.content else {}

    @staticmethod
    def _parse(item: dict) -> Event:
        def when(x):
            return parse_dt(x['dateTime'][:26], x.get('timeZone', 'UTC') if x.get('timeZone') in ('UTC',) else 'UTC')
        return Event(item['id'], item.get('subject', '(no title)'), when(item['start']), when(item['end']),
                     (item.get('location') or {}).get('displayName', ''), item.get('bodyPreview', ''), item.get('isAllDay', False),
                     [a['emailAddress']['address'] for a in item.get('attendees', [])], 'outlook', item.get('@odata.etag', ''))

    async def list_events(self, start: dt.datetime, end: dt.datetime, limit: int = 100) -> list[Event]:
        data = await self._req('GET', '/calendarView', params={'startDateTime': start.astimezone(UTC).isoformat(),
                                                               'endDateTime': end.astimezone(UTC).isoformat(),
                                                               '$top': min(limit, 100), '$orderby': 'start/dateTime'})
        return [self._parse(i) for i in data.get('value', [])]

    @staticmethod
    def _body(title, start, end, location='', description='', attendees=None):
        body = {'subject': title, 'start': {'dateTime': start.astimezone(UTC).replace(tzinfo=None).isoformat(), 'timeZone': 'UTC'},
                'end': {'dateTime': end.astimezone(UTC).replace(tzinfo=None).isoformat(), 'timeZone': 'UTC'}}
        if location:
            body['location'] = {'displayName': location}
        if description:
            body['body'] = {'contentType': 'text', 'content': description}
        if attendees:
            body['attendees'] = [{'emailAddress': {'address': a}, 'type': 'required'} for a in attendees]
        return body

    async def create_event(self, title, start, end, location='', description='', attendees=None) -> Event:
        return self._parse(await self._req('POST', '/events', json=self._body(title, start, end, location, description, attendees)))

    async def update_event(self, event_id: str, **changes) -> Event:
        body = {}
        if 'title' in changes:
            body['subject'] = changes['title']
        for k in ('start', 'end'):
            if k in changes:
                body[k] = {'dateTime': changes[k].astimezone(UTC).replace(tzinfo=None).isoformat(), 'timeZone': 'UTC'}
        if 'location' in changes:
            body['location'] = {'displayName': changes['location']}
        return self._parse(await self._req('PATCH', f'/events/{event_id}', json=body))

    async def delete_event(self, event_id: str) -> dict:
        await self._req('DELETE', f'/events/{event_id}')
        return {'deleted': event_id}


# -- CalDAV ---------------------------------------------------------------------------------

def _ics_dt(value: str, params: str) -> tuple[dt.datetime, bool]:
    tz = 'UTC'
    for p in params.split(';'):
        if p.startswith('TZID='):
            tz = p[5:]
    if len(value) == 8:
        return dt.datetime.strptime(value, '%Y%m%d').replace(tzinfo=ZoneInfo(tz)), True
    if value.endswith('Z'):
        return dt.datetime.strptime(value, '%Y%m%dT%H%M%SZ').replace(tzinfo=UTC), False
    try:
        zone = ZoneInfo(tz)
    except Exception:
        zone = UTC
    return dt.datetime.strptime(value, '%Y%m%dT%H%M%S').replace(tzinfo=zone), False


def parse_ics(text: str, calendar: str = 'caldav') -> list[Event]:
    lines: list[str] = []
    for raw in text.replace('\r\n', '\n').split('\n'):
        if raw.startswith((' ', '\t')) and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)
    events, cur = [], None
    for line in lines:
        if line == 'BEGIN:VEVENT':
            cur = {}
        elif line == 'END:VEVENT' and cur is not None:
            if 'DTSTART' in cur:
                start, all_day = cur['DTSTART']
                end = cur.get('DTEND', (start + (dt.timedelta(days=1) if all_day else dt.timedelta(hours=1)), all_day))[0]
                unescape = lambda s: s.replace('\\n', '\n').replace('\\,', ',').replace('\\;', ';')
                events.append(Event(cur.get('UID', str(uuid.uuid4())), unescape(cur.get('SUMMARY', '(no title)')), start, end,
                                    unescape(cur.get('LOCATION', '')), unescape(cur.get('DESCRIPTION', '')), all_day, [], calendar))
            cur = None
        elif cur is not None and ':' in line:
            key, value = line.split(':', 1)
            name, _, params = key.partition(';')
            if name in ('DTSTART', 'DTEND'):
                cur[name] = _ics_dt(value, params)
            elif name in ('UID', 'SUMMARY', 'LOCATION', 'DESCRIPTION'):
                cur[name] = value
    return events


def to_ics(uid: str, title: str, start: dt.datetime, end: dt.datetime, location: str = '', description: str = '') -> str:
    esc = lambda s: s.replace('\\', '\\\\').replace(';', '\\;').replace(',', '\\,').replace('\n', '\\n')
    fmt = lambda d: d.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')
    lines = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//Azella//EN', 'BEGIN:VEVENT', f'UID:{uid}',
             f'DTSTAMP:{fmt(dt.datetime.now(UTC))}', f'DTSTART:{fmt(start)}', f'DTEND:{fmt(end)}', f'SUMMARY:{esc(title)}']
    if location:
        lines.append(f'LOCATION:{esc(location)}')
    if description:
        lines.append(f'DESCRIPTION:{esc(description)}')
    lines += ['END:VEVENT', 'END:VCALENDAR']
    return '\r\n'.join(lines) + '\r\n'


class CalDAVConnector:
    """Minimal CalDAV (RFC 4791) client for a single calendar collection URL."""
    kind = 'caldav'

    def __init__(self, url: str, user: str, password: str, client: httpx.AsyncClient | None = None):
        self.url = url.rstrip('/') + '/'
        self.client = client or httpx.AsyncClient(timeout=30, auth=(user, password))

    async def list_events(self, start: dt.datetime, end: dt.datetime, limit: int = 100) -> list[Event]:
        fmt = lambda d: d.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')
        body = f'''<?xml version="1.0" encoding="utf-8"?>
<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop><d:getetag/><c:calendar-data/></d:prop>
  <c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">
    <c:time-range start="{fmt(start)}" end="{fmt(end)}"/>
  </c:comp-filter></c:comp-filter></c:filter>
</c:calendar-query>'''
        r = await self.client.request('REPORT', self.url, content=body.encode(),
                                      headers={'Depth': '1', 'Content-Type': 'application/xml; charset=utf-8'})
        if r.status_code not in (200, 207):
            raise RuntimeError(f'CalDAV error HTTP {r.status_code}')
        events = []
        for node in safe_fromstring(r.content).iter('{urn:ietf:params:xml:ns:caldav}calendar-data'):
            events += parse_ics(node.text or '')
        return sorted(events, key=lambda e: e.start)[:limit]

    async def create_event(self, title, start, end, location='', description='', attendees=None) -> Event:
        uid = str(uuid.uuid4())
        r = await self.client.put(self.url + f'{uid}.ics', content=to_ics(uid, title, start, end, location, description).encode(),
                                  headers={'Content-Type': 'text/calendar; charset=utf-8', 'If-None-Match': '*'})
        if r.status_code not in (200, 201, 204):
            raise RuntimeError(f'CalDAV error HTTP {r.status_code}')
        return Event(uid, title, start, end, location, description, calendar='caldav')

    async def update_event(self, event_id: str, **changes) -> Event:
        r = await self.client.get(self.url + f'{event_id}.ics')
        if r.status_code >= 400:
            raise RuntimeError(f'CalDAV error HTTP {r.status_code}')
        current = parse_ics(r.text)[0]
        merged = {**current.__dict__, **changes}
        r = await self.client.put(self.url + f'{event_id}.ics', content=to_ics(event_id, merged['title'], merged['start'], merged['end'],
                                                                              merged['location'], merged['description']).encode(),
                                  headers={'Content-Type': 'text/calendar; charset=utf-8'})
        if r.status_code not in (200, 201, 204):
            raise RuntimeError(f'CalDAV error HTTP {r.status_code}')
        return Event(event_id, merged['title'], merged['start'], merged['end'], merged['location'], merged['description'], calendar='caldav')

    async def delete_event(self, event_id: str) -> dict:
        r = await self.client.delete(self.url + f'{event_id}.ics')
        if r.status_code not in (200, 204):
            raise RuntimeError(f'CalDAV error HTTP {r.status_code}')
        return {'deleted': event_id}
