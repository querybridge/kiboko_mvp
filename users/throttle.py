"""Limits on password guessing and on emailed codes and links (F4).

Counts live in the 'throttle' cache (a database table), keyed by what is being
limited: the account name a sign-in tried, the email a code or link went to, and
the client IP. A count expires a fixed window after its first hit.
"""
import hashlib
import time
import unicodedata

from django.core.cache import caches

LOCKED_MESSAGE = 'Too many attempts. Please wait 15 minutes and try again.'

# kind -> (limit, window seconds)
LIMITS = {
    'login_account': (5, 15 * 60),     # the account the sign-in resolves to
    'login_name': (5, 15 * 60),        # the name as typed, normalized
    'login_ip': (20, 15 * 60),
    'reset_email': (3, 60 * 60),
    'reset_ip': (10, 60 * 60),
    'code_email': (3, 60 * 60),
    'code_ip': (10, 60 * 60),
}


def client_ip(request):
    """The client's address. PythonAnywhere's front end passes it in X-Real-IP."""
    return (request.META.get('HTTP_X_REAL_IP') or request.META.get('REMOTE_ADDR') or '').strip()


def normalize(value):
    """What a value counts as: NFKC (as the sign-in form normalizes the username
    before the lookup, so look-alike characters reach the same account), trimmed,
    lower-cased."""
    return unicodedata.normalize('NFKC', str(value)).strip().lower()


def _key(kind, value):
    digest = hashlib.sha256(normalize(value).encode()).hexdigest()[:32]
    return f'thr:{kind}:{digest}'


def _get(kind, value):
    entry = caches['throttle'].get(_key(kind, value))
    if not entry or entry[1] <= time.time():
        return 0
    return entry[0]


def is_limited(**values):
    """True if any of the given kind=value counts has reached its limit."""
    return any(_get(kind, v) >= LIMITS[kind][0] for kind, v in values.items() if v)


def hit(**values):
    """Count one attempt against each given kind=value."""
    cache = caches['throttle']
    now = time.time()
    for kind, value in values.items():
        if not value:
            continue
        key = _key(kind, value)
        entry = cache.get(key)
        if not entry or entry[1] <= now:
            entry = (0, now + LIMITS[kind][1])
        cache.set(key, (entry[0] + 1, entry[1]), timeout=max(1, int(entry[1] - now)))


def clear(**values):
    for kind, value in values.items():
        if value:
            caches['throttle'].delete(_key(kind, value))
