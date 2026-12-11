"""Password login for the operator UI when it is served beyond this machine (D-065, Railway).

The password itself is never stored: OPERATOR_PASSWORD_HASH holds an scrypt hash made by `dentrebair hash-password`.
A successful login sets a signed, expiring session cookie (HttpOnly, SameSite=Strict, Secure over HTTPS). Failed
attempts are limited per client and in total, so guessing is slow. Standard library only.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from collections import deque

SCHEME = "scrypt"
N, R, P = 2 ** 14, 8, 1            # about 16 MB and a few tens of ms per check
SESSION_COOKIE = "session"
SESSION_SECONDS = 12 * 3600
MAX_FAILS_PER_CLIENT = 5           # per window, per client address
MAX_FAILS_TOTAL = 30               # per window, all clients together (forwarded addresses can be forged)
WINDOW_SECONDS = 15 * 60


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hash_password(password: str) -> str:
    """'scrypt:16384:8:1:<salt>:<hash>' (no '$', so .env files and Railway variables keep it intact)."""
    if len(password) < 12:
        raise ValueError("use at least 12 characters")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=N, r=R, p=P, dklen=32)
    return f"{SCHEME}:{N}:{R}:{P}:{_b64(salt)}:{_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.strip().split(":")
        if scheme != SCHEME:
            return False
        got = hashlib.scrypt(password.encode(), salt=_unb64(salt), n=int(n), r=int(r), p=int(p), dklen=len(_unb64(digest)))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, _unb64(digest))


def make_session(secret: bytes, now: float | None = None) -> str:
    """'<expiry>.<nonce>.<signature>'."""
    body = f"{int((time.time() if now is None else now) + SESSION_SECONDS)}.{secrets.token_urlsafe(12)}"
    return f"{body}.{_b64(hmac.new(secret, body.encode(), hashlib.sha256).digest())}"


def session_valid(secret: bytes, value: str | None, now: float | None = None) -> bool:
    if not value or value.count(".") != 2:
        return False
    body, sig = value.rsplit(".", 1)
    want = _b64(hmac.new(secret, body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, want):
        return False
    try:
        return int(body.split(".", 1)[0]) > (time.time() if now is None else now)
    except ValueError:
        return False


def session_secret(configured: str, password_hash: str) -> bytes:
    """SESSION_SECRET when set; otherwise a random one, so sessions end when the app restarts. The password hash is
    mixed in, so changing the password signs everyone out."""
    base = configured.encode() if configured else secrets.token_bytes(32)
    return hashlib.sha256(base + b"|" + password_hash.encode()).digest()


class LoginLimiter:
    """Counts failed logins in a sliding window, per client and in total."""

    def __init__(self) -> None:
        self.fails: dict[str, deque[float]] = {}
        self.total: deque[float] = deque()

    def _trim(self, q: deque[float], now: float) -> deque[float]:
        while q and q[0] <= now - WINDOW_SECONDS:
            q.popleft()
        return q

    def blocked(self, client: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return (len(self._trim(self.fails.get(client, deque()), now)) >= MAX_FAILS_PER_CLIENT
                or len(self._trim(self.total, now)) >= MAX_FAILS_TOTAL)

    def failed(self, client: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self.fails.setdefault(client, deque()).append(now)
        self.total.append(now)

    def succeeded(self, client: str) -> None:
        self.fails.pop(client, None)
