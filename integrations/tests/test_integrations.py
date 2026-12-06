"""Connector tests against mocked HTTP/IMAP. They prove request shapes and parsing,
not live access to real Google, Microsoft, GitHub or mail accounts."""
import base64
import datetime as dt
import json
import time
from email.message import EmailMessage

import httpx
import pytest

from azella_integrations.calendar import (CalDAVConnector, Event, GoogleCalendarConnector, GraphCalendarConnector, conflicts,
                                          daily_agenda, parse_ics, to_ics)
from azella_integrations.mail import GmailConnector, GraphMailConnector, ImapConnector, ImapSettings, MailMessage, classify
from azella_integrations.oauth import GOOGLE, OAuthClient, scopes_for
from azella_integrations.services import FilesystemConnector, GitHubConnector, N8nConnector, WebDenied, WebMonitor, feed_text
from azella_modules.common.db import Database
from azella_modules.security import crypto
from azella_modules.security.sandbox import PathPolicy

UTC = dt.UTC


class StaticOAuth:
    async def access_token(self):
        return 'access-1'


def client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def b64(s):
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip('=')


@pytest.mark.skipif(not crypto.available(), reason='cryptography not installed')
async def test_oauth_pkce_exchange_and_refresh(tmp_path):
    vault = crypto.TokenVault(Database(tmp_path / 'v.db'), b'k' * 32)
    calls = []

    def handler(request):
        form = dict(x.split('=', 1) for x in request.content.decode().split('&'))
        calls.append(form)
        return httpx.Response(200, json={'access_token': f'at-{len(calls)}', 'refresh_token': 'rt', 'expires_in': 3600}
                              if form['grant_type'] == 'authorization_code' else {'access_token': 'at-new', 'expires_in': 3600})

    oauth = OAuthClient(GOOGLE, vault, client=client(handler), env={'GOOGLE_OAUTH_CLIENT_ID': 'cid'})
    provider, scopes = scopes_for(['gmail.read', 'calendar.read'])
    assert provider is GOOGLE and len(scopes) == 2
    url, state, verifier = oauth.authorization_url(scopes, 'http://127.0.0.1:9/callback')
    assert 'code_challenge_method=S256' in url and 'access_type=offline' in url and state in url
    await oauth.exchange('code1', verifier, 'http://127.0.0.1:9/callback', scopes)
    assert calls[0]['code_verifier'] == verifier
    assert await oauth.access_token() == 'at-1'
    token = vault.get(oauth.key)
    token['expires_at'] = time.time() - 1
    vault.put(oauth.key, token)
    assert await oauth.access_token() == 'at-new' and vault.get(oauth.key)['refresh_token'] == 'rt'
    assert oauth.connected()['scopes'] == scopes and oauth.disconnect()
    with pytest.raises(PermissionError):
        await oauth.access_token()


async def test_gmail_search_read_draft_send():
    sent = []

    def handler(request):
        assert request.headers['authorization'] == 'Bearer access-1'
        path = request.url.path
        sent.append((request.method, path))
        if path.endswith('/messages') and request.method == 'GET':
            return httpx.Response(200, json={'messages': [{'id': 'm1'}]})
        if path.endswith('/messages/m1'):
            return httpx.Response(200, json={'id': 'm1', 'threadId': 't1', 'snippet': 'Invoice attached', 'labelIds': ['UNREAD'],
                                             'payload': {'headers': [{'name': 'Subject', 'value': 'Invoice 42'},
                                                                     {'name': 'From', 'value': 'Shop <billing@shop.example>'},
                                                                     {'name': 'Message-ID', 'value': '<abc@shop>'}],
                                                         'mimeType': 'multipart/mixed', 'parts': [
                                                             {'mimeType': 'text/plain', 'body': {'data': b64('Total 40 EUR')}},
                                                             {'mimeType': 'application/pdf', 'filename': 'inv.pdf', 'body': {'attachmentId': 'a1', 'size': 10}}]}})
        if path.endswith('/drafts') and request.method == 'POST':
            raw = json.loads(request.content)['message']['raw']
            assert b'In-Reply-To: <abc@shop>' in base64.urlsafe_b64decode(raw + '==')
            return httpx.Response(200, json={'id': 'd1'})
        if path.endswith('/drafts/send'):
            return httpx.Response(200, json={'id': 'sent1'})
        return httpx.Response(404)

    gmail = GmailConnector(StaticOAuth(), client(handler))
    found = await gmail.search('invoice')
    assert found[0].subject == 'Invoice 42' and found[0].unread
    full = await gmail.get('m1')
    assert full.body == 'Total 40 EUR' and full.attachments[0]['filename'] == 'inv.pdf'
    assert classify(full) == 'important'
    draft = await gmail.create_draft('billing@shop.example', 'Re: Invoice 42', 'Thanks', reply_to_id='m1')
    assert draft['draft_id'] == 'd1'
    assert (await gmail.send_draft('d1'))['message_id'] == 'sent1'


async def test_outlook_mail_and_calendar():
    def handler(request):
        p = request.url.path
        if p.endswith('/me/messages') and request.method == 'GET':
            assert request.headers['consistencylevel'] == 'eventual'
            return httpx.Response(200, json={'value': [{'id': 'o1', 'subject': 'Hi', 'from': {'emailAddress': {'name': 'A', 'address': 'a@x'}},
                                                        'toRecipients': [{'emailAddress': {'address': 'me@x'}}], 'isRead': False,
                                                        'bodyPreview': 'hello'}]})
        if p.endswith('/me/messages') and request.method == 'POST':
            body = json.loads(request.content)
            assert body['toRecipients'][0]['emailAddress']['address'] == 'b@x'
            return httpx.Response(201, json={'id': 'draft-o'})
        if p.endswith('/calendarView'):
            return httpx.Response(200, json={'value': [{'id': 'e1', 'subject': 'Standup', 'start': {'dateTime': '2026-12-07T09:00:00.0000000', 'timeZone': 'UTC'},
                                                        'end': {'dateTime': '2026-12-07T09:15:00.0000000', 'timeZone': 'UTC'}}]})
        if p.endswith('/me/events'):
            body = json.loads(request.content)
            return httpx.Response(201, json={'id': 'e2', 'subject': body['subject'], 'start': body['start'], 'end': body['end']})
        return httpx.Response(404)

    mail = GraphMailConnector(StaticOAuth(), client(handler))
    msgs = await mail.search('hello')
    assert msgs[0].unread and msgs[0].sender == 'A <a@x>'
    assert (await mail.create_draft('b@x', 'S', 'B'))['draft_id'] == 'draft-o'
    cal = GraphCalendarConnector(StaticOAuth(), client(handler))
    start = dt.datetime(2026, 12, 7, tzinfo=UTC)
    events = await cal.list_events(start, start + dt.timedelta(days=1))
    assert events[0].title == 'Standup' and events[0].start.hour == 9
    created = await cal.create_event('Lunch', start.replace(hour=12), start.replace(hour=13))
    assert created.id == 'e2' and created.end.hour == 13


async def test_google_calendar_paging_and_conflicts():
    pages = {None: {'items': [{'id': 'a', 'summary': 'Call', 'start': {'dateTime': '2026-12-07T10:00:00+02:00'},
                               'end': {'dateTime': '2026-12-07T11:00:00+02:00'}}], 'nextPageToken': 'p2'},
             'p2': {'items': [{'id': 'b', 'summary': 'Dentist', 'start': {'dateTime': '2026-12-07T10:30:00+02:00'},
                               'end': {'dateTime': '2026-12-07T11:30:00+02:00'}},
                              {'id': 'c', 'summary': 'Holiday', 'start': {'date': '2026-12-07'}, 'end': {'date': '2026-12-08'}}]}}

    def handler(request):
        return httpx.Response(200, json=pages[request.url.params.get('pageToken')])

    cal = GoogleCalendarConnector(StaticOAuth(), client(handler))
    start = dt.datetime(2026, 12, 7, tzinfo=UTC)
    events = await cal.list_events(start, start + dt.timedelta(days=1))
    assert [e.id for e in events] == ['a', 'b', 'c'] and events[2].all_day
    assert [(a.id, b.id) for a, b in conflicts(events)] == [('a', 'b')]
    agenda = daily_agenda(events, 'Europe/Riga')
    assert '10:00–11:00 Call' in agenda and 'Conflicts: Call / Dentist' in agenda
    candidate = Event('new', 'New', events[0].start, events[0].end)
    assert len(conflicts(events, candidate)) == 2


async def test_caldav_report_and_put():
    ics = to_ics('u1', 'Tax, deadline', dt.datetime(2027, 1, 15, 9, tzinfo=UTC), dt.datetime(2027, 1, 15, 10, tzinfo=UTC))
    assert parse_ics(ics)[0].title == 'Tax, deadline'

    def handler(request):
        if request.method == 'REPORT':
            assert request.headers['depth'] == '1' and b'time-range' in request.content
            xml = ('<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:response><d:propstat><d:prop>'
                   f'<c:calendar-data>{ics}</c:calendar-data></d:prop></d:propstat></d:response></d:multistatus>')
            return httpx.Response(207, content=xml.encode())
        if request.method == 'PUT':
            assert request.headers['if-none-match'] == '*' and b'SUMMARY:Lunch' in request.content
            return httpx.Response(201)
        return httpx.Response(405)

    dav = CalDAVConnector('https://dav.example/cal/me', 'u', 'p', client(handler))
    events = await dav.list_events(dt.datetime(2027, 1, 1, tzinfo=UTC), dt.datetime(2027, 2, 1, tzinfo=UTC))
    assert events[0].title == 'Tax, deadline'
    created = await dav.create_event('Lunch', dt.datetime(2027, 1, 2, 12, tzinfo=UTC), dt.datetime(2027, 1, 2, 13, tzinfo=UTC))
    assert created.title == 'Lunch'


class FakeIMAP:
    def __init__(self, raw):
        self.raw, self.appended = raw, []

    def login(self, u, p):
        assert p == 'app-password'

    def select(self, box, readonly=False):
        return 'OK', [b'1']

    def uid(self, cmd, *args):
        if cmd == 'SEARCH':
            return 'OK', [b'7']
        return 'OK', [(b'7 (FLAGS () BODY[] {100}', self.raw), b')']

    def append(self, box, flags, date, data):
        self.appended.append((box, data))

    def logout(self):
        pass


class FakeSMTP:
    sent = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context=None):
        pass

    def login(self, u, p):
        pass

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


async def test_imap_read_draft_and_smtp_send():
    msg = EmailMessage()
    msg['From'], msg['To'], msg['Subject'] = 'boss@example.com', 'me@example.com', 'Deadline tomorrow'
    msg.set_content('Please send the report.')
    fake = FakeIMAP(msg.as_bytes())
    conn = ImapConnector(ImapSettings('imap.example', 'me@example.com', 'app-password'), lambda: fake, FakeSMTP)
    found = await conn.search('report')
    assert found[0].subject == 'Deadline tomorrow' and found[0].unread and classify(found[0]) == 'important'
    draft = await conn.create_draft('boss@example.com', 'Re: Deadline', 'Done.')
    assert fake.appended[0][0] == 'Drafts'
    result = await conn.send_draft(draft['draft_id'])
    assert result['to'] == 'boss@example.com' and FakeSMTP.sent
    with pytest.raises(NotImplementedError):
        await conn.trash('7')


async def test_github_connector():
    def handler(request):
        assert request.headers['authorization'] == 'Bearer ghs_test'
        if request.method == 'POST':
            assert json.loads(request.content)['title'] == 'Bug'
            return httpx.Response(201, json={'number': 5, 'html_url': 'https://github.com/o/r/issues/5'})
        return httpx.Response(200, json=[{'number': 1, 'title': 'Fix', 'state': 'open', 'html_url': 'u',
                                          'user': {'login': 'x'}, 'updated_at': 'now', 'pull_request': {}}])

    gh = GitHubConnector('ghs_test', client(handler))
    assert (await gh.issues('o/r'))[0]['is_pr']
    assert (await gh.create_issue('o/r', 'Bug'))['number'] == 5


def test_filesystem_connector(tmp_path):
    root = tmp_path / 'files'
    root.mkdir()
    fs = FilesystemConnector(PathPolicy.from_strings([str(root)]), trash_dir=tmp_path / 'trash')
    fs.write_text('notes/a.txt', 'hello')
    with pytest.raises(FileExistsError):
        fs.write_text('notes/a.txt', 'again')
    assert fs.read_text('notes/a.txt') == 'hello'
    assert [x['name'] for x in fs.list('notes')] == ['a.txt']
    fs.move('notes/a.txt', 'archive/a.txt')
    trashed = fs.trash('archive/a.txt')
    assert not (root / 'archive' / 'a.txt').exists() and 'recoverable_at' in trashed
    with pytest.raises(PermissionError):
        fs.read_text(str(tmp_path / 'trash'))
    with pytest.raises(PermissionError):
        FilesystemConnector(PathPolicy.from_strings([str(root)])).trash('x')


async def test_web_monitor_detects_change_respects_robots_and_auth(tmp_path):
    state = {'body': '<html><p>Price: 100</p></html>'}

    def handler(request):
        if request.url.path == '/robots.txt':
            return httpx.Response(200, text='User-agent: *\nDisallow: /private')
        if request.url.path == '/login':
            return httpx.Response(401)
        return httpx.Response(200, text=state['body'], headers={'content-type': 'text/html'})

    mon = WebMonitor(Database(tmp_path / 'w.db'), client(handler), resolve_check=False)
    first = await mon.check('https://shop.example/item', contains='Price')
    assert first['first_check'] and not first['changed'] and first['condition_met']
    assert not (await mon.check('https://shop.example/item'))['changed']
    state['body'] = '<html><p>Price: 80</p></html>'
    second = await mon.check('https://shop.example/item')
    assert second['changed'] and '+Price: 80' in second['diff']
    with pytest.raises(WebDenied):
        await mon.check('https://shop.example/private/page')
    with pytest.raises(WebDenied):
        await mon.check('https://shop.example/login')


async def test_web_monitor_blocks_private_addresses(tmp_path):
    mon = WebMonitor(Database(tmp_path / 'w.db'), client(lambda r: httpx.Response(200)))
    for url in ['http://127.0.0.1:8080/', 'http://10.0.0.5/', 'file:///etc/passwd', 'https://u:p@example.com/']:
        with pytest.raises(WebDenied):
            await mon.check(url)


def test_feed_parsing():
    rss = '<?xml version="1.0"?><rss><channel><item><title>New law</title><link>https://x/1</link></item></channel></rss>'
    assert feed_text(rss) == 'New law https://x/1'


async def test_n8n_trigger():
    def handler(request):
        assert request.headers['authorization'] == 'Bearer n8n-secret'
        return httpx.Response(200, json={'ok': True})

    n8n = N8nConnector({'invoice': 'https://n8n.local/webhook/abc'}, 'n8n-secret', client(handler))
    assert (await n8n.trigger('invoice', {'x': 1}))['response'] == {'ok': True}
    with pytest.raises(KeyError):
        await n8n.trigger('missing', {})
    assert MailMessage('1', '', 'Newsletter', 'news@noreply.example', '', '', '').subject
