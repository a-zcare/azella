"""Start, stop and inspect Azella services.

Managers:
* ``systemd`` — user units (``systemctl --user``); start on boot needs
  ``loginctl enable-linger $USER`` (the installer prints the command).
* ``process`` — detached processes with PID files and size-rotated logs
  (macOS, WSL without systemd, containers).
* ``docker`` — ``docker compose`` services and profiles in the source checkout.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from azella_cli.registry import MODULES, services_for
from azella_cli.state import State

UNIT_PREFIX = 'azella-'
LOG_MAX = 10 * 1024 * 1024


def venv_bin(home: Path) -> Path:
    return home / 'venv' / ('Scripts' if os.name == 'nt' else 'bin')


def native_command(home: Path, service: str) -> list[str]:
    module = next(m for m in MODULES.values() if m.service == service)
    bin_dir = venv_bin(home)
    cmd = list(module.command)
    exe = bin_dir / (cmd[0] + ('.exe' if os.name == 'nt' else ''))
    return [str(exe)] + cmd[1:]


def unit_text(home: Path, service: str) -> str:
    cmd = ' '.join(native_command(home, service))
    return f'''[Unit]
Description=Azella {service}
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=600
StartLimitBurst=10

[Service]
Type=simple
WorkingDirectory={home}
EnvironmentFile=-{home}/.env
Environment=AZELLA_HOME={home}
Environment=PYTHONUNBUFFERED=1
ExecStart={cmd}
Restart=on-failure
RestartSec=10
TimeoutStopSec=30
KillSignal=SIGTERM
NoNewPrivileges=yes
PrivateTmp=yes
UMask=0077
MemoryHigh={_memory_high(service)}
Nice=5

[Install]
WantedBy=default.target
'''


def _memory_high(service: str) -> str:
    module = next(m for m in MODULES.values() if m.service == service)
    return f'{max(256, module.ram_mb * 3)}M'


class Manager:
    def __init__(self, home: Path, state: State):
        self.home = home
        self.state = state

    @property
    def services(self) -> list[str]:
        return services_for(self.state.modules, self.state.mode == 'docker')

    def _targets(self, names: list[str] | None) -> list[str]:
        targets = names or self.services
        unknown = set(targets) - set(self.services)
        if unknown:
            raise ValueError(f'Not installed: {", ".join(sorted(unknown))}. Installed services: {", ".join(self.services) or "none"}')
        return targets

    # -- docker -----------------------------------------------------------------
    def compose(self, *args: str, capture: bool = False) -> subprocess.CompletedProcess:
        env = {**os.environ, 'AZELLA_ENV_FILE': str(self.home / '.env'), 'AZELLA_HOME': str(self.home)}
        cmd = ['docker', 'compose', '--project-directory', self.state.source, '-f', str(Path(self.state.source) / 'docker-compose.yml')]
        return subprocess.run(cmd + list(args), env=env, text=True, capture_output=capture, check=False)

    # -- systemd ------------------------------------------------------------------
    def install_units(self) -> list[Path]:
        unit_dir = Path(os.getenv('XDG_CONFIG_HOME', Path.home() / '.config')) / 'systemd' / 'user'
        unit_dir.mkdir(parents=True, exist_ok=True)
        written = []
        for svc in self.services:
            path = unit_dir / f'{UNIT_PREFIX}{svc}.service'
            path.write_text(unit_text(self.home, svc))
            written.append(path)
        subprocess.run(['systemctl', '--user', 'daemon-reload'], check=False)
        return written

    def _systemctl(self, action: str, svc: str) -> int:
        return subprocess.run(['systemctl', '--user', action, f'{UNIT_PREFIX}{svc}.service'], check=False).returncode

    # -- process mode ---------------------------------------------------------------
    def _pidfile(self, svc: str) -> Path:
        return self.home / 'run' / f'{svc}.pid'

    def _logfile(self, svc: str) -> Path:
        return self.home / 'logs' / f'{svc}.log'

    def _pid(self, svc: str) -> int | None:
        try:
            pid = int(self._pidfile(svc).read_text())
        except (OSError, ValueError):
            return None
        if os.name != 'nt':
            try:  # reap the process if this CLI started it, so it does not linger as a zombie
                if os.waitpid(pid, os.WNOHANG)[0] == pid:
                    return None
            except ChildProcessError:
                pass
            try:
                if Path(f'/proc/{pid}/stat').read_text().split(') ', 1)[1].startswith('Z'):
                    return None
            except (OSError, IndexError):
                pass
        try:
            os.kill(pid, 0)
            return pid
        except OSError:
            return None

    def _rotate(self, log: Path) -> None:
        if log.exists() and log.stat().st_size > LOG_MAX:
            for i in (3, 2, 1):
                older = log.with_name(f'{log.name}.{i}')
                if older.exists():
                    older.replace(log.with_name(f'{log.name}.{i + 1}'))
            log.replace(log.with_name(log.name + '.1'))
            old4 = log.with_name(log.name + '.4')
            if old4.exists():
                old4.unlink()

    def _spawn(self, svc: str) -> int:
        if self._pid(svc):
            return 0
        (self.home / 'run').mkdir(exist_ok=True)
        (self.home / 'logs').mkdir(exist_ok=True)
        log = self._logfile(svc)
        self._rotate(log)
        env = {**os.environ, 'AZELLA_HOME': str(self.home), 'PYTHONUNBUFFERED': '1'}
        kwargs = {'start_new_session': True} if os.name != 'nt' else {'creationflags': 0x00000008 | 0x00000200}
        with log.open('ab') as fh:
            proc = subprocess.Popen(native_command(self.home, svc), cwd=self.home, env=env, stdout=fh, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, **kwargs)
        self._pidfile(svc).write_text(str(proc.pid))
        time.sleep(1.5)
        if proc.poll() is not None:
            return proc.returncode or 1
        return 0

    def _kill(self, svc: str, timeout: float = 30) -> None:
        pid = self._pid(svc)
        if not pid:
            return
        os.kill(pid, signal.SIGTERM)
        deadline = time.time() + timeout
        while time.time() < deadline and self._pid(svc):
            time.sleep(0.3)
        if self._pid(svc):
            os.kill(pid, signal.SIGKILL)
        self._pidfile(svc).unlink(missing_ok=True)

    # -- public API -----------------------------------------------------------------------
    def start(self, names: list[str] | None = None) -> int:
        targets = self._targets(names)
        if not targets:
            print('No services to start for this profile.')
            return 0
        if self.state.mode == 'docker':
            profiles = [a for s in targets for a in ('--profile', s)]
            return self.compose(*profiles, 'up', '-d', '--build', *targets).returncode
        rc = 0
        for svc in targets:
            if self.state.service_manager == 'systemd':
                rc |= self._systemctl('enable', svc) or self._systemctl('restart' if names else 'start', svc)
            else:
                code = self._spawn(svc)
                if code:
                    print(f'{svc} exited during start; see {self._logfile(svc)}', file=sys.stderr)
                rc |= code
        return rc

    def stop(self, names: list[str] | None = None) -> int:
        targets = self._targets(names)
        if self.state.mode == 'docker':
            profiles = [a for s in targets for a in ('--profile', s)]
            return self.compose(*profiles, 'stop', *targets).returncode
        for svc in targets:
            if self.state.service_manager == 'systemd':
                self._systemctl('stop', svc)
            else:
                self._kill(svc)
        return 0

    def restart(self, names: list[str] | None = None) -> int:
        self.stop(names)
        return self.start(names)

    def status(self) -> list[dict]:
        out = []
        for svc in self.services:
            item = {'service': svc, 'state': 'unknown'}
            if self.state.mode == 'docker':
                r = self.compose('ps', '--all', '--format', '{{.Service}} {{.State}} {{.Health}}', svc, capture=True)
                line = next((ln for ln in r.stdout.splitlines() if ln.startswith(svc + ' ')), '')
                item['state'] = ' '.join(line.split()[1:]) or 'not created'
            elif self.state.service_manager == 'systemd':
                r = subprocess.run(['systemctl', '--user', 'is-active', f'{UNIT_PREFIX}{svc}.service'], capture_output=True, text=True)
                item['state'] = r.stdout.strip() or 'unknown'
            else:
                pid = self._pid(svc)
                item['state'] = f'running (pid {pid})' if pid else 'stopped'
            out.append(item)
        return out

    def logs(self, svc: str | None, follow: bool = False, lines: int = 100) -> int:
        targets = self._targets([svc] if svc else None)
        if self.state.mode == 'docker':
            return self.compose('logs', '--tail', str(lines), *(['-f'] if follow else []), *targets).returncode
        if self.state.service_manager == 'systemd':
            args = ['journalctl', '--user', '-n', str(lines), '--no-pager'] + [a for s in targets for a in ('-u', f'{UNIT_PREFIX}{s}.service')]
            return subprocess.run(args + (['-f'] if follow else []), check=False).returncode
        for s in targets:
            log = self._logfile(s)
            print(f'== {s} ({log})')
            if log.exists():
                print(''.join(log.read_text(errors='replace').splitlines(True)[-lines:]), end='')
        return 0
