"""Password hashing, session tokens, role checks and rate limiting (standard library only).

  passwords   PBKDF2 with a random salt; compared in constant time; never stored or logged as text
  sessions    a random token is given to the browser; the database keeps only its SHA-256 hash and an expiry
  roles       customer < rep < admin; require_role() is called on the server in every protected endpoint
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass

from app.db import Database
from app.errors import AuthenticationError, AuthorizationError


@dataclass
class User:
    id: int
    email: str
    name: str
    role: str


def hash_password(password: str, iters: int = 120_000) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iters)
    return f"pbkdf2${iters}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iters, salt, digest = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(dk.hex(), digest)
    except (ValueError, TypeError):
        return False


def _th(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def login(db: Database, email: str, password: str, hours: int = 12) -> tuple[str, User]:
    row = db.one("SELECT * FROM users WHERE email=?", (email.strip().lower(),))
    if not row or not verify_password(password, row["password_hash"]):
        raise AuthenticationError("invalid email or password")
    token = secrets.token_urlsafe(32)
    db.execute("INSERT INTO sessions(token_hash,user_id,expires_at) VALUES(?,?,?)",
               (_th(token), row["id"], time.time() + hours * 3600))
    return token, User(row["id"], row["email"], row["name"], row["role"])


def authenticate(db: Database, token: str | None) -> User:
    if not token:
        raise AuthenticationError("missing token")
    row = db.one("SELECT u.*, s.expires_at FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?",
                 (_th(token),))
    if not row or row["expires_at"] < time.time():
        raise AuthenticationError("invalid or expired token")
    return User(row["id"], row["email"], row["name"], row["role"])


def logout(db: Database, token: str | None) -> None:
    if token:
        db.execute("DELETE FROM sessions WHERE token_hash=? OR expires_at<?", (_th(token), time.time()))


def rotate_default_passwords(db: Database, default: str, new: str, iters: int) -> int:
    """Production start-up: accounts seeded earlier with the published demo password get the configured one."""
    n = 0
    for u in db.query("SELECT id,password_hash FROM users"):
        if verify_password(default, u["password_hash"]):
            db.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new, iters), u["id"]))
            db.execute("DELETE FROM sessions WHERE user_id=?", (u["id"],))
            n += 1
    return n


class RateLimiter:
    """Sliding-window counter, in process. Run one worker, or put a shared limiter in front."""

    def __init__(self):
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def count(self, key: str, window_s: float) -> int:
        with self._lock:
            return len(self._prune(key, window_s))

    def hit(self, key: str, limit: int, window_s: float) -> bool:
        with self._lock:
            if len(self._hits) > 10_000:
                self._hits = {k: v for k, v in self._hits.items() if v and v[-1] > time.time() - 3600}
            q = self._prune(key, window_s)
            if len(q) >= limit:
                return False
            q.append(time.time())
            return True

    def _prune(self, key: str, window_s: float) -> deque:
        q = self._hits.setdefault(key, deque())
        while q and q[0] < time.time() - window_s:
            q.popleft()
        return q


def require_role(user: User, *roles: str) -> None:
    if user.role not in roles:
        raise AuthorizationError(f"role '{user.role}' may not perform this action")
