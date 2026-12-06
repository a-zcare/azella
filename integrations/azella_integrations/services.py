"""GitHub, filesystem, web monitoring and n8n connectors."""
from __future__ import annotations

import asyncio
import difflib
import hashlib
import ipaddress
import os
import shutil
import socket
import time
import urllib.robotparser
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from defusedxml.ElementTree import fromstring as safe_fromstring  # no entity expansion / external entities

import httpx

from azella_modules.common.db import Database, now
from azella_modules.documents.extract import html_to_text
from azella_modules.security.sandbox import PathPolicy

USER_AGENT = 'Azella/2.0 (+https://github.com/a-zcare/azella; self-hosted personal assistant)'


class GitHubConnector:
    API = 'https://api.github.com'
    kind = 'github'

    def __init__(self, token: str = '', client: httpx.AsyncClient | None = None):
        self.token = token or os.getenv('GITHUB_TOKEN', '')
        self.client = client or httpx.AsyncClient(timeout=30)

    async def _req(self, method: str, path: str, **kw):
        headers = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': USER_AGENT}
        if self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        r = await self.client.request(method, self.API + path, headers=headers, **kw)
        if r.status_code == 403 and r.headers.get('x-ratelimit-remaining') == '0':
            raise RuntimeError('GitHub rate limit reached; try again later')
        if r.status_code >= 400:
            raise RuntimeError(f'GitHub API error HTTP {r.status_code}')
        return r.json() if r.content else {}

    async def notifications(self, limit: int = 20) -> list[dict]:
        data = await self._req('GET', '/notifications', params={'per_page': min(limit, 50)})
        return [{'repo': n['repository']['full_name'], 'title': n['subject']['title'], 'type': n['subject']['type'],
                 'reason': n['reason'], 'updated_at': n['updated_at']} for n in data]

    async def issues(self, repo: str, state: str = 'open', limit: int = 20) -> list[dict]:
        data = await self._req('GET', f'/repos/{repo}/issues', params={'state': state, 'per_page': min(limit, 100)})
        return [{'number': i['number'], 'title': i['title'], 'state': i['state'], 'url': i['html_url'],
                 'is_pr': 'pull_request' in i, 'user': i['user']['login'], 'updated_at': i['updated_at']} for i in data]

    async def pulls(self, repo: str, state: str = 'open', limit: int = 20) -> list[dict]:
        data = await self._req('GET', f'/repos/{repo}/pulls', params={'state': state, 'per_page': min(limit, 100)})
        return [{'number': p['number'], 'title': p['title'], 'state': p['state'], 'url': p['html_url'],
                 'draft': p.get('draft', False), 'user': p['user']['login']} for p in data]

    async def create_issue(self, repo: str, title: str, body: str = '', labels: list[str] | None = None) -> dict:
        data = await self._req('POST', f'/repos/{repo}/issues', json={'title': title, 'body': body, 'labels': labels or []})
        return {'number': data['number'], 'url': data['html_url']}

    async def comment(self, repo: str, number: int, body: str) -> dict:
        data = await self._req('POST', f'/repos/{repo}/issues/{number}/comments', json={'body': body})
        return {'url': data['html_url']}

    async def workflow_runs(self, repo: str, limit: int = 10) -> list[dict]:
        data = await self._req('GET', f'/repos/{repo}/actions/runs', params={'per_page': min(limit, 50)})
        return [{'name': r['name'], 'branch': r['head_branch'], 'status': r['status'], 'conclusion': r['conclusion'],
                 'url': r['html_url']} for r in data.get('workflow_runs', [])]


class FilesystemConnector:
    """Allowlisted file access. Deletion moves files to a local trash folder."""
    kind = 'filesystem'
    MAX_READ = 2 * 1024 * 1024

    def __init__(self, policy: PathPolicy, trash_dir: Path | None = None):
        self.policy = policy
        self.trash_dir = trash_dir

    def list(self, path: str = '.', pattern: str = '*', limit: int = 200) -> list[dict]:
        root = self.policy.resolve(path)
        out = []
        for p in sorted(root.glob(pattern))[:limit]:
            try:
                self.policy.resolve(p)
            except PermissionError:
                continue
            st = p.stat()
            out.append({'path': str(p), 'name': p.name, 'dir': p.is_dir(), 'size': st.st_size, 'modified': st.st_mtime})
        return out

    def read_text(self, path: str, max_bytes: int | None = None) -> str:
        p = self.policy.resolve(path)
        limit = min(max_bytes or self.MAX_READ, self.MAX_READ)
        with p.open('rb') as fh:
            return fh.read(limit).decode('utf-8', errors='replace')

    def write_text(self, path: str, content: str, overwrite: bool = False) -> dict:
        p = self.policy.resolve(path, write=True)
        if p.exists() and not overwrite:
            raise FileExistsError(f'{p.name} exists; set overwrite=true')
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + '.azella-tmp')
        tmp.write_text(content, encoding='utf-8')
        os.replace(tmp, p)
        return {'path': str(p), 'bytes': len(content.encode())}

    def move(self, source: str, destination: str) -> dict:
        src = self.policy.resolve(source, write=True)
        dst = self.policy.resolve(destination, write=True)
        if dst.exists():
            raise FileExistsError(str(dst))
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(src, dst)
        return {'from': str(src), 'to': str(dst)}

    def trash(self, path: str) -> dict:
        if self.trash_dir is None:
            raise PermissionError('Deleting files is disabled')
        src = self.policy.resolve(path, write=True)
        self.trash_dir.mkdir(parents=True, exist_ok=True)
        dst = self.trash_dir / f'{int(time.time())}-{src.name}'
        shutil.move(src, dst)
        return {'trashed': str(src), 'recoverable_at': str(dst)}


class WebDenied(PermissionError):
    pass


def _check_public_url(url: str, allow_private: bool = False) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
        raise WebDenied('Only plain http(s) URLs without credentials can be monitored')
    if allow_private:
        return
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80))
    except socket.gaierror as exc:
        raise WebDenied(f'Cannot resolve {parts.hostname}') from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise WebDenied('Private network addresses are not monitored (set allow_private for your own services)')


class WebMonitor:
    """Watch public pages and feeds for changes. Respects robots.txt and never
    bypasses logins, paywalls or CAPTCHAs: a page that needs them is reported
    as inaccessible."""
    kind = 'web'
    MAX_BYTES = 2 * 1024 * 1024

    def __init__(self, db: Database, client: httpx.AsyncClient | None = None, allow_private: bool = False,
                 resolve_check: bool = True):
        self.db = db
        self.client = client or httpx.AsyncClient(timeout=30, follow_redirects=True, headers={'User-Agent': USER_AGENT})
        self.allow_private = allow_private
        self.resolve_check = resolve_check
        self._robots: dict[str, tuple[float, urllib.robotparser.RobotFileParser | None]] = {}
        db.executescript('''CREATE TABLE IF NOT EXISTS web_snapshots (url TEXT PRIMARY KEY, sha256 TEXT NOT NULL,
            text TEXT NOT NULL, checked_at REAL NOT NULL, changed_at REAL NOT NULL, status INTEGER NOT NULL)''')

    async def _allowed_by_robots(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f'{parts.scheme}://{parts.netloc}'
        cached = self._robots.get(origin)
        if not cached or cached[0] < time.time() - 3600:
            parser = urllib.robotparser.RobotFileParser()
            try:
                r = await self.client.get(origin + '/robots.txt', timeout=10)
                if r.status_code == 200:
                    parser.parse(r.text.splitlines())
                else:
                    parser = None
            except httpx.HTTPError:
                parser = None
            cached = (time.time(), parser)
            self._robots[origin] = cached
        return cached[1] is None or cached[1].can_fetch(USER_AGENT, url)

    async def fetch_text(self, url: str, selector_text: str | None = None) -> tuple[int, str]:
        if self.resolve_check:
            await asyncio.to_thread(_check_public_url, url, self.allow_private)
        if not await self._allowed_by_robots(url):
            raise WebDenied('robots.txt disallows automated access to this page')
        r = await self.client.get(url)
        if r.status_code in (401, 403):
            raise WebDenied(f'Page requires authorization (HTTP {r.status_code}); Azella does not bypass it')
        if r.status_code == 429:
            raise WebDenied('Site rate-limited the request; the check will retry later')
        if len(r.content) > self.MAX_BYTES:
            raise WebDenied('Page is too large to monitor')
        content_type = r.headers.get('content-type', '')
        text = r.text
        if 'xml' in content_type or text.lstrip().startswith('<?xml'):
            text = feed_text(text) or text
        elif 'html' in content_type or '<html' in text[:500].lower():
            text = html_to_text(text)[1]
        if selector_text:
            idx = text.find(selector_text)
            text = text[idx: idx + 4000] if idx >= 0 else ''
        return r.status_code, text.strip()

    async def check(self, url: str, contains: str | None = None, selector_text: str | None = None) -> dict:
        status, text = await self.fetch_text(url, selector_text)
        digest = hashlib.sha256(text.encode()).hexdigest()
        prev = self.db.one('SELECT * FROM web_snapshots WHERE url=?', (url,))
        changed = prev is not None and prev['sha256'] != digest
        diff = ''
        if changed:
            diff = '\n'.join(list(difflib.unified_diff(prev['text'].splitlines(), text.splitlines(), lineterm='', n=0))[2:40])
        self.db.execute('DELETE FROM web_snapshots WHERE url=?', (url,))
        self.db.execute('INSERT INTO web_snapshots VALUES(?,?,?,?,?,?)',
                        (url, digest, text[:200000], now(), now() if changed or prev is None else prev['changed_at'], status))
        return {'url': url, 'first_check': prev is None, 'changed': changed, 'diff': diff,
                'condition_met': (contains.lower() in text.lower()) if contains else None, 'length': len(text)}


def feed_text(xml: str) -> str:
    try:
        root = safe_fromstring(xml.encode())
    except (ET.ParseError, ValueError):
        return ''
    items = []
    for item in list(root.iter('item'))[:30] + list(root.iter('{http://www.w3.org/2005/Atom}entry'))[:30]:
        title = item.findtext('title') or item.findtext('{http://www.w3.org/2005/Atom}title') or ''
        link = item.findtext('link') or ''
        atom_link = item.find('{http://www.w3.org/2005/Atom}link')
        if atom_link is not None:
            link = atom_link.get('href', '')
        items.append(f'{title.strip()} {link.strip()}'.strip())
    return '\n'.join(items)


class N8nConnector:
    """Trigger owner-defined n8n workflows through their webhook URLs."""
    kind = 'n8n'

    def __init__(self, webhooks: dict[str, str] | None = None, token: str = '', client: httpx.AsyncClient | None = None):
        if webhooks is None:
            webhooks = {}
            for key, value in os.environ.items():
                if key.startswith('AZELLA_N8N_WEBHOOK_') and value:
                    webhooks[key[len('AZELLA_N8N_WEBHOOK_'):].lower()] = value
        self.webhooks = webhooks
        self.token = token or os.getenv('AZELLA_N8N_TOKEN', '')
        self.client = client or httpx.AsyncClient(timeout=60)

    async def trigger(self, workflow: str, payload: dict) -> dict:
        url = self.webhooks.get(workflow)
        if not url:
            raise KeyError(f'Unknown n8n workflow {workflow!r}; configured: {", ".join(sorted(self.webhooks)) or "none"}')
        headers = {'Authorization': f'Bearer {self.token}'} if self.token else {}
        r = await self.client.post(url, json=payload, headers=headers)
        if r.status_code >= 400:
            raise RuntimeError(f'n8n webhook failed with HTTP {r.status_code}')
        try:
            return {'status': r.status_code, 'response': r.json()}
        except ValueError:
            return {'status': r.status_code, 'response': r.text[:2000]}
