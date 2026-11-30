"""Pure policy checks; no network access or destructive operations."""
import re
import time
from collections import defaultdict, deque
from urllib.parse import urlsplit

class RateLimiter:
    def __init__(self, limit=5, window=60, max_keys=10000):
        self.limit, self.window = limit, window
        self.max_keys = max_keys
        self._next_sweep = 0
        self.events = defaultdict(deque)
    def allow(self, user_id, now=None):
        now = time.monotonic() if now is None else now
        if now >= self._next_sweep:
            for key, queue in list(self.events.items()):
                if not queue or now - queue[-1] >= self.window:
                    del self.events[key]
            self._next_sweep = now + self.window
        if user_id not in self.events and len(self.events) >= self.max_keys:
            return False
        events = self.events[user_id]
        while events and now-events[0] >= self.window:
            events.popleft()
        if len(events) >= self.limit:
            return False
        events.append(now)
        return True

URL_RE = re.compile(r'https?://[^\s<>]+', re.I)
def safe_urls(text, max_urls=2, max_length=2500):
    if len(text) > max_length:
        return False
    urls = URL_RE.findall(text)
    if len(urls) > max_urls:
        return False
    for url in urls:
        try:
            p = urlsplit(url)
            if p.scheme != 'https' or not p.hostname or p.username or p.password:
                return False
            if p.hostname.lower() in ('localhost',) or p.hostname.endswith(('.local','.internal')):
                return False
        except ValueError:
            return False
    return True

def needs_review(confidence, ambiguous=False, threshold=0.9):
    return ambiguous or confidence is None or confidence < threshold
