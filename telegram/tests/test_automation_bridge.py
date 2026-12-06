from types import SimpleNamespace

import pytest

from azella import automation_bridge as bridge
from azella_core.automation_client import AutomationError


class FakeBot:
    def __init__(self):
        self.actions, self.sent = [], []

    async def send_chat_action(self, chat_id, action):
        self.actions.append(action)

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))

    async def download(self, file_id, destination):
        destination.write(b'OggS-fake')


class FakeMessage:
    def __init__(self, chat_type='private', user_id=7, reply=None):
        self.chat = SimpleNamespace(type=chat_type, id=user_id)
        self.from_user = SimpleNamespace(id=user_id)
        self.reply_to_message = reply
        self.bot = FakeBot()
        self.answers = []

    async def answer(self, text, **kw):
        self.answers.append(text)


class FakeClient:
    def __init__(self):
        self.calls = []

    async def ask(self, user, text, channel, conversation_id=None, wait=60):
        self.calls.append(('ask', user, text, channel, conversation_id))
        return {'id': 'tsk_1', 'status': 'waiting_approval', 'approvals': [{'id': 'apr_1', 'summary': 'Send e-mail to a@x', 'digest': 'd' * 64}]}

    async def approvals(self, user):
        return [{'id': 'apr_1', 'summary': 'Send e-mail to a@x', 'digest': 'd' * 64}]

    async def decide(self, user, approval_id, approve, digest=None):
        self.calls.append(('decide', user, approval_id, approve, digest))
        return {}

    async def transcribe(self, user, audio, filename='voice.ogg'):
        self.calls.append(('transcribe', audio))
        return {'text': 'remind me to call mum'}

    async def tasks(self, user, limit=10):
        raise AutomationError(0, 'down')

    async def relay_pending(self, platform):
        return [{'id': 'n1', 'user_id': 'user:telegram:42', 'title': 'Reminder', 'body': 'Stretch'}]

    async def relay_done(self, platform, nid):
        self.calls.append(('relay_done', platform, nid))


def handler(router, name):
    for h in router.message.handlers:
        for f in h.filters or []:
            cmd = getattr(f.callback, 'commands', None)
            if cmd and name in cmd:
                return h.callback
    raise LookupError(name)


async def test_assistant_shows_approval_and_approve_passes_digest():
    client = FakeClient()
    router = bridge.build_router(client)
    msg = FakeMessage()
    await handler(router, 'assistant')(msg, SimpleNamespace(args='send the contract'))
    assert client.calls[0] == ('ask', 'user:telegram:7', 'send the contract', 'telegram', 'telegram:7')
    assert 'Approval needed' in msg.answers[0] and '/approve apr_1' in msg.answers[0]
    await handler(router, 'approve')(msg, SimpleNamespace(args='apr_1'))
    assert client.calls[-1] == ('decide', 'user:telegram:7', 'apr_1', True, 'd' * 64)
    await handler(router, 'reject')(msg, SimpleNamespace(args='apr_unknown'))
    assert 'does not exist' in msg.answers[-1]


async def test_group_chats_are_refused_and_errors_explained():
    client = FakeClient()
    router = bridge.build_router(client)
    group = FakeMessage(chat_type='supergroup')
    await handler(router, 'assistant')(group, SimpleNamespace(args='what is my salary'))
    assert client.calls == [] and 'private chat' in group.answers[0]
    msg = FakeMessage()
    await handler(router, 'tasks')(msg, SimpleNamespace(args=''))
    assert 'not reachable' in msg.answers[0]


async def test_voice_reply_is_transcribed_then_sent():
    client = FakeClient()
    router = bridge.build_router(client)
    voice = SimpleNamespace(voice=SimpleNamespace(file_id='f', file_size=1000))
    msg = FakeMessage(reply=voice)
    await handler(router, 'assistant')(msg, SimpleNamespace(args=''))
    assert client.calls[0] == ('transcribe', b'OggS-fake')
    assert client.calls[1][2] == 'remind me to call mum'


async def test_relay_worker_delivers_and_marks(monkeypatch):
    client, bot = FakeClient(), FakeBot()

    async def stop(_):
        raise SystemExit

    monkeypatch.setattr(bridge.asyncio, 'sleep', stop)
    with pytest.raises(SystemExit):
        await bridge.relay_worker(bot, client)
    assert bot.sent == [(42, 'Reminder\n\nStretch')] and client.calls == [('relay_done', 'telegram', 'n1')]


def test_bridge_commands_do_not_shadow_existing_commands():
    import re
    from pathlib import Path
    root = Path(bridge.__file__).parent
    existing = set()
    for path in root.glob('*.py'):
        if path.name == 'automation_bridge.py':
            continue
        for group in re.findall(r"Command\(([^)]*)\)", path.read_text()):
            existing.update(re.findall(r"'([a-z_]+)'", group))
    assert existing and not (set(bridge.COMMANDS) & existing), set(bridge.COMMANDS) & existing


def test_install_is_disabled_without_configuration(monkeypatch):
    monkeypatch.delenv('AZELLA_AUTOMATION_URL', raising=False)
    monkeypatch.delenv('AZELLA_AUTOMATION_TOKEN', raising=False)
    tasks = []
    assert bridge.install(SimpleNamespace(include_router=lambda r: tasks.append(r)), tasks, None) is None and tasks == []
