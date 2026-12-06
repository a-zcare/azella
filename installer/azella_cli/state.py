"""Installation state ($AZELLA_HOME/state.json), config generation and validation."""
from __future__ import annotations

import json
import os
import re
import stat
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

from azella_cli.registry import MODULES, PROFILES


def home_dir() -> Path:
    return Path(os.getenv('AZELLA_HOME', Path.home() / '.azella')).expanduser()


@dataclass
class State:
    profile: str = 'custom'
    modules: list[str] = field(default_factory=list)
    mode: str = 'native'              # native | docker
    source: str = ''                  # repository checkout used for install/update
    service_manager: str = 'process'  # systemd | process | docker
    role: str = ''
    version: str = ''
    commit: str = ''
    previous_commit: str = ''
    installed_at: float = 0.0
    updated_at: float = 0.0

    @classmethod
    def load(cls, home: Path) -> State:
        path = home / 'state.json'
        if not path.exists():
            raise FileNotFoundError(f'Azella is not set up in {home}; run "azella setup" first')
        data = json.loads(path.read_text())
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    def save(self, home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        tmp = home / 'state.json.tmp'
        tmp.write_text(json.dumps(asdict(self), indent=2))
        os.replace(tmp, home / 'state.json')


def toml_value(v) -> str:
    if isinstance(v, bool):
        return 'true' if v else 'false'
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, (list, tuple)):
        return '[' + ', '.join(toml_value(x) for x in v) + ']'
    if isinstance(v, dict):
        return '{ ' + ', '.join(f'{_key(k)} = {toml_value(x)}' for k, x in v.items()) + ' }'
    raise TypeError(type(v))


def _key(k: str) -> str:
    return k if re.fullmatch(r'[A-Za-z0-9_-]+', k) else json.dumps(k)


def dump_toml(data: dict, path: tuple[str, ...] = ()) -> str:
    """Minimal TOML writer: scalars and arrays first, nested dicts as [tables]."""
    scalars = [(k, v) for k, v in data.items() if not isinstance(v, dict)]
    tables = [(k, v) for k, v in data.items() if isinstance(v, dict)]
    lines = []
    if path and (scalars or not tables):
        lines.append('[' + '.'.join(_key(p) for p in path) + ']')
    lines += [f'{_key(k)} = {toml_value(v)}' for k, v in scalars]
    text = '\n'.join(lines)
    for k, v in tables:
        text += '\n\n' + dump_toml(v, path + (k,))
    return text.strip('\n') + '\n'


def default_config(profile: str, modules: list[str], timezone: str = 'UTC', role: str = '') -> dict:
    cfg: dict = {
        'instance': {'id': 'default', 'timezone': timezone},
        'modules': {'enabled': modules},
        'automation': {'max_parallel_tasks': 2},
        'memory': {'save_conversations': True, 'embeddings': 'local'},
        'knowledge': {'ocr': 'ocr' in modules, 'roots': []},
        'policy': {'filesystem_roots': [], 'shell_allowlist': [], 'approval_ttl': 900, 'max_steps': 8},
        'ai': {'routes': {}, 'limits': {'daily_cost': 1.0, 'monthly_cost': 10.0, 'max_concurrency': 2, 'retries': 2}},
        'backup': {'keep': 7},
    }
    prof = PROFILES.get(profile)
    if prof:
        for section, values in prof.settings.items():
            cfg.setdefault(section, {}).update(values)
    if role:
        cfg['instance']['role'] = role
    return cfg


CONFIG_HEADER = '''# Azella configuration. Secrets do not belong here: put API keys and tokens in
# the .env file next to this folder and reference them by variable name.
#
# AI providers: without an [ai.providers] table Azella discovers providers from
# the environment (OPENAI_API_KEY + OPENAI_MODEL, GEMINI_API_KEY + GEMINI_MODEL,
# ANTHROPIC_API_KEY + ANTHROPIC_MODEL, OLLAMA_MODEL, ...). Example:
#
# [ai.providers.gemini]
# kind = "gemini"
# api_key_env = "GEMINI_API_KEY"
# models = ["gemini-2.5-flash"]
# max_data_class = "personal"     # public | personal | sensitive | secret
#
# [ai.routes]
# default = ["gemini:gemini-2.5-flash", "ollama:qwen3:4b"]
# embed = ["ollama:nomic-embed-text"]
'''


def write_config(home: Path, cfg: dict, overwrite: bool = False) -> Path:
    path = home / 'config' / 'azella.toml'
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and not overwrite:
        return path
    text = CONFIG_HEADER + dump_toml(cfg)
    tomllib.loads(text)  # never write a file we cannot read back
    path.write_text(text)
    return path


def read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        v = v.strip()
        if ' #' in v and not v.startswith(('"', "'")):
            v = v.split(' #', 1)[0].strip()
        out[k.strip().removeprefix('export ').strip()] = v.strip('"\'')
    return out


def validate(home: Path, state: State | None = None) -> list[tuple[str, str]]:
    """Return a list of (level, message); level is error, warning or ok."""
    results: list[tuple[str, str]] = []
    cfg_path = home / 'config' / 'azella.toml'
    cfg: dict = {}
    if cfg_path.exists():
        try:
            cfg = tomllib.loads(cfg_path.read_text())
            results.append(('ok', f'{cfg_path} parses'))
        except tomllib.TOMLDecodeError as exc:
            results.append(('error', f'{cfg_path}: {exc}'))
    else:
        results.append(('warning', f'{cfg_path} missing; defaults are used'))
    env_path = home / '.env'
    env = {**read_env(env_path), **{k: v for k, v in os.environ.items() if k.isupper()}}
    if env_path.exists():
        mode = stat.S_IMODE(env_path.stat().st_mode)
        if os.name == 'posix' and mode & 0o077:
            results.append(('error', f'{env_path} is readable by other users (chmod 600 {env_path})'))
        else:
            results.append(('ok', '.env permissions are private'))
    modules = state.modules if state else cfg.get('modules', {}).get('enabled', [])
    for name in modules:
        m = MODULES.get(name)
        if m is None:
            results.append(('error', f'Unknown module {name} in configuration'))
            continue
        missing = [k for k in m.env_required if not env.get(k)]
        if missing:
            results.append(('error', f'{name}: set {", ".join(missing)} in .env'))
    if 'telegram' in modules and env.get('BOT_TOKEN') and not re.fullmatch(r'\d{6,12}:[A-Za-z0-9_-]{30,}', env['BOT_TOKEN']):
        results.append(('error', 'BOT_TOKEN does not look like a Telegram token'))
    if 'telegram' in modules and env.get('OWNER_ID') and not env['OWNER_ID'].lstrip('-').isdigit():
        results.append(('error', 'OWNER_ID must be a numeric Telegram user id'))
    ai = cfg.get('ai', {})
    if 'automation' in modules:
        providers = ai.get('providers', {})
        for name, spec in providers.items():
            if 'api_key' in spec:
                results.append(('error', f'ai.providers.{name}: do not store api_key in the file; use api_key_env'))
            key_env = spec.get('api_key_env')
            if key_env and not env.get(key_env):
                results.append(('warning', f'ai.providers.{name}: {key_env} is not set'))
            if spec.get('max_data_class', 'personal') not in ('public', 'personal', 'sensitive', 'secret'):
                results.append(('error', f'ai.providers.{name}: invalid max_data_class'))
        for route, refs in ai.get('routes', {}).items():
            for ref in refs:
                if ':' not in ref:
                    results.append(('error', f'ai.routes.{route}: {ref!r} must be provider:model'))
                elif providers and ref.split(':', 1)[0] not in providers:
                    results.append(('error', f'ai.routes.{route}: provider {ref.split(":", 1)[0]!r} is not defined'))
        if not providers and not any(env.get(k) for k in ('OPENAI_MODEL', 'GEMINI_MODEL', 'ANTHROPIC_MODEL', 'OLLAMA_MODEL',
                                                           'OPENROUTER_MODEL', 'GROQ_MODEL', 'MISTRAL_MODEL', 'DEEPSEEK_MODEL',
                                                           'LMSTUDIO_MODEL', 'LLAMACPP_MODEL', 'AZURE_OPENAI_DEPLOYMENT')):
            results.append(('warning', 'No AI model configured: the assistant will queue tasks until one is added'))
        for root in cfg.get('policy', {}).get('filesystem_roots', []):
            p = Path(root).expanduser()
            if not p.is_dir():
                results.append(('warning', f'policy.filesystem_roots: {p} does not exist'))
            elif p in (Path('/'), Path.home()):
                results.append(('warning', f'policy.filesystem_roots: {p} gives the assistant very broad access'))
        if cfg.get('policy', {}).get('shell_allowlist'):
            results.append(('warning', 'policy.shell_allowlist is set: allowlisted commands can run after approval'))
    if 'telegram' in modules and 'automation' in modules and env.get('AZELLA_AUTOMATION_URL', '').startswith('http://') \
            and not re.match(r'http://(127\.|localhost|\[::1\]|100\.|10\.|192\.168\.|automation)', env['AZELLA_AUTOMATION_URL']):
        results.append(('warning', 'AZELLA_AUTOMATION_URL uses plain http on a public address; use TLS or a private network'))
    return results
