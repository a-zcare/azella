"""Pure, testable authorization and anti-flood decisions."""
from collections import defaultdict, deque
from time import monotonic

ROLES = ('user', 'admin', 'owner')

def role_for(user_id, owner_ids, admin_ids):
    if user_id in owner_ids: return 'owner'
    if user_id in admin_ids: return 'admin'
    return 'user'

def can_manage(actor_role, target_role):
    return actor_role in ('admin', 'owner') and target_role == 'user'

def warning_action(count, threshold=3):
    if threshold < 1: raise ValueError('threshold must be positive')
    return 'mute' if count >= threshold else 'warn'

class FloodGuard:
    def __init__(self, max_messages=8, seconds=20):
        self.max_messages, self.seconds = max_messages, seconds
        self._events = defaultdict(deque)
        self._next_sweep = 0
    def exceeded(self, chat_id, user_id, now=None):
        now = monotonic() if now is None else now
        if now >= self._next_sweep:
            for key, queue in list(self._events.items()):
                if not queue or now - queue[-1] >= self.seconds:
                    del self._events[key]
            self._next_sweep = now + self.seconds
        key = (chat_id, user_id)
        q = self._events[key]
        while q and now - q[0] >= self.seconds: q.popleft()
        q.append(now)
        # Keep only the evidence needed for the threshold, even during a flood.
        while len(q) > self.max_messages + 1:
            q.popleft()
        return len(q) > self.max_messages
