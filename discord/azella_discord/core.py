"""Bounded signed Core v1 client. Never follows redirects or logs payloads/keys."""
from dataclasses import dataclass,field
import hashlib
import hmac
import json
import secrets
import time
import re
from urllib.parse import urlsplit
import httpx

from azella_core.errors import CoreError

@dataclass(frozen=True)
class Settings:
    url:str
    key_id:str
    secret:str=field(repr=False)
    def __post_init__(self):
        p=urlsplit(self.url)
        if p.scheme not in ('http','https') or not p.hostname or p.username or p.password or p.query or p.fragment or p.path not in ('','/'):
            raise ValueError('Core URL must be an origin')
        if p.scheme=='http' and p.hostname not in ('localhost','127.0.0.1','::1'):raise ValueError('TLS required outside loopback')
        try:p.port
        except ValueError:raise ValueError('Invalid Core port') from None
        if len(self.secret)<32 or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',self.key_id):raise ValueError('Configure a scoped Core key')

class CoreClient:
    def __init__(self,settings,client=None):
        self.settings=settings
        self.client=client or httpx.AsyncClient(timeout=httpx.Timeout(30,connect=5),follow_redirects=False,trust_env=False,limits=httpx.Limits(max_connections=4,max_keepalive_connections=2))
    async def close(self):await self.client.aclose()
    async def request(self,path,data,*,binary=False):
        if not path.startswith('/core/v1/') or '?' in path or '#' in path:raise ValueError('Invalid Core path')
        body=json.dumps(data,ensure_ascii=False,separators=(',',':')).encode()
        if len(body)>32768:raise ValueError('Request too large')
        ts=str(int(time.time()));nonce=secrets.token_urlsafe(24)
        message='\n'.join(('POST',path,ts,nonce,hashlib.sha256(body).hexdigest()))
        signature=hmac.new(self.settings.secret.encode(),message.encode(),hashlib.sha256).hexdigest()
        headers={'Content-Type':'application/json','X-Azella-Key':self.settings.key_id,'X-Azella-Time':ts,'X-Azella-Nonce':nonce,'X-Azella-Signature':signature}
        try:
            async with self.client.stream('POST',self.settings.url.rstrip('/')+path,content=body,headers=headers) as r:
                if r.status_code!=200:raise CoreError(r.status_code)
                result=bytearray()
                async for chunk in r.aiter_bytes():
                    result.extend(chunk)
                    if len(result)>(10*1024*1024 if binary else 262144):raise CoreError(502)
                if binary:return bytes(result)
                decoded=json.loads(result)
                if not isinstance(decoded,dict):raise CoreError(502)
                return decoded
        except (httpx.HTTPError,ValueError):raise CoreError(503) from None
