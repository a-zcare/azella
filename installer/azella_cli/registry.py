"""Module registry and installation profiles.

A *module* is something a user can enable. Library modules (memory, knowledge,
ai_gateway...) live inside the Automation service; service modules run as
their own process or container with an independent lifecycle.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Module:
    name: str
    title: str
    description: str
    packages: tuple[str, ...] = ()          # pip targets relative to the source checkout
    depends: tuple[str, ...] = ()
    service: str | None = None              # process/container name when it runs on its own
    command: tuple[str, ...] = ()           # native command (relative to the venv bin directory)
    port: int | None = None
    env_required: tuple[str, ...] = ()
    env_any: tuple[tuple[str, ...], ...] = ()  # at least one variable of each group
    system_packages: tuple[str, ...] = ()   # optional OS packages (apt names)
    ram_mb: int = 50
    heavy: bool = False                     # never installed implicitly
    docker_only: bool = False
    status: str = 'stable'                  # stable | experimental


MODULES: dict[str, Module] = {m.name: m for m in [
    Module('core', 'Azella Core', 'Shared catalog storage, providers, command metadata and the optional Core API.',
           packages=('core',), ram_mb=30),
    Module('cli', 'Azella CLI', 'This management command.', packages=('installer',), ram_mb=0),
    Module('telegram', 'Azella Telegram', 'Telegram catalog bot with optional AI and the Automation bridge.',
           packages=('core', 'telegram[documents,gemini]'), depends=('core',), service='telegram',
           command=('python', '-m', 'azella.main'), env_required=('BOT_TOKEN', 'OWNER_ID'), ram_mb=180),
    Module('discord', 'Azella Discord', 'Discord bot: standalone AI, Core mode and the Automation bridge.',
           packages=('core', 'discord'), depends=('core',), service='discord', command=('azella-discord',),
           env_required=('DISCORD_BOT_TOKEN',), ram_mb=150),
    Module('studio', 'Azella Studio (catalog)', 'Catalog Studio web interface on PostgreSQL.',
           packages=('telegram[studio,documents]',), depends=('telegram', 'postgres'), service='studio',
           command=('python', '-m', 'azella.studio', 'serve'), port=8080, env_required=('STUDIO_DATABASE_URL',), ram_mb=200),
    Module('automation', 'Azella Automation', 'Personal assistant service: API, console, task worker and scheduler.',
           packages=('installer', 'modules[security]', 'automation'), depends=('ai_gateway', 'memory', 'scheduler', 'security', 'notifications'),
           service='automation', command=('azella-automation', 'serve'), port=8765, ram_mb=220),
    Module('ai_gateway', 'AI Gateway', 'Cloud and local model routing with fallback, limits and cost tracking.', packages=('modules',)),
    Module('memory', 'Memory', 'Long-term personal memory with search, export and opt-out.', packages=('modules',)),
    Module('scheduler', 'Scheduler', 'Persistent cron, interval and one-time jobs.', packages=('automation',)),
    Module('security', 'Security', 'Tokens, approvals, audit log and encryption.', packages=('modules[security]',)),
    Module('notifications', 'Notifications', 'Telegram, Discord webhook, ntfy and e-mail notifications.', packages=('modules',)),
    Module('knowledge', 'Knowledge', 'Local document index with workspaces, hybrid search and cited answers.',
           packages=('modules[documents]',), depends=('automation',), ram_mb=80),
    Module('integrations', 'Connectors', 'Gmail, Google Calendar, Microsoft 365, IMAP/SMTP, CalDAV, GitHub, web monitoring, n8n.',
           packages=('integrations',), depends=('automation',), ram_mb=20),
    Module('voice', 'Voice', 'Speech-to-text and text-to-speech (whisper.cpp, Piper, espeak-ng or cloud).',
           packages=('modules',), depends=('automation',), system_packages=('ffmpeg',), ram_mb=30, status='experimental'),
    Module('ocr', 'OCR', 'Tesseract OCR for images and scans.', depends=('knowledge',),
           system_packages=('tesseract-ocr', 'tesseract-ocr-eng', 'tesseract-ocr-rus', 'tesseract-ocr-lav'), ram_mb=150, heavy=True),
    Module('postgres', 'PostgreSQL', 'Database for Studio and the extended Memory mode.', service='postgres', docker_only=True,
           ram_mb=150, heavy=True),
    Module('ollama', 'Ollama', 'Local LLM server (large downloads, needs RAM/GPU).', service='ollama', docker_only=True,
           port=11434, ram_mb=4000, heavy=True),
    Module('n8n', 'n8n', 'Workflow automation server (optional, third-party license).', service='n8n', docker_only=True,
           port=5678, ram_mb=400, heavy=True, status='experimental'),
    Module('mute_sync', 'Mute Sync', 'Optional Discord mute synchronisation service (Go).', service='mute-sync', docker_only=True,
           ram_mb=60, status='experimental'),
]}

AUTOMATION_SET = ('core', 'cli', 'automation', 'ai_gateway', 'memory', 'scheduler', 'security', 'notifications', 'knowledge', 'integrations')


@dataclass(frozen=True)
class Profile:
    name: str
    description: str
    modules: tuple[str, ...]
    min_ram_mb: int
    min_disk_mb: int = 2048
    settings: dict = field(default_factory=dict)


PROFILES: dict[str, Profile] = {p.name: p for p in [
    Profile('minimal', 'Only the shared infrastructure and the management command.', ('core', 'cli'), 512, 512),
    Profile('telegram', 'Telegram bot.', ('core', 'cli', 'telegram'), 1024),
    Profile('discord', 'Discord bot.', ('core', 'cli', 'discord'), 1024),
    Profile('bots', 'Telegram and Discord bots.', ('core', 'cli', 'telegram', 'discord'), 1536),
    Profile('automation', 'Personal AI assistant with memory, knowledge, scheduler and connectors.', AUTOMATION_SET, 1536),
    Profile('studio', 'Automation console plus the catalog Studio (needs PostgreSQL).', AUTOMATION_SET + ('telegram', 'studio', 'postgres'), 3072),
    Profile('home-server', 'Low-resource home server: Telegram + Automation on SQLite with cloud models.',
            AUTOMATION_SET + ('telegram', 'voice'), 2048, 4096,
            {'automation': {'max_parallel_tasks': 1}, 'knowledge': {'ocr': False}}),
    Profile('distributed', 'One node of a multi-device installation; pick --role public, private or worker.', AUTOMATION_SET + ('telegram', 'discord'), 1536),
    Profile('full', 'All main components (heavy optional ones such as Ollama, OCR and n8n stay opt-in).',
            AUTOMATION_SET + ('telegram', 'discord', 'voice', 'studio', 'postgres'), 4096, 8192),
    Profile('custom', 'Choose modules yourself.', ('core', 'cli'), 512, 512),
]}

ROLES = {
    'public': ('core', 'cli', 'telegram', 'discord'),
    'private': AUTOMATION_SET,
    'worker': ('core', 'cli', 'ollama'),
}


class ResolveError(ValueError):
    pass


def resolve(names: list[str] | tuple[str, ...]) -> list[str]:
    """Add dependencies, keep a stable order, reject unknown names."""
    out: list[str] = []

    def add(name: str, chain: tuple[str, ...] = ()):
        if name not in MODULES:
            raise ResolveError(f'Unknown module {name!r}. Known: {", ".join(sorted(MODULES))}')
        if name in chain:
            raise ResolveError('Dependency cycle: ' + ' → '.join(chain + (name,)))
        for dep in MODULES[name].depends:
            add(dep, chain + (name,))
        if name not in out:
            out.append(name)

    add('cli')
    for n in names:
        add(n)
    return out


def packages_for(modules: list[str]) -> list[str]:
    """pip targets with merged extras, e.g. ['core', 'telegram[documents,gemini,studio]']."""
    merged: dict[str, set[str]] = {}
    order: list[str] = []
    for name in modules:
        for target in MODULES[name].packages:
            base, _, extras = target.partition('[')
            if base not in merged:
                merged[base] = set()
                order.append(base)
            merged[base].update(e for e in extras.rstrip(']').split(',') if e)
    # automation pulls modules; integrations extra makes the automation import connectors
    return [b + (f'[{",".join(sorted(merged[b]))}]' if merged[b] else '') for b in order]


def services_for(modules: list[str], docker: bool) -> list[str]:
    out = []
    for name in modules:
        m = MODULES[name]
        if m.service and (docker or not m.docker_only):
            out.append(m.service)
    return out


def min_requirements(modules: list[str]) -> tuple[int, int]:
    ram = 256 + sum(MODULES[m].ram_mb for m in modules)
    return ram, 1024 + 200 * len(modules)
