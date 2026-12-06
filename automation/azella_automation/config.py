"""Settings: ``$AZELLA_HOME/config/azella.toml`` plus environment variables.

The TOML file holds structure (providers, routes, limits, policies, nodes);
secrets stay in the environment / ``.env`` and are referenced by name.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


def azella_home() -> Path:
    return Path(os.getenv('AZELLA_HOME', Path.home() / '.azella')).expanduser()


def load_dotenv(path: Path, override: bool = False) -> None:
    """Minimal .env reader (KEY=VALUE, optional quotes, # comments)."""
    if not path.exists():
        return
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip().removeprefix('export ').strip()
        value = value.strip()
        if ' #' in value and not value.startswith(('"', "'")):
            value = value.split(' #', 1)[0].rstrip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
            value = value[1:-1]
        if override or key not in os.environ:
            os.environ[key] = value


@dataclass
class Settings:
    home: Path
    data_dir: Path
    database_url: str
    raw: dict = field(default_factory=dict)

    @property
    def ai(self) -> dict:
        return self.raw.get('ai', {})

    @property
    def policy(self) -> dict:
        return self.raw.get('policy', {})

    @property
    def server(self) -> dict:
        return self.raw.get('server', {})

    @property
    def voice(self) -> dict:
        return self.raw.get('voice', {})

    @property
    def nodes(self) -> dict:
        return self.raw.get('nodes', {})

    @property
    def mcp(self) -> dict:
        return self.raw.get('mcp', {})

    @property
    def workflows(self) -> dict:
        return self.raw.get('workflows', {})

    @property
    def integrations(self) -> dict:
        return self.raw.get('integrations', {})

    @property
    def instance_id(self) -> str:
        return os.getenv('AZELLA_INSTANCE_ID') or self.raw.get('instance', {}).get('id', 'default')

    @property
    def timezone(self) -> str:
        return os.getenv('AZELLA_TIMEZONE') or self.raw.get('instance', {}).get('timezone', 'UTC')

    @property
    def max_parallel_tasks(self) -> int:
        return int(os.getenv('AZELLA_MAX_PARALLEL_TASKS') or self.raw.get('automation', {}).get('max_parallel_tasks', 2))

    @property
    def backup_dir(self) -> Path:
        return Path(os.getenv('AZELLA_BACKUP_DIR') or self.raw.get('backup', {}).get('dir') or self.home / 'backups').expanduser()

    def module_enabled(self, name: str) -> bool:
        enabled = self.raw.get('modules', {}).get('enabled')
        return True if enabled is None else name in enabled


def load_settings(home: Path | None = None, config_file: Path | None = None) -> Settings:
    home = (home or azella_home()).expanduser()
    load_dotenv(home / '.env')
    path = config_file or Path(os.getenv('AZELLA_CONFIG', home / 'config' / 'azella.toml'))
    raw: dict = {}
    if path.exists():
        with path.open('rb') as fh:
            raw = tomllib.load(fh)
    data_dir = Path(os.getenv('AZELLA_DATA_DIR') or raw.get('storage', {}).get('data_dir') or home / 'data').expanduser()
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(data_dir, 0o700)
    except OSError:
        pass
    os.environ.setdefault('AZELLA_DATA_DIR', str(data_dir))
    db_url = os.getenv('AZELLA_DATABASE_URL') or raw.get('storage', {}).get('database_url') or str(data_dir / 'automation.sqlite3')
    return Settings(home, data_dir, db_url, raw)
