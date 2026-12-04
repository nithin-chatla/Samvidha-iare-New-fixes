"""
Protection layer for the Samvidha portal server.

Everything that stops the server from hanging lives here, so app.py only has
to call it:

  * GuardedSession   - a requests.Session that talks to IARE through a bounded
                       semaphore, with capped timeouts, a shared connection pool
                       and failure tracking (so "IARE is down" is never mistaken
                       for "no data").
  * RateLimiter      - sliding window limits (per user, per IP, per login).
  * TTLCache         - per-key cache with a lock, request coalescing
                       (many identical requests = 1 IARE call) and
                       stale-on-error.
  * LoginGate        - login single-flight + short result cache + wrong-password
                       memory, so a retry loop cannot hammer IARE.
  * signed tokens    - HMAC signed login tokens (optional, env TOKEN_SECRET).

No Flask import here, so it can be unit tested on its own.
"""
import base64
import collections
import copy
import hashlib
import hmac
import json
import os
import threading
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Settings (all can be changed with Render environment variables)
# ---------------------------------------------------------------------------
IARE_MAX_CONCURRENT = _env_int("IARE_MAX_CONCURRENT", 12)   # calls to IARE at one moment
IARE_QUEUE_WAIT = _env_float("IARE_QUEUE_WAIT", 6.0)        # seconds a call may wait for a slot
UPSTREAM_TIMEOUT = _env_float("UPSTREAM_TIMEOUT", 12.0)     # max seconds for one IARE call
UPSTREAM_CONNECT_TIMEOUT = _env_float("UPSTREAM_CONNECT_TIMEOUT", 5.0)
STALE_TTL = _env_int("STALE_TTL", 3600)                     # how long old data may be served if IARE is down
EMPTY_TTL = _env_int("EMPTY_TTL", 30)                       # how long an empty answer is remembered
CACHE_MAX_ITEMS = _env_int("CACHE_MAX_ITEMS", 3000)

RATE_LOGIN_PER_USER_IP = _env_int("RATE_LOGIN_PER_USER_IP", 6)    # per minute
RATE_LOGIN_PER_USER = _env_int("RATE_LOGIN_PER_USER", 20)         # per minute
RATE_LOGIN_PER_IP = _env_int("RATE_LOGIN_PER_IP", 600)            # per minute (campus Wi-Fi shares one IP)
RATE_API_PER_SESSION = _env_int("RATE_API_PER_SESSION", 120)      # per minute
RATE_API_PER_IP = _env_int("RATE_API_PER_IP", 3000)               # per minute (campus Wi-Fi shares one IP)

TOKEN_SECRET = os.environ.get("TOKEN_SECRET", "")
REQUIRE_SIGNED_TOKENS = os.environ.get("REQUIRE_SIGNED_TOKENS", "0") == "1"

# Random per-process key used only to hash credentials in memory.
_PROC_KEY = os.urandom(32)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class UpstreamBusy(requests.exceptions.RequestException):
    """All IARE slots are taken and we waited long enough. Fail fast instead of queueing."""


class UpstreamUnavailable(Exception):
    """IARE could not be reached (timeout, connection error, 5xx) and there is no old copy."""


class RateLimited(Exception):
    def __init__(self, retry_after=1, scope=""):
        super().__init__("rate_limited")
        self.retry_after = max(1, int(retry_after))
        self.scope = scope


# ---------------------------------------------------------------------------
# Failure tracking: tells us if a scrape "returned empty" because IARE failed
# ---------------------------------------------------------------------------
_tl = threading.local()


class Tracker:
    __slots__ = ("failed", "reason")

    def __init__(self):
        self.failed = False
        self.reason = ""


def mark_failed(reason=""):
    t = getattr(_tl, "tracker", None)
    if t is not None:
        t.failed = True
        if not t.reason:
            t.reason = reason


def tracked(fn, *args, **kwargs):
    """Run fn and report (result, failed). failed=True if any IARE call inside failed."""
    t = Tracker()
    prev = getattr(_tl, "tracker", None)
    _tl.tracker = t
    try:
        res = fn(*args, **kwargs)
    finally:
        _tl.tracker = prev
        if t.failed and prev is not None:
            prev.failed = True
            if not prev.reason:
                prev.reason = t.reason
    return res, t.failed


def bind(fn):
    """Wrap fn so that, inside another thread, failures are reported to the caller's tracker."""
    parent = getattr(_tl, "tracker", None)

    def runner(*a, **k):
        prev = getattr(_tl, "tracker", None)
        _tl.tracker = parent
        try:
            return fn(*a, **k)
        finally:
            _tl.tracker = prev

    return runner


# ---------------------------------------------------------------------------
# IARE access: bounded, capped, pooled
# ---------------------------------------------------------------------------
_IARE_SEM = threading.BoundedSemaphore(IARE_MAX_CONCURRENT)
_stats_lock = threading.Lock()
STATS = {"iare_calls": 0, "iare_inflight": 0, "iare_busy_rejected": 0, "iare_failures": 0}

HTTP_ADAPTER = HTTPAdapter(
    pool_connections=20,
    pool_maxsize=max(40, IARE_MAX_CONCURRENT * 2),
    max_retries=Retry(total=1, connect=1, read=0, status=0, backoff_factor=0.2),
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _cap_timeout(t):
    """Short calls keep their own limit (never above the cap). Long ones (uploads) are left alone."""
    if t is None:
        return (UPSTREAM_CONNECT_TIMEOUT, UPSTREAM_TIMEOUT)
    if isinstance(t, (int, float)):
        if t <= 20:
            return (min(UPSTREAM_CONNECT_TIMEOUT, float(t)), min(float(t), UPSTREAM_TIMEOUT))
        return t
    return t


class GuardedSession(requests.Session):
    """requests.Session for IARE. Adds a concurrency limit, timeout cap and failure marking."""

    sid = ""
    username = ""

    def request(self, method, url, **kwargs):
        kwargs["timeout"] = _cap_timeout(kwargs.get("timeout"))
        if not _IARE_SEM.acquire(timeout=IARE_QUEUE_WAIT):
            with _stats_lock:
                STATS["iare_busy_rejected"] += 1
            mark_failed("busy")
            raise UpstreamBusy("IARE call queue is full")
        with _stats_lock:
            STATS["iare_calls"] += 1
            STATS["iare_inflight"] += 1
        try:
            resp = super().request(method, url, **kwargs)
        except requests.exceptions.RequestException as e:
            with _stats_lock:
                STATS["iare_failures"] += 1
            mark_failed(type(e).__name__)
            raise
        finally:
            with _stats_lock:
                STATS["iare_inflight"] -= 1
            _IARE_SEM.release()
        if resp.status_code >= 500:
            with _stats_lock:
                STATS["iare_failures"] += 1
            mark_failed("http_%d" % resp.status_code)
        return resp


def new_session():
    s = GuardedSession()
    s.mount("https://", HTTP_ADAPTER)
    s.mount("http://", HTTP_ADAPTER)
    s.headers.update({"User-Agent": USER_AGENT})
    return s


def session_id(cookies, csrf=""):
    """Stable id of one IARE session. Used in cache keys so users can never see each other's data."""
    raw = json.dumps(sorted((cookies or {}).items()), separators=(",", ":")) + "|" + (csrf or "")
    return hmac.new(_PROC_KEY, raw.encode(), hashlib.sha256).hexdigest()[:24]


# ---------------------------------------------------------------------------
# Rate limiting (sliding window, in memory)
# ---------------------------------------------------------------------------
class RateLimiter:
    def __init__(self):
        self._hits = {}
        self._lock = threading.Lock()
        self._last_purge = time.time()

    def hit(self, key, limit, window=60.0):
        """Count one request. Raises RateLimited if over limit."""
        now = time.time()
        with self._lock:
            dq = self._hits.get(key)
            if dq is None:
                dq = collections.deque()
                self._hits[key] = dq
            cutoff = now - window
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                raise RateLimited(retry_after=dq[0] + window - now + 0.5, scope=key.split(":", 1)[0])
            dq.append(now)
            if now - self._last_purge > 120:
                self._purge(now, window)

    def _purge(self, now, window):
        self._last_purge = now
        for k in [k for k, d in self._hits.items() if not d or d[-1] <= now - window - 5]:
            self._hits.pop(k, None)


RATE = RateLimiter()


# ---------------------------------------------------------------------------
# Cache with coalescing and stale-on-error
# ---------------------------------------------------------------------------
class _Flight:
    __slots__ = ("event", "value", "exc")

    def __init__(self):
        self.event = threading.Event()
        self.value = None
        self.exc = None


class TTLCache:
    """
    get_or_compute(key, ttl, compute):
        compute() -> (value, failed, empty)
          failed: IARE failed during the call; value is not trusted and not cached
          empty : value is legitimately empty / unparsed; remembered only for EMPTY_TTL
    Returns (value, source) where source is "cache", "live" or "stale".
    Raises UpstreamUnavailable if the call failed and no old copy exists.
    """

    def __init__(self, max_items=CACHE_MAX_ITEMS):
        self._data = {}     # key -> (value, stored_at, ttl)
        self._flights = {}
        self._lock = threading.Lock()
        self._max = max_items

    # -- plain access
    def peek(self, key):
        with self._lock:
            return self._data.get(key)

    def set(self, key, value, ttl):
        with self._lock:
            self._data[key] = (value, time.time(), ttl)
            if len(self._data) > self._max:
                self._evict_locked()

    def delete_prefix(self, prefix):
        with self._lock:
            for k in [k for k in self._data if k.startswith(prefix)]:
                del self._data[k]

    def size(self):
        with self._lock:
            return len(self._data)

    def _evict_locked(self):
        now = time.time()
        for k in [k for k, (_, ts, _t) in self._data.items() if now - ts > STALE_TTL]:
            del self._data[k]
        if len(self._data) > self._max:
            oldest = sorted(self._data.items(), key=lambda kv: kv[1][1])
            for k, _ in oldest[: max(1, len(oldest) // 5)]:
                del self._data[k]

    # -- main entry
    def get_or_compute(self, key, ttl, compute, wait_timeout=30.0, max_age=None):
        """max_age: accept a cached copy only if it is younger than this many seconds."""
        now = time.time()
        with self._lock:
            entry = self._data.get(key)
            if entry is not None and now - entry[1] < (entry[2] if max_age is None else min(entry[2], max_age)):
                return copy.deepcopy(entry[0]), "cache"
            flight = self._flights.get(key)
            leader = flight is None
            if leader:
                flight = _Flight()
                self._flights[key] = flight
        if not leader:
            # Someone is already asking IARE the same question. Wait for their answer.
            flight.event.wait(wait_timeout)
            if flight.exc is not None:
                raise flight.exc
            if flight.event.is_set():
                return copy.deepcopy(flight.value[0]), flight.value[1]
            # Leader took too long: fall back to old data if we have it.
            stale = self._stale(key)
            if stale is not None:
                return stale, "stale"
            raise UpstreamUnavailable("timeout waiting for shared request")
        try:
            try:
                value, failed, empty = compute()
            except BaseException as e:  # SessionExpiredError etc: share with waiting requests
                flight.exc = e
                raise
            if failed:
                stale = self._stale(key)
                if stale is not None:
                    flight.value = (stale, "stale")
                    return copy.deepcopy(stale), "stale"
                err = UpstreamUnavailable("upstream_unavailable")
                flight.exc = err
                raise err
            self.set(key, value, min(ttl, EMPTY_TTL) if empty else ttl)
            flight.value = (value, "live")
            return copy.deepcopy(value), "live"
        finally:
            with self._lock:
                self._flights.pop(key, None)
            flight.event.set()

    def _stale(self, key):
        with self._lock:
            entry = self._data.get(key)
            if entry is not None and time.time() - entry[1] < STALE_TTL:
                return copy.deepcopy(entry[0])
        return None


CACHE = TTLCache()


# ---------------------------------------------------------------------------
# Signed tokens (optional)
# ---------------------------------------------------------------------------
def _b64(b):
    return base64.urlsafe_b64encode(b).decode()


def make_token(data):
    raw = _b64(json.dumps(data).encode())
    if not TOKEN_SECRET:
        return raw  # same format as the old server
    sig = hmac.new(TOKEN_SECRET.encode(), raw.encode(), hashlib.sha256).digest()
    return raw + "." + _b64(sig).rstrip("=")


def parse_token(token_str):
    """Return the token data dict, or None if invalid. Old unsigned tokens are accepted
    unless REQUIRE_SIGNED_TOKENS=1."""
    try:
        if "." in token_str:
            raw, sig = token_str.split(".", 1)
            if not TOKEN_SECRET:
                return None
            good = _b64(hmac.new(TOKEN_SECRET.encode(), raw.encode(), hashlib.sha256).digest()).rstrip("=")
            if not hmac.compare_digest(good, sig):
                return None
        else:
            raw = token_str
            if REQUIRE_SIGNED_TOKENS and TOKEN_SECRET:
                return None
        data = json.loads(base64.urlsafe_b64decode(raw.encode()).decode())
        if not isinstance(data, dict):
            return None
        if not isinstance(data.get("c", {}), dict):
            return None
        return data
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Login gate: single flight + short result memory
# ---------------------------------------------------------------------------
LOGIN_OK_TTL = _env_int("LOGIN_OK_TTL", 30)
LOGIN_BAD_TTL = _env_int("LOGIN_BAD_TTL", 60)      # same wrong password again
LOGIN_UPSTREAM_TTL = _env_int("LOGIN_UPSTREAM_TTL", 5)


def credential_key(username, password):
    return hmac.new(_PROC_KEY, (username.strip().lower() + "\0" + password).encode(), hashlib.sha256).hexdigest()


class LoginGate:
    """
    run(key, do_login) -> (kind, payload)
        kind "ok"       payload = token data (cookies etc)
        kind "invalid"  payload = ""
        kind "upstream" payload = error text
        kind "rate_limited" payload = seconds to wait
    do_login() is called at most once per key at a time; identical logins that arrive
    meanwhile (or within the short memory window) share its result.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._memory = {}    # key -> (kind, payload, expires, sid)
        self._flights = {}

    def forget_sid(self, sid):
        """A session turned out to be expired: do not hand it out again."""
        if not sid:
            return
        with self._lock:
            for k in [k for k, v in self._memory.items() if v[3] == sid]:
                del self._memory[k]

    def run(self, key, do_login, wait_timeout=35.0):
        now = time.time()
        with self._lock:
            mem = self._memory.get(key)
            if mem is not None and mem[2] > now:
                return mem[0], copy.deepcopy(mem[1])
            flight = self._flights.get(key)
            leader = flight is None
            if leader:
                flight = _Flight()
                self._flights[key] = flight
            if len(self._memory) > 5000:
                for k in [k for k, v in self._memory.items() if v[2] <= now]:
                    del self._memory[k]
        if not leader:
            flight.event.wait(wait_timeout)
            if flight.event.is_set() and flight.value is not None:
                return flight.value[0], copy.deepcopy(flight.value[1])
            return "upstream", "timeout waiting for shared login"
        try:
            try:
                kind, payload = do_login()
            except RateLimited as e:
                kind, payload = "rate_limited", e.retry_after
            except Exception as e:
                kind, payload = "upstream", "exception: %s" % e
            ttl = {"ok": LOGIN_OK_TTL, "invalid": LOGIN_BAD_TTL, "rate_limited": 0}.get(kind, LOGIN_UPSTREAM_TTL)
            sid = ""
            if kind == "ok":
                sid = session_id(payload.get("c", {}), payload.get("x", ""))
            if ttl > 0:
                with self._lock:
                    self._memory[key] = (kind, copy.deepcopy(payload), time.time() + ttl, sid)
            flight.value = (kind, payload)
            return kind, copy.deepcopy(payload)
        finally:
            with self._lock:
                self._flights.pop(key, None)
            flight.event.set()


LOGIN_GATE = LoginGate()
