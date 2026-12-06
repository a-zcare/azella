"""OAuth 2.0 (authorization code + PKCE) for Google and Microsoft, with encrypted token storage.

Scopes are the minimum each feature needs; sending mail and changing
calendars are separate, opt-in scope sets. Tokens are stored in the
encrypted ``TokenVault`` and refreshed automatically.
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import os
import secrets
import threading
import time
import urllib.parse
from dataclasses import dataclass, field

import httpx

from azella_modules.security.crypto import TokenVault


@dataclass(frozen=True)
class OAuthProvider:
    name: str
    auth_url: str
    token_url: str
    client_id_env: str
    client_secret_env: str
    extra_auth_params: dict = field(default_factory=dict)


GOOGLE = OAuthProvider('google', 'https://accounts.google.com/o/oauth2/v2/auth', 'https://oauth2.googleapis.com/token',
                       'GOOGLE_OAUTH_CLIENT_ID', 'GOOGLE_OAUTH_CLIENT_SECRET',
                       {'access_type': 'offline', 'prompt': 'consent', 'include_granted_scopes': 'true'})
MICROSOFT = OAuthProvider('microsoft', 'https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize',
                          'https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token',
                          'MS_GRAPH_CLIENT_ID', 'MS_GRAPH_CLIENT_SECRET')

SCOPES = {
    'gmail.read': (GOOGLE, ['https://www.googleapis.com/auth/gmail.readonly']),
    'gmail.drafts': (GOOGLE, ['https://www.googleapis.com/auth/gmail.compose']),
    'gmail.modify': (GOOGLE, ['https://www.googleapis.com/auth/gmail.modify']),
    'calendar.read': (GOOGLE, ['https://www.googleapis.com/auth/calendar.readonly']),
    'calendar.write': (GOOGLE, ['https://www.googleapis.com/auth/calendar.events']),
    'outlook.read': (MICROSOFT, ['offline_access', 'Mail.Read']),
    'outlook.drafts': (MICROSOFT, ['offline_access', 'Mail.ReadWrite']),
    'outlook.send': (MICROSOFT, ['offline_access', 'Mail.Send']),
    'outlook.calendar.read': (MICROSOFT, ['offline_access', 'Calendars.Read']),
    'outlook.calendar.write': (MICROSOFT, ['offline_access', 'Calendars.ReadWrite']),
}


def scopes_for(features: list[str]) -> tuple[OAuthProvider, list[str]]:
    providers = {SCOPES[f][0].name for f in features}
    if len(providers) != 1:
        raise ValueError('Request features of one provider at a time')
    out: list[str] = []
    for f in features:
        for s in SCOPES[f][1]:
            if s not in out:
                out.append(s)
    return SCOPES[features[0]][0], out


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    return verifier, challenge


class OAuthClient:
    def __init__(self, provider: OAuthProvider, vault: TokenVault, account: str = 'default',
                 client: httpx.AsyncClient | None = None, env: dict | None = None):
        env = dict(os.environ if env is None else env)
        self.provider = provider
        self.vault = vault
        self.account = account
        self.client_id = env.get(provider.client_id_env, '')
        self.client_secret = env.get(provider.client_secret_env, '')
        self.tenant = env.get('MS_GRAPH_TENANT', 'common')
        self._client = client

    @property
    def key(self) -> str:
        return f'oauth:{self.provider.name}:{self.account}'

    def _url(self, template: str) -> str:
        return template.format(tenant=self.tenant)

    def authorization_url(self, scopes: list[str], redirect_uri: str) -> tuple[str, str, str]:
        if not self.client_id:
            raise RuntimeError(f'Set {self.provider.client_id_env} (OAuth client from your own cloud console)')
        verifier, challenge = pkce()
        state = secrets.token_urlsafe(24)
        params = {'client_id': self.client_id, 'redirect_uri': redirect_uri, 'response_type': 'code',
                  'scope': ' '.join(scopes), 'state': state, 'code_challenge': challenge,
                  'code_challenge_method': 'S256', **self.provider.extra_auth_params}
        return self._url(self.provider.auth_url) + '?' + urllib.parse.urlencode(params), state, verifier

    async def exchange(self, code: str, verifier: str, redirect_uri: str, scopes: list[str]) -> dict:
        data = {'client_id': self.client_id, 'grant_type': 'authorization_code', 'code': code,
                'redirect_uri': redirect_uri, 'code_verifier': verifier}
        if self.client_secret:
            data['client_secret'] = self.client_secret
        token = await self._token_request(data)
        token['scopes'] = scopes
        self.vault.put(self.key, token)
        return {'connected': True, 'scopes': scopes}

    async def _token_request(self, data: dict) -> dict:
        client = self._client or httpx.AsyncClient(timeout=30)
        try:
            r = await client.post(self._url(self.provider.token_url), data=data)
        finally:
            if self._client is None:
                await client.aclose()
        if r.status_code >= 400:
            raise PermissionError(f'OAuth token request failed (HTTP {r.status_code})')
        body = r.json()
        body['expires_at'] = time.time() + int(body.get('expires_in', 3600)) - 60
        return body

    def connected(self) -> dict | None:
        token = self.vault.get(self.key)
        if not token:
            return None
        return {'scopes': token.get('scopes', []), 'expires_at': token.get('expires_at')}

    def granted(self, scope: str) -> bool:
        token = self.vault.get(self.key) or {}
        return scope in token.get('scopes', [])

    async def access_token(self) -> str:
        token = self.vault.get(self.key)
        if not token:
            raise PermissionError(f'{self.provider.name} account is not connected; run "azella integrations connect"')
        if token.get('expires_at', 0) > time.time():
            return token['access_token']
        if not token.get('refresh_token'):
            raise PermissionError(f'{self.provider.name} token expired; reconnect the account')
        data = {'client_id': self.client_id, 'grant_type': 'refresh_token', 'refresh_token': token['refresh_token']}
        if self.client_secret:
            data['client_secret'] = self.client_secret
        fresh = await self._token_request(data)
        fresh.setdefault('refresh_token', token['refresh_token'])
        fresh['scopes'] = token.get('scopes', [])
        self.vault.put(self.key, fresh)
        return fresh['access_token']

    def disconnect(self) -> bool:
        """Forget local tokens. Revoke access in the provider account page as well."""
        return self.vault.delete(self.key)


def loopback_flow(oauth: OAuthClient, scopes: list[str], open_browser=None, timeout: float = 300) -> tuple[str, str, str]:
    """Run a one-shot 127.0.0.1 redirect listener; returns (code, verifier, redirect_uri)."""
    result: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            result.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.end_headers()
            self.wfile.write(b'Azella: authorization received. You can close this tab.')

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
    redirect = f'http://127.0.0.1:{server.server_port}/callback'
    url, state, verifier = oauth.authorization_url(scopes, redirect)
    (open_browser or print)(url)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    server.timeout = timeout
    thread.start()
    thread.join(timeout)
    server.server_close()
    if result.get('state') != state or 'code' not in result:
        raise PermissionError('Authorization was cancelled or the state did not match')
    return result['code'], verifier, redirect
