"""Azella Notifications: a stored inbox plus delivery channels.

Channels: Telegram Bot API, Discord webhook, ntfy, e-mail (SMTP) and the log.
Every notification is stored first, so Studio shows it even when delivery
fails; delivery errors are recorded, never raised into the caller's task.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage

import httpx

from azella_modules.common.db import Database, new_id, now
from azella_modules.security.secrets import redact

log = logging.getLogger('azella.notifications')


@dataclass
class Channel:
    name: str
    kind: str                 # telegram | discord_webhook | ntfy | email | log
    settings: dict = field(default_factory=dict)


def channels_from_env(env: dict | None = None) -> list[Channel]:
    env = dict(os.environ if env is None else env)
    out = [Channel('log', 'log')]
    token = env.get('AZELLA_NOTIFY_TELEGRAM_TOKEN') or env.get('BOT_TOKEN')
    chat = env.get('AZELLA_NOTIFY_TELEGRAM_CHAT_ID') or env.get('OWNER_NOTIFICATION_CHAT_ID') or env.get('OWNER_ID')
    if token and chat:
        out.append(Channel('telegram', 'telegram', {'token': token, 'chat_id': chat}))
    if env.get('AZELLA_NOTIFY_DISCORD_WEBHOOK'):
        out.append(Channel('discord', 'discord_webhook', {'url': env['AZELLA_NOTIFY_DISCORD_WEBHOOK']}))
    if env.get('AZELLA_NOTIFY_NTFY_URL'):
        out.append(Channel('ntfy', 'ntfy', {'url': env['AZELLA_NOTIFY_NTFY_URL'], 'token': env.get('AZELLA_NOTIFY_NTFY_TOKEN', '')}))
    if env.get('AZELLA_NOTIFY_EMAIL_TO') and env.get('SMTP_HOST'):
        out.append(Channel('email', 'email', {'to': env['AZELLA_NOTIFY_EMAIL_TO'], 'host': env['SMTP_HOST'],
                                              'port': int(env.get('SMTP_PORT', 587)), 'user': env.get('SMTP_USER', ''),
                                              'password': env.get('SMTP_PASSWORD', ''), 'sender': env.get('SMTP_FROM', env.get('SMTP_USER', ''))}))
    return out


class Notifier:
    def __init__(self, db: Database, channels: list[Channel] | None = None, client: httpx.AsyncClient | None = None):
        self.db = db
        self.channels = {c.name: c for c in (channels if channels is not None else channels_from_env())}
        self._client = client
        db.executescript('''CREATE TABLE IF NOT EXISTS notifications (
            id TEXT PRIMARY KEY, ts REAL NOT NULL, user_id TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
            level TEXT NOT NULL, source TEXT NOT NULL, channels TEXT NOT NULL, delivery TEXT NOT NULL, read_at REAL,
            relayed_at REAL)''')

    async def send(self, title: str, body: str = '', *, user: str = 'owner', level: str = 'info', source: str = '',
                   channels: list[str] | None = None, deliver: bool = True) -> dict:
        """Store a notification and deliver it to the owner's channels.

        ``deliver=False`` only stores it; bots relay such notifications to
        their own users through :meth:`relay_pending` (never to the owner).
        """
        title, body = redact(title)[:200], redact(body)[:3500]
        if user != 'owner':
            deliver = False  # owner channels are never used for other users
        targets = (channels or [n for n in self.channels if n != 'log'] or ['log']) if deliver else []
        nid = new_id('ntf_')
        delivery: dict[str, str] = {}
        for name in targets:
            channel = self.channels.get(name)
            if channel is None:
                delivery[name] = 'not configured'
                continue
            try:
                await self._deliver(channel, title, body, level)
                delivery[name] = 'sent'
            except Exception as exc:  # delivery must never break the task that notifies
                delivery[name] = f'failed: {type(exc).__name__}'
                log.warning('Notification channel %s failed: %s', name, type(exc).__name__)
        self.db.execute('INSERT INTO notifications VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                        (nid, now(), user, title, body, level, source, ','.join(targets), json.dumps(delivery), None,
                         None if not deliver else now()))
        return {'id': nid, 'delivery': delivery}

    async def _deliver(self, channel: Channel, title: str, body: str, level: str) -> None:
        s = channel.settings
        text = f'{title}\n\n{body}'.strip()
        if channel.kind == 'log':
            log.info('[%s] %s', level, text.replace('\n', ' | '))
            return
        client = self._client or httpx.AsyncClient(timeout=15, follow_redirects=False)
        try:
            if channel.kind == 'telegram':
                r = await client.post(f'https://api.telegram.org/bot{s["token"]}/sendMessage',
                                      json={'chat_id': s['chat_id'], 'text': text[:4000], 'disable_web_page_preview': True})
            elif channel.kind == 'discord_webhook':
                r = await client.post(s['url'], json={'content': text[:1900], 'allowed_mentions': {'parse': []}})
            elif channel.kind == 'ntfy':
                headers = {'Title': title.encode('ascii', 'ignore').decode()[:120]}
                if s.get('token'):
                    headers['Authorization'] = f'Bearer {s["token"]}'
                r = await client.post(s['url'], content=body.encode() or title.encode(), headers=headers)
            elif channel.kind == 'email':
                await asyncio.to_thread(self._email, s, title, body)
                return
            else:
                raise ValueError(f'Unknown channel kind {channel.kind}')
            r.raise_for_status()
        finally:
            if self._client is None:
                await client.aclose()

    @staticmethod
    def _email(s: dict, title: str, body: str) -> None:
        msg = EmailMessage()
        msg['From'], msg['To'], msg['Subject'] = s['sender'], s['to'], title
        msg.set_content(body or title)
        with smtplib.SMTP(s['host'], s['port'], timeout=30) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            if s.get('user'):
                smtp.login(s['user'], s['password'])
            smtp.send_message(msg)

    def inbox(self, user: str = 'owner', unread_only: bool = False, limit: int = 100) -> list[dict]:
        extra = ' AND read_at IS NULL' if unread_only else ''
        rows = self.db.query(f'SELECT * FROM notifications WHERE user_id=?{extra} ORDER BY ts DESC LIMIT ?', (user, limit))
        for r in rows:
            r['delivery'] = json.loads(r['delivery'])
        return rows

    def relay_pending(self, user_prefix: str, limit: int = 50) -> list[dict]:
        """Stored-only notifications for users of one platform, e.g. ``user:telegram:``."""
        return self.db.query('SELECT id, user_id, title, body, level, ts FROM notifications WHERE relayed_at IS NULL '
                             'AND user_id LIKE ? ORDER BY ts LIMIT ?', (user_prefix.replace('%', '') + '%', limit))

    def mark_relayed(self, notification_id: str, user_prefix: str) -> bool:
        return self.db.execute('UPDATE notifications SET relayed_at=? WHERE id=? AND user_id LIKE ? AND relayed_at IS NULL',
                               (now(), notification_id, user_prefix.replace('%', '') + '%')) > 0

    def mark_read(self, user: str, notification_id: str) -> bool:
        return self.db.execute('UPDATE notifications SET read_at=? WHERE id=? AND user_id=?', (now(), notification_id, user)) > 0
