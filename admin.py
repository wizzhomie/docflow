"""The owner's back office: one password, one signed cookie, no user table.

The public demo deliberately hides the working documents: a visitor sees the
labelled showcase and their own uploads. That leaves the operator without a place
to look at everything, which is what this module opens.

The door is a password kept in the environment, not a user record: there is one
person, they are the owner, and a login row for them would be a second account to
keep in sync with a deployment. The cookie carries an expiry and a signature, so a
forged value is rejected without asking anybody; rotating the secret signs out
every browser at once.
"""

from __future__ import annotations

import hmac
import time
from collections import defaultdict, deque
from hashlib import sha256

import settings

COOKIE = settings.ADMIN_COOKIE


def enabled() -> bool:
    """Both halves are needed: a password to check, a secret to sign with."""
    return bool(settings.ADMIN_PASSWORD and settings.ADMIN_SECRET)


def check_password(given: str | None) -> bool:
    """Compare in constant time: a timing answer would leak the prefix."""
    if not enabled() or not given:
        return False
    return hmac.compare_digest(given.encode('utf-8'), settings.ADMIN_PASSWORD.encode('utf-8'))


def _sign(expiry: str) -> str:
    return hmac.new(
        settings.ADMIN_SECRET.encode('utf-8'), expiry.encode('utf-8'), sha256
    ).hexdigest()


def issue(now: float | None = None) -> str:
    """A cookie value: when it expires, and proof that we wrote that expiry."""
    expiry = str(int((now if now is not None else time.time()) + settings.ADMIN_TTL))
    return f'{expiry}.{_sign(expiry)}'


def valid(token: str | None, now: float | None = None) -> bool:
    if not enabled() or not token:
        return False
    expiry, _, signature = token.partition('.')
    if not expiry.isdigit() or not signature:
        return False
    if not hmac.compare_digest(signature, _sign(expiry)):
        return False
    return int(expiry) > (now if now is not None else time.time())


def signed_in(request) -> bool:
    return valid(request.cookies.get(COOKIE))


# --- guessing ------------------------------------------------------------------

_ATTEMPTS: dict[str, deque[float]] = defaultdict(deque)


def throttled(client: str, now: float | None = None) -> bool:
    """Whether this address has used up its attempts inside the window."""
    moment = now if now is not None else time.time()
    window = settings.ADMIN_ATTEMPT_WINDOW
    hits = _ATTEMPTS[client]
    while hits and moment - hits[0] > window:
        hits.popleft()
    return len(hits) >= settings.ADMIN_ATTEMPTS


def note_attempt(client: str, now: float | None = None) -> None:
    _ATTEMPTS[client].append(now if now is not None else time.time())


def forget_attempts(client: str) -> None:
    """A correct password clears the count: the owner is not punished for typos."""
    _ATTEMPTS.pop(client, None)


def reset_attempts() -> None:
    _ATTEMPTS.clear()
