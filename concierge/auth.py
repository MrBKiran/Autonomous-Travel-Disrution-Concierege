"""Accounts and sessions. Passwords are scrypt-hashed; only token hashes are stored."""

import base64
import hashlib
import hmac
import secrets
import threading
import uuid
from datetime import datetime, timedelta
from typing import Optional

from pydantic import BaseModel

from .models import Member, Role, User, utcnow
from .store import Conflict

SESSION_LIFETIME = timedelta(hours=12)
MIN_PASSWORD = 10
MAX_FAILURES, FAILURE_WINDOW = 8, timedelta(minutes=15)


class AuthError(Exception):
    pass


class TooManyAttempts(AuthError):
    pass


class Session(BaseModel):
    user_id: str
    expires: datetime


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, maxmem=64 * 1024 * 1024)


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD:
        raise AuthError(f"Use at least {MIN_PASSWORD} characters")
    salt = secrets.token_bytes(16)
    return f"scrypt${base64.b64encode(salt).decode()}${base64.b64encode(_scrypt(password, salt)).decode()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, salt, digest = stored.split("$")
        return hmac.compare_digest(_scrypt(password, base64.b64decode(salt)), base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


class Accounts:
    def __init__(self, store):
        self.store = store
        self._failures: dict[str, list[datetime]] = {}
        self._lock = threading.Lock()
        self._decoy = hash_password(secrets.token_urlsafe(16))

    def create(self, email: str, password: str, role: Role = Role.MEMBER, member: Optional[Member] = None) -> User:
        email = email.strip().lower()
        if "@" not in email or len(email) > 254:
            raise AuthError("Enter a valid email address")
        user_id = member.id if member else f"user-{uuid.uuid4().hex[:12]}"
        user = User(id=user_id, email=email, role=role, password_hash=hash_password(password))
        try:
            self.store.add_user(user)
        except Conflict:
            raise AuthError("That email already has an account")
        if member:
            self.store.save_member(member)
        return user

    def login(self, email: str, password: str, source: str = "") -> tuple[str, User]:
        email = email.strip().lower()
        key, now = f"{email}|{source}", utcnow()
        with self._lock:
            if len(self._failures) > 10_000:  # forget old entries so guessing cannot fill memory
                self._failures = {k: v for k, v in self._failures.items() if now - v[-1] < FAILURE_WINDOW}
            recent = [t for t in self._failures.get(key, []) if now - t < FAILURE_WINDOW]
            if len(recent) >= MAX_FAILURES:
                raise TooManyAttempts("Too many attempts. Try again in 15 minutes.")
        user = self.store.user_by_email(email)
        # Hash even for unknown emails so response time does not reveal who has an account.
        if not check_password(password, user.password_hash if user else self._decoy) or not user:
            with self._lock:
                self._failures[key] = recent + [now]
            raise AuthError("Wrong email or password")
        with self._lock:
            self._failures.pop(key, None)
        token = secrets.token_urlsafe(32)
        self.store.put("session", self._hash(token), Session(user_id=user.id, expires=now + SESSION_LIFETIME), user.id)
        return token, user

    def user_for(self, token: str) -> Optional[User]:
        if not token:
            return None
        session = self.store.find("session", self._hash(token), Session)
        if not session or session.expires <= utcnow():
            return None
        return self.store.user(session.user_id)

    def logout(self, token: str) -> None:
        self.store.delete("session", self._hash(token))

    def change_password(self, user: User, old: str, new: str) -> None:
        if not check_password(old, user.password_hash):
            raise AuthError("Your current password is wrong")
        user.password_hash = hash_password(new)
        self.store.save_user(user)
        self.store.delete("session", owner=user.id)  # sign out everywhere

    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()
