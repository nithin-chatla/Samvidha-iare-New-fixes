"""Tiny in-memory sliding window rate limiter (same idea as server1_portal/guard.py)."""
import collections
import os
import threading
import time

_hits = {}
_lock = threading.Lock()


def too_many(key, limit, window=60.0):
    """Return seconds to wait if `key` made more than `limit` calls in `window` seconds, else 0."""
    now = time.time()
    with _lock:
        dq = _hits.setdefault(key, collections.deque())
        while dq and dq[0] <= now - window:
            dq.popleft()
        if len(dq) >= limit:
            return int(dq[0] + window - now) + 1
        dq.append(now)
        if len(_hits) > 20000:
            for k in [k for k, d in _hits.items() if not d or d[-1] <= now - window]:
                _hits.pop(k, None)
        return 0


def client_ip(request):
    xff = request.headers.get("X-Forwarded-For", "")
    return (xff.split(",")[0].strip() if xff else "") or request.remote_addr or "?"


def env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
