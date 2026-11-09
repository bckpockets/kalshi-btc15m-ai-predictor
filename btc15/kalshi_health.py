"""Shared Kalshi health and polite backoff.

The documented production Trade API host stays
https://external-api.kalshi.com/trade-api/v2. This module does not send
traffic to any other host.

One health file, when KALSHI_HEALTH_PATH is set, is shared by the paper
runner and the depth recorder. While a probe is scheduled, both skip HTTP.
A 403 pauses new intents immediately. Other non-2xx responses pause intents
after three consecutive failures. Recovery is the next 2xx probe, not a
burst of polls.

403 backoff starts at 60s and doubles, with jitter, until 900s (15 minutes).
That is inside the 10–30 minute band: long enough that a forbidden client
stops hammering nginx, and short enough that a restored host is seen within
the hour. At the cap the two processes together make one request about every
15 minutes. 429 and 5xx use the same shape with a 600s cap. A numeric
Retry-After is honored and capped at 1800s.
"""
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import random
import threading
from pathlib import Path
from btc15.domain import utc

DOCUMENTED_BASE = 'https://external-api.kalshi.com/trade-api/v2'
FORBIDDEN_BASE = 60.0
FORBIDDEN_CAP = 900.0
SERVER_BASE = 15.0
RATE_BASE = 30.0
SERVER_CAP = 600.0
RETRY_AFTER_CAP = 1800.0
SUSTAINED_OTHER = 3

def blank_state():
    return {
        'schema': 'kalshi-health-v1',
        'host': DOCUMENTED_BASE,
        'healthy': True,
        'first_failure_at': None,
        'last_status_code': None,
        'consecutive_failures': 0,
        'last_success_at': None,
        'next_probe_at': None,
        'backoff_seconds': 0,
        'last_outage_started_at': None,
        'recovered_at': None,
    }

def backoff_seconds(status, consecutive, retry_after=None, rng=None):
    """Seconds until the next single probe. Jitter is 0.8–1.2, then the cap."""
    if retry_after is not None:
        try:
            requested = float(retry_after)
        except (TypeError, ValueError):
            requested = None
        if requested is not None and requested >= 0:
            return min(RETRY_AFTER_CAP, max(1.0, requested))
    roll = rng if rng is not None else random.random
    jitter = 0.8 + 0.4 * float(roll())
    count = max(1, int(consecutive))
    if status == 403:
        base, cap = FORBIDDEN_BASE, FORBIDDEN_CAP
    elif status == 429:
        base, cap = RATE_BASE, SERVER_CAP
    else:
        base, cap = SERVER_BASE, SERVER_CAP
    raw = base * (2 ** (count - 1))
    return min(cap, raw * jitter)

def _seed_failure(now):
    raw = os.environ.get('KALSHI_OUTAGE_STARTED_AT')
    if not raw:
        return now
    try:
        seeded = utc(raw)
    except (TypeError, ValueError):
        return now
    if seeded > now:
        return now
    return seeded

class KalshiUnavailable(RuntimeError):
    def __init__(self, state):
        self.state = dict(state)
        super().__init__(
            'Kalshi unavailable '
            f"status={state.get('last_status_code')} "
            f"consecutive={state.get('consecutive_failures')} "
            f"first_failure_at={state.get('first_failure_at')} "
            f"last_success_at={state.get('last_success_at')} "
            f"next_probe_at={state.get('next_probe_at')}"
        )

class Health:
    def __init__(self, path=None, now=None, rng=None):
        self.path = Path(path) if path else None
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._rng = rng
        self._memory = blank_state()
        self._thread = threading.Lock()
        self._fh = None
    def now(self):
        moment = self._now()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)
    def snapshot(self):
        with self._exclusive():
            return self._load()
    def allows_intents(self):
        return bool(self.snapshot().get('healthy', True))
    def admission(self):
        """'allow' one HTTP call, or 'skip' with no network."""
        with self._exclusive():
            state = self._load()
            nxt = state.get('next_probe_at')
            if nxt and self.now() < utc(nxt):
                return 'skip'
            if not state.get('healthy', True):
                state['next_probe_at'] = (self.now() + timedelta(seconds=20)).isoformat()
                self._store(state)
            return 'allow'
    def observe(self, status, retry_after=None, error=None):
        with self._exclusive():
            state = self._load()
            moment = self.now()
            if isinstance(status, int) and 200 <= status < 300:
                if not state.get('healthy', True):
                    state['last_outage_started_at'] = state.get('first_failure_at')
                    state['recovered_at'] = moment.isoformat()
                    logging.error(
                        'Kalshi healthy again status=%s last_outage_started_at=%s recovered_at=%s last_success_at=%s',
                        status, state.get('last_outage_started_at'), state['recovered_at'], moment.isoformat(),
                    )
                state['healthy'] = True
                state['consecutive_failures'] = 0
                state['last_status_code'] = status
                state['last_success_at'] = moment.isoformat()
                state['first_failure_at'] = None
                state['next_probe_at'] = None
                state['backoff_seconds'] = 0
                self._store(state)
                return state
            count = int(state.get('consecutive_failures') or 0) + 1
            state['consecutive_failures'] = count
            state['last_status_code'] = status if isinstance(status, int) else None
            if not state.get('first_failure_at'):
                started = _seed_failure(moment) if status == 403 else moment
                state['first_failure_at'] = started.isoformat()
            delay = backoff_seconds(status if isinstance(status, int) else None, count, retry_after, self._rng)
            state['backoff_seconds'] = delay
            state['next_probe_at'] = (moment + timedelta(seconds=delay)).isoformat()
            sustained = status == 403 or count >= SUSTAINED_OTHER
            was = bool(state.get('healthy', True))
            if sustained:
                state['healthy'] = False
            self._store(state)
            logging.error(
                'Kalshi non-2xx status=%s consecutive=%s first_failure_at=%s last_success_at=%s backoff_seconds=%s error=%s',
                state.get('last_status_code'), count, state.get('first_failure_at'), state.get('last_success_at'), round(delay, 1), error,
            )
            if was and not state['healthy']:
                logging.error('Kalshi marked unhealthy; new paper intents stay closed until a 2xx probe')
            return state
    def _exclusive(self):
        return _Guard(self)
    def _load(self):
        if self.path is None:
            return dict(self._memory)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self._fh is None:
            self._fh = open(self.path, 'a+', encoding='utf-8')
        import fcntl
        fcntl.flock(self._fh, fcntl.LOCK_EX)
        self._fh.seek(0)
        raw = self._fh.read()
        if not raw.strip():
            return blank_state()
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError:
            return blank_state()
        state = blank_state()
        state.update(loaded)
        state['host'] = DOCUMENTED_BASE
        return state
    def _store(self, state):
        state['host'] = DOCUMENTED_BASE
        if self.path is None:
            self._memory = dict(state)
            return
        payload = json.dumps(state, indent=2)
        self._fh.seek(0)
        self._fh.truncate()
        self._fh.write(payload)
        self._fh.flush()
        os.fsync(self._fh.fileno())
    def close(self):
        if self._fh is not None:
            import fcntl
            try:
                fcntl.flock(self._fh, fcntl.LOCK_UN)
            except OSError:
                pass
            self._fh.close()
            self._fh = None

class _Guard:
    def __init__(self, health):
        self.health = health
    def __enter__(self):
        self.health._thread.acquire()
        return self
    def __exit__(self, exc_type, exc, tb):
        if self.health.path is not None and self.health._fh is not None:
            import fcntl
            try:
                fcntl.flock(self.health._fh, fcntl.LOCK_UN)
            except OSError:
                pass
        self.health._thread.release()

_SINGLETON = None
_SINGLETON_KEY = None

def get_health():
    global _SINGLETON, _SINGLETON_KEY
    key = os.environ.get('KALSHI_HEALTH_PATH') or ''
    if _SINGLETON is None or _SINGLETON_KEY != key:
        _SINGLETON = Health(key or None)
        _SINGLETON_KEY = key
    return _SINGLETON

def reset_health(path=None, now=None, rng=None):
    """Test hook. Production code uses get_health()."""
    global _SINGLETON, _SINGLETON_KEY
    if _SINGLETON is not None:
        _SINGLETON.close()
    _SINGLETON = Health(path, now=now, rng=rng)
    _SINGLETON_KEY = os.environ.get('KALSHI_HEALTH_PATH') or ''
    return _SINGLETON

def write_status(path, state, error=None):
    """Merge Kalshi health into status.json. Other keys are left in place."""
    path = Path(path)
    current = {}
    if path.exists():
        try:
            current = json.loads(path.read_text(encoding='utf-8'))
        except json.JSONDecodeError:
            current = {}
    if not isinstance(current, dict):
        current = {}
    unhealthy = not bool(state.get('healthy', True))
    current.update({
        'kalshi_base': DOCUMENTED_BASE,
        'kalshi_healthy': not unhealthy,
        'first_failure_at': state.get('first_failure_at'),
        'last_status_code': state.get('last_status_code'),
        'consecutive_failures': state.get('consecutive_failures') or 0,
        'last_success_at': state.get('last_success_at'),
        'next_probe_at': state.get('next_probe_at'),
        'backoff_seconds': state.get('backoff_seconds') or 0,
        'last_outage_started_at': state.get('last_outage_started_at'),
        'kalshi_error': error if error else ('Kalshi responses are non-2xx; new intents are paused' if unhealthy else None),
    })
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(current, indent=2), encoding='utf-8')
    os.replace(temporary, path)
    return current
