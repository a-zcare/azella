"""Telegram-to-Core bridge. Provider credentials remain in the Core process."""
import json
import os
import secrets
import time
from urllib.parse import urlsplit
import httpx
from .auth import signature


def configured():return bool(os.getenv('AZELLA_TELEGRAM_CORE_SECRET') and os.getenv('AZELLA_TELEGRAM_CORE_KEY_ID'))

async def request(path,data,*,client=None):
    origin=os.getenv('AZELLA_CORE_URL','http://127.0.0.1:8080').rstrip('/')
    url=urlsplit(origin)
    if url.scheme not in ('http','https') or url.username or url.password or url.path not in ('','/') or url.query or url.fragment or not url.hostname:raise ValueError('Invalid Core origin')
    if url.scheme=='http' and url.hostname not in ('127.0.0.1','::1','localhost'):raise ValueError('Core requires TLS outside loopback')
    secret=os.getenv('AZELLA_TELEGRAM_CORE_SECRET','');kid=os.getenv('AZELLA_TELEGRAM_CORE_KEY_ID','')
    if len(secret)<32 or not kid:raise PermissionError('Telegram Core credential is not configured')
    body=json.dumps(data,ensure_ascii=False,separators=(',',':')).encode()
    if len(body)>7*1024*1024:raise ValueError('Core request too large')
    ts=str(int(time.time()));nonce=secrets.token_urlsafe(24)
    headers={'Content-Type':'application/json','X-Azella-Key':kid,'X-Azella-Time':ts,'X-Azella-Nonce':nonce,'X-Azella-Signature':signature(secret,'POST',path,ts,nonce,body)}
    own=client is None;client=client or httpx.AsyncClient(timeout=30,follow_redirects=False,trust_env=False,limits=httpx.Limits(max_connections=2))
    try:
        async with client.stream('POST',origin+path,content=body,headers=headers) as result:
            if result.status_code==403:raise PermissionError('Core AI access denied')
            if result.status_code==429:raise BlockingIOError('Core AI limit')
            if result.status_code!=200:raise ConnectionError('Core unavailable')
            raw=bytearray()
            async for chunk in result.aiter_bytes():
                raw.extend(chunk)
                if len(raw)>(16*1024*1024 if path=='/core/v1/privacy' else 262144):raise ConnectionError('Core response too large')
            return json.loads(raw)
    finally:
        if own:await client.aclose()


async def heartbeat_worker():
    import asyncio
    failures=0
    while True:
        try:
            if configured():await request('/core/v1/runtime/heartbeat',{'connected':True})
            failures=0
        except (ValueError,PermissionError,BlockingIOError,ConnectionError,httpx.HTTPError):failures=min(failures+1,3)
        await asyncio.sleep(min(120,30*(2**failures))+secrets.randbelow(3000)/1000)
