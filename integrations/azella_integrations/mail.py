"""Mail connectors with one interface: Gmail API, Microsoft Graph (Outlook) and IMAP/SMTP.

Reading and drafting are normal operations. Sending, deleting and moving to
trash are exposed separately so the automation layer can require approval.
"""
from __future__ import annotations

import asyncio
import base64
import email
import email.policy
import imaplib
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import parseaddr

import httpx

from azella_modules.documents.extract import html_to_text


@dataclass
class MailMessage:
    id: str
    thread_id: str
    subject: str
    sender: str
    to: str
    date: str
    snippet: str
    body: str = ''
    unread: bool = False
    labels: list[str] = field(default_factory=list)
    attachments: list[dict] = field(default_factory=list)  # {id, filename, mime, size}

    def to_dict(self) -> dict:
        return self.__dict__.copy()


def build_mime(sender: str, to: str, subject: str, body: str, cc: str = '', in_reply_to: str = '') -> EmailMessage:
    msg = EmailMessage()
    msg['From'] = sender
    msg['To'] = to
    if cc:
        msg['Cc'] = cc
    msg['Subject'] = subject
    if in_reply_to:
        msg['In-Reply-To'] = in_reply_to
        msg['References'] = in_reply_to
    msg.set_content(body)
    return msg


def _gmail_body(payload: dict) -> tuple[str, list[dict]]:
    plain, html, attachments = '', '', []

    def walk(part):
        nonlocal plain, html
        mime = part.get('mimeType', '')
        body = part.get('body') or {}
        if part.get('filename'):
            attachments.append({'id': body.get('attachmentId', ''), 'filename': part['filename'], 'mime': mime,
                                'size': body.get('size', 0)})
        elif body.get('data') and mime == 'text/plain':
            plain += base64.urlsafe_b64decode(body['data'] + '==').decode(errors='replace')
        elif body.get('data') and mime == 'text/html':
            html += base64.urlsafe_b64decode(body['data'] + '==').decode(errors='replace')
        for p in part.get('parts') or []:
            walk(p)

    walk(payload)
    return (plain or html_to_text(html)[1]).strip(), attachments


class GmailConnector:
    API = 'https://gmail.googleapis.com/gmail/v1/users/me'
    kind = 'gmail'

    def __init__(self, oauth, client: httpx.AsyncClient | None = None):
        self.oauth = oauth
        self.client = client or httpx.AsyncClient(timeout=30)

    async def _req(self, method: str, path: str, **kw) -> dict:
        token = await self.oauth.access_token()
        r = await self.client.request(method, self.API + path, headers={'Authorization': f'Bearer {token}'}, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f'Gmail API error HTTP {r.status_code}')
        return r.json() if r.content else {}

    async def search(self, query: str = 'in:inbox', limit: int = 20) -> list[MailMessage]:
        data = await self._req('GET', '/messages', params={'q': query, 'maxResults': min(limit, 100)})
        ids = [m['id'] for m in data.get('messages', [])]
        return list(await asyncio.gather(*(self.get(i, full=False) for i in ids)))

    async def get(self, message_id: str, full: bool = True) -> MailMessage:
        params = {'format': 'full'} if full else {'format': 'metadata', 'metadataHeaders': ['From', 'To', 'Subject', 'Date']}
        m = await self._req('GET', f'/messages/{message_id}', params=params)
        headers = {h['name'].lower(): h['value'] for h in (m.get('payload') or {}).get('headers', [])}
        body, attachments = _gmail_body(m.get('payload') or {}) if full else ('', [])
        return MailMessage(m['id'], m.get('threadId', ''), headers.get('subject', ''), headers.get('from', ''),
                           headers.get('to', ''), headers.get('date', ''), m.get('snippet', ''), body,
                           'UNREAD' in m.get('labelIds', []), m.get('labelIds', []), attachments)

    async def attachment(self, message_id: str, attachment_id: str) -> bytes:
        data = await self._req('GET', f'/messages/{message_id}/attachments/{attachment_id}')
        return base64.urlsafe_b64decode(data['data'] + '==')

    async def create_draft(self, to: str, subject: str, body: str, cc: str = '', reply_to_id: str = '') -> dict:
        thread_id, in_reply_to = '', ''
        if reply_to_id:
            original = await self._req('GET', f'/messages/{reply_to_id}', params={'format': 'metadata', 'metadataHeaders': ['Message-ID']})
            thread_id = original.get('threadId', '')
            in_reply_to = next((h['value'] for h in original['payload'].get('headers', []) if h['name'].lower() == 'message-id'), '')
        raw = base64.urlsafe_b64encode(build_mime('me', to, subject, body, cc, in_reply_to).as_bytes()).decode()
        message = {'raw': raw}
        if thread_id:
            message['threadId'] = thread_id
        draft = await self._req('POST', '/drafts', json={'message': message})
        return {'draft_id': draft['id'], 'provider': 'gmail'}

    async def send_draft(self, draft_id: str) -> dict:
        sent = await self._req('POST', '/drafts/send', json={'id': draft_id})
        return {'message_id': sent.get('id'), 'provider': 'gmail'}

    async def trash(self, message_id: str) -> dict:
        await self._req('POST', f'/messages/{message_id}/trash')
        return {'trashed': message_id}


class GraphMailConnector:
    API = 'https://graph.microsoft.com/v1.0/me'
    kind = 'outlook'

    def __init__(self, oauth, client: httpx.AsyncClient | None = None):
        self.oauth = oauth
        self.client = client or httpx.AsyncClient(timeout=30)

    async def _req(self, method: str, path: str, headers: dict | None = None, **kw) -> dict:
        token = await self.oauth.access_token()
        r = await self.client.request(method, self.API + path, headers={'Authorization': f'Bearer {token}', **(headers or {})}, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f'Microsoft Graph error HTTP {r.status_code}')
        return r.json() if r.content else {}

    @staticmethod
    def _parse(m: dict) -> MailMessage:
        sender = ((m.get('from') or {}).get('emailAddress') or {})
        body = (m.get('body') or {})
        text = html_to_text(body.get('content', ''))[1] if body.get('contentType') == 'html' else body.get('content', '')
        return MailMessage(m['id'], m.get('conversationId', ''), m.get('subject', ''),
                           f"{sender.get('name', '')} <{sender.get('address', '')}>".strip(),
                           ', '.join(r['emailAddress']['address'] for r in m.get('toRecipients', [])),
                           m.get('receivedDateTime', ''), m.get('bodyPreview', ''), text, not m.get('isRead', True),
                           m.get('categories', []), [{'id': '', 'filename': '', 'mime': '', 'size': 0}] if m.get('hasAttachments') else [])

    async def search(self, query: str = '', limit: int = 20) -> list[MailMessage]:
        params = {'$top': min(limit, 50), '$select': 'id,conversationId,subject,from,toRecipients,receivedDateTime,bodyPreview,isRead,categories,hasAttachments'}
        if query:
            params['$search'] = f'"{query}"'
        data = await self._req('GET', '/messages', params=params, headers={'ConsistencyLevel': 'eventual'} if query else None)
        return [self._parse(m) for m in data.get('value', [])]

    async def get(self, message_id: str, full: bool = True) -> MailMessage:
        msg = self._parse(await self._req('GET', f'/messages/{message_id}'))
        if full:
            atts = await self._req('GET', f'/messages/{message_id}/attachments', params={'$select': 'id,name,contentType,size'})
            msg.attachments = [{'id': a['id'], 'filename': a.get('name', ''), 'mime': a.get('contentType', ''),
                                'size': a.get('size', 0)} for a in atts.get('value', [])]
        return msg

    async def attachment(self, message_id: str, attachment_id: str) -> bytes:
        data = await self._req('GET', f'/messages/{message_id}/attachments/{attachment_id}')
        return base64.b64decode(data.get('contentBytes', ''))

    async def create_draft(self, to: str, subject: str, body: str, cc: str = '', reply_to_id: str = '') -> dict:
        recipients = [{'emailAddress': {'address': a.strip()}} for a in to.split(',') if a.strip()]
        if reply_to_id:
            draft = await self._req('POST', f'/messages/{reply_to_id}/createReply')
            await self._req('PATCH', f'/messages/{draft["id"]}', json={'body': {'contentType': 'text', 'content': body}})
        else:
            payload = {'subject': subject, 'body': {'contentType': 'text', 'content': body}, 'toRecipients': recipients}
            if cc:
                payload['ccRecipients'] = [{'emailAddress': {'address': a.strip()}} for a in cc.split(',') if a.strip()]
            draft = await self._req('POST', '/messages', json=payload)
        return {'draft_id': draft['id'], 'provider': 'outlook'}

    async def send_draft(self, draft_id: str) -> dict:
        await self._req('POST', f'/messages/{draft_id}/send')
        return {'message_id': draft_id, 'provider': 'outlook'}

    async def trash(self, message_id: str) -> dict:
        await self._req('POST', f'/messages/{message_id}/move', json={'destinationId': 'deleteditems'})
        return {'trashed': message_id}


@dataclass
class ImapSettings:
    host: str
    user: str
    password: str = field(repr=False)
    port: int = 993
    smtp_host: str = ''
    smtp_port: int = 587
    sender: str = ''
    mailbox: str = 'INBOX'
    drafts_mailbox: str = 'Drafts'


class ImapConnector:
    """IMAP for reading and drafts, SMTP for approved sending (stdlib only)."""
    kind = 'imap'

    def __init__(self, settings: ImapSettings, imap_factory=None, smtp_factory=None):
        self.s = settings
        self.imap_factory = imap_factory or (lambda: imaplib.IMAP4_SSL(settings.host, settings.port,
                                                                       ssl_context=ssl.create_default_context()))
        self.smtp_factory = smtp_factory or (lambda: smtplib.SMTP(settings.smtp_host or settings.host, settings.smtp_port, timeout=30))
        self._drafts: dict[str, EmailMessage] = {}

    def _session(self):
        conn = self.imap_factory()
        conn.login(self.s.user, self.s.password)
        return conn

    def _search(self, query: str, limit: int) -> list[MailMessage]:
        conn = self._session()
        try:
            conn.select(self.s.mailbox, readonly=True)
            criteria = ['TEXT', f'"{query}"'] if query and query != 'in:inbox' else ['ALL']
            typ, data = conn.uid('SEARCH', None, *criteria)
            uids = (data[0] or b'').split()[-limit:][::-1]
            out = []
            for uid in uids:
                typ, parts = conn.uid('FETCH', uid, '(FLAGS BODY.PEEK[])')
                raw = next((p[1] for p in parts if isinstance(p, tuple)), b'')
                flags = b''.join(p[0] if isinstance(p, tuple) else p for p in parts if p)
                out.append(self._parse(uid.decode(), raw, b'\\Seen' not in flags))
            return out
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    @staticmethod
    def _parse(uid: str, raw: bytes, unread: bool) -> MailMessage:
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        body_part = msg.get_body(preferencelist=('plain', 'html'))
        body = ''
        if body_part is not None:
            body = body_part.get_content()
            if body_part.get_content_type() == 'text/html':
                body = html_to_text(body)[1]
        attachments = [{'id': str(i), 'filename': p.get_filename() or '', 'mime': p.get_content_type(),
                        'size': len(p.get_payload(decode=True) or b'')} for i, p in enumerate(msg.iter_attachments())]
        return MailMessage(uid, str(msg.get('message-id', '')), str(msg.get('subject', '')), str(msg.get('from', '')),
                           str(msg.get('to', '')), str(msg.get('date', '')), body[:200], body, unread, [], attachments)

    async def search(self, query: str = '', limit: int = 20) -> list[MailMessage]:
        return await asyncio.to_thread(self._search, query, limit)

    async def get(self, message_id: str, full: bool = True) -> MailMessage:
        def fetch():
            conn = self._session()
            try:
                conn.select(self.s.mailbox, readonly=True)
                typ, parts = conn.uid('FETCH', message_id.encode(), '(FLAGS BODY.PEEK[])')
                raw = next((p[1] for p in parts if isinstance(p, tuple)), b'')
                if not raw:
                    raise KeyError(message_id)
                return self._parse(message_id, raw, False)
            finally:
                conn.logout()
        return await asyncio.to_thread(fetch)

    async def create_draft(self, to: str, subject: str, body: str, cc: str = '', reply_to_id: str = '') -> dict:
        msg = build_mime(self.s.sender or self.s.user, to, subject, body, cc)

        def append():
            conn = self._session()
            try:
                conn.append(self.s.drafts_mailbox, '(\\Draft)', imaplib.Time2Internaldate(__import__('time').time()), msg.as_bytes())
            finally:
                conn.logout()
        await asyncio.to_thread(append)
        draft_id = f'imap-draft-{len(self._drafts) + 1}'
        self._drafts[draft_id] = msg
        return {'draft_id': draft_id, 'provider': 'imap'}

    async def send_draft(self, draft_id: str) -> dict:
        msg = self._drafts.pop(draft_id, None)
        if msg is None:
            raise KeyError('Draft not found in this session; create it again')
        return await self.send(msg)

    async def send(self, msg: EmailMessage) -> dict:
        def deliver():
            with self.smtp_factory() as smtp:
                smtp.starttls(context=ssl.create_default_context())
                smtp.login(self.s.user, self.s.password)
                smtp.send_message(msg)
        await asyncio.to_thread(deliver)
        return {'message_id': str(msg.get('Message-ID', '')), 'provider': 'smtp', 'to': parseaddr(msg['To'])[1]}

    async def trash(self, message_id: str) -> dict:
        raise NotImplementedError('Deleting mail over IMAP is disabled in Azella')


IMPORTANT_HINTS = ('urgent', 'deadline', 'invoice', 'contract', 'court', 'tax', 'payment', 'срочно', 'договор', 'счёт',
                   'суд', 'налог', 'līgums', 'rēķins', 'termiņš')


def classify(message: MailMessage, important_senders: set[str] | None = None) -> str:
    """Cheap rule-based triage used before (or instead of) model classification."""
    sender = parseaddr(message.sender)[1].lower()
    text = f'{message.subject} {message.snippet}'.lower()
    if important_senders and sender in important_senders:
        return 'important'
    if any(h in text for h in IMPORTANT_HINTS):
        return 'important'
    if any(k in sender for k in ('noreply', 'no-reply', 'newsletter', 'marketing')) or 'unsubscribe' in message.body.lower():
        return 'bulk'
    return 'normal'
