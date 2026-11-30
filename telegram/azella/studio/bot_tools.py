"""Resolve the configured bot's public tools; never return its token."""
import os
import re
import httpx


async def sticker_link(client=None):
    username=os.getenv('BOT_USERNAME','').strip().lstrip('@')
    token=os.getenv('BOT_TOKEN','').strip()
    if not re.fullmatch(r'[A-Za-z0-9_]{5,32}',username):
        username=''
        if token:
            if client is None:
                async with httpx.AsyncClient(timeout=8,trust_env=False,follow_redirects=False) as local:
                    return await sticker_link(local)
            try:
                result=await client.get('https://api.telegram.org/bot'+token+'/getMe')
                result.raise_for_status()
                data=result.json()
                candidate=data.get('result',{}).get('username','') if data.get('ok') else ''
                if re.fullmatch(r'[A-Za-z0-9_]{5,32}',candidate):username=candidate
            except Exception:
                pass
    return dict(command='/stickers',url='https://t.me/'+username+'?start=stickers' if username else None)
