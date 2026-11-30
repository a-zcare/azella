"""Offline startup checks. Never connects, sends messages, or prints secrets."""
import os
from pathlib import Path
import sys
from dataclasses import dataclass, field
from .core import Settings
from .standalone import StandaloneSettings

FLAGS = ('DISCORD_SYNC_COMMANDS', 'DISCORD_DELIVERY_ENABLED',
         'DISCORD_CONVERSATIONS_ENABLED', 'DISCORD_VERIFY_MEMBERS')


@dataclass(frozen=True)
class Environment:
    backend: Settings | StandaloneSettings
    token: str = field(repr=False)
    flags: dict


def required(env, name):
    value = env.get(name, '')
    if not value or value != value.strip():
        raise ValueError(name + ': required, without surrounding whitespace')
    return value


def load_environment(env=None):
    env = os.environ if env is None else env
    mode = env.get('AZELLA_MODE') or ('core' if env.get('AZELLA_CORE_URL') else 'standalone')
    if mode not in ('core', 'standalone'):
        raise ValueError('AZELLA_MODE: use core or standalone')
    token = required(env, 'DISCORD_BOT_TOKEN')
    flags = {}
    for name in FLAGS:
        value = env.get(name, 'false')
        if value not in ('true', 'false'):
            raise ValueError(name + ': use true or false')
        flags[name] = value == 'true'

    if mode == 'core':
        backend = Settings(required(env, 'AZELLA_CORE_URL'),
                           required(env, 'AZELLA_CORE_KEY_ID'),
                           required(env, 'AZELLA_CORE_SECRET'))
    else:
        for name in FLAGS[1:]:
            if flags[name]:
                raise ValueError(name + ': requires Core mode')
        owner = required(env, 'AZELLA_STANDALONE_OWNER_ID')
        if not (owner.isascii() and owner.isdecimal() and 0 < len(owner) <= 20
                and 0 < int(owner) < 2**64):
            raise ValueError('AZELLA_STANDALONE_OWNER_ID: use a Discord user ID')
        provider = env.get('AZELLA_AI_PROVIDER', 'ollama')
        if provider not in ('ollama', 'openai'):
            raise ValueError('AZELLA_AI_PROVIDER: use ollama or openai')
        model = required(env, 'AZELLA_AI_MODEL')
        key = required(env, 'OPENAI_API_KEY') if provider == 'openai' else ''
        backend = StandaloneSettings(int(owner), provider, model, key,
                                     env.get('OLLAMA_BASE_URL') or 'http://127.0.0.1:11434')
    return Environment(backend, token, flags)


def main():
    from dotenv import load_dotenv
    load_dotenv(Path.cwd() / '.env')
    try:
        settings = load_environment()
    except ValueError as error:
        print('Configuration check failed: ' + str(error), file=sys.stderr)
        return 1
    print('Offline configuration check passed. Credentials were not contacted or verified.')
    for name, enabled in settings.flags.items():
        print(name + '=' + ('true' if enabled else 'false'))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
