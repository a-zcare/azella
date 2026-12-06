"""Environment checks: OS, CPU architecture, RAM, disk, Python, Docker, network and ports."""
from __future__ import annotations

import ctypes
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    level: str = 'error'   # error | warning | info

    @property
    def symbol(self) -> str:
        return '✔' if self.ok else ('!' if self.level == 'warning' else '✘')


def os_info() -> dict:
    info: dict[str, Any] = {'system': platform.system(), 'release': platform.release(), 'machine': platform.machine().lower(),
            'distro': '', 'wsl': False}
    if info['system'] == 'Linux':
        try:
            data = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines() if '=' in line)
            info['distro'] = data.get('PRETTY_NAME', '').strip('"')
            info['distro_id'] = data.get('ID', '').strip('"')
            info['distro_like'] = data.get('ID_LIKE', '').strip('"')
        except OSError:
            pass
        try:
            info['wsl'] = 'microsoft' in Path('/proc/version').read_text().lower()
        except OSError:
            pass
    elif info['system'] == 'Darwin':
        info['distro'] = 'macOS ' + platform.mac_ver()[0]
    elif info['system'] == 'Windows':
        info['distro'] = 'Windows ' + platform.version()
    arch = info['machine']
    info['arch'] = {'x86_64': 'x86-64', 'amd64': 'x86-64', 'aarch64': 'arm64', 'arm64': 'arm64'}.get(arch, arch)
    return info


def memory_mb() -> tuple[int | None, int | None]:
    """(total, available) in MiB."""
    system = platform.system()
    try:
        if system == 'Linux':
            mem: dict[str, int] = {}
            for line in Path('/proc/meminfo').read_text().splitlines():
                key, value = line.split(':', 1)
                mem[key] = int(value.split()[0]) // 1024
            return mem.get('MemTotal'), mem.get('MemAvailable')
        if system == 'Darwin':
            total = int(subprocess.run(['sysctl', '-n', 'hw.memsize'], capture_output=True, text=True, timeout=5).stdout) // 2 ** 20
            vm = subprocess.run(['vm_stat'], capture_output=True, text=True, timeout=5).stdout
            page = int(re.search(r'page size of (\d+)', vm).group(1))
            free = 0
            for k in ('Pages free', 'Pages inactive'):
                found = re.search(rf'{k}:\s+(\d+)', vm)
                free += int(found.group(1)) if found else 0
            return total, free * page // 2 ** 20
        if system == 'Windows':
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong), ('ullTotalPhys', ctypes.c_ulonglong),
                            ('ullAvailPhys', ctypes.c_ulonglong), ('ullTotalPageFile', ctypes.c_ulonglong),
                            ('ullAvailPageFile', ctypes.c_ulonglong), ('ullTotalVirtual', ctypes.c_ulonglong),
                            ('ullAvailVirtual', ctypes.c_ulonglong), ('sullAvailExtendedVirtual', ctypes.c_ulonglong)]
            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
            return stat.ullTotalPhys // 2 ** 20, stat.ullAvailPhys // 2 ** 20
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        pass
    return None, None


def docker_status() -> dict:
    out = {'docker': None, 'compose': None, 'daemon': False}
    if not shutil.which('docker'):
        return out
    try:
        out['docker'] = subprocess.run(['docker', 'version', '--format', '{{.Client.Version}}'], capture_output=True, text=True,
                                       timeout=10).stdout.strip() or 'unknown'
        r = subprocess.run(['docker', 'compose', 'version', '--short'], capture_output=True, text=True, timeout=10)
        out['compose'] = r.stdout.strip() if r.returncode == 0 else None
        out['daemon'] = subprocess.run(['docker', 'info'], capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        pass
    return out


def port_free(port: int, host: str = '127.0.0.1') -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def reachable(host: str, port: int = 443, timeout: float = 4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def preflight(home: Path, modules: list[str], docker: bool, offline: bool = False, ports: dict[str, int] | None = None) -> list[Check]:
    from azella_cli.registry import MODULES, min_requirements
    checks: list[Check] = []
    info = os_info()
    supported = info['system'] in ('Linux', 'Darwin') or (info['system'] == 'Windows')
    checks.append(Check('Operating system', supported, f'{info["distro"] or info["system"]}' + (' (WSL2)' if info['wsl'] else ''),
                        'error' if not supported else 'info'))
    checks.append(Check('CPU architecture', info['arch'] in ('x86-64', 'arm64'), info['arch'],
                        'warning'))
    checks.append(Check('Python', sys.version_info >= (3, 12), platform.python_version() + ' (3.12+ required)'))
    need_ram, need_disk = min_requirements(modules)
    total, available = memory_mb()
    if total is not None:
        checks.append(Check('Memory', total >= need_ram, f'{total} MiB total, {available} MiB available; ~{need_ram} MiB needed',
                            'warning'))
    existing = home
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    free = shutil.disk_usage(existing).free // 2 ** 20
    checks.append(Check('Disk space', free >= need_disk, f'{free} MiB free at {home}; ~{need_disk} MiB needed'))
    if docker:
        d = docker_status()
        checks.append(Check('Docker', bool(d['docker']), d['docker'] or 'not installed'))
        checks.append(Check('Docker Compose v2', bool(d['compose']), d['compose'] or 'missing "docker compose" plugin'))
        checks.append(Check('Docker daemon', d['daemon'], 'running' if d['daemon'] else 'not reachable (start Docker / add user to docker group)'))
    else:
        docker_only = [m for m in modules if MODULES[m].docker_only]
        if docker_only:
            checks.append(Check('Docker-only modules', False, f'{", ".join(docker_only)} need --mode docker or an existing server', 'warning'))
    if not offline:
        checks.append(Check('Network: PyPI', reachable('pypi.org'), 'pypi.org:443', 'warning'))
        if 'telegram' in modules:
            checks.append(Check('Network: Telegram API', reachable('api.telegram.org'), 'api.telegram.org:443', 'warning'))
        if 'discord' in modules:
            checks.append(Check('Network: Discord API', reachable('discord.com'), 'discord.com:443', 'warning'))
    for name, port in (ports or {}).items():
        checks.append(Check(f'Port {port} ({name})', port_free(port), 'free' if port_free(port) else 'in use by another program', 'warning'))
    for m in modules:
        for pkg in MODULES[m].system_packages:
            binary = {'tesseract-ocr': 'tesseract', 'ffmpeg': 'ffmpeg'}.get(pkg)
            if binary:
                checks.append(Check(f'{pkg} ({m})', bool(shutil.which(binary)), 'installed' if shutil.which(binary) else
                                    f'optional; install with your package manager (apt install {pkg})', 'warning'))
    return checks


def has_systemd_user() -> bool:
    if platform.system() != 'Linux' or not shutil.which('systemctl'):
        return False
    try:
        r = subprocess.run(['systemctl', '--user', 'show-environment'], capture_output=True, timeout=5)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def in_container() -> bool:
    return Path('/.dockerenv').exists() or os.getenv('container') is not None
