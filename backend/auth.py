"""
auth.py — Hardened user authentication & authorization for Buyera AI.

Design
------
- Users stored in MongoDB `users` collection
- Passwords hashed with bcrypt (no plaintext ever stored)
- Login returns an HMAC-SHA256 signed token: base64url(user_id:timestamp:hmac)
- Token is passed via `X-User-Token` header on protected requests
- Production requires a strong `TOKEN_SECRET` environment variable
- FastAPI dependencies:
    - `get_current_user`: requires valid authenticated user
    - `require_admin`: requires authenticated user with role == "admin"
    - `get_optional_user`: returns user dict or None
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import bcrypt
from fastapi import Depends, Header, HTTPException, status

logger = logging.getLogger(__name__)

TOKEN_DAYS = max(1, min(int(os.getenv("TOKEN_DAYS", "7")), 90))
_INSECURE_PLACEHOLDERS = {
    "",
    "buyera-default-secret-change-me",
    "replace-with-a-long-random-secret",
    "changeme",
    "secret",
}
_EPHEMERAL_DEV_SECRET: bytes | None = None


def _is_production() -> bool:
    env = os.getenv("APP_ENV", os.getenv("ENV", os.getenv("ENVIRONMENT", ""))).strip().lower()
    if env in ("prod", "production"):
        return True
    # Treat managed deployment runtimes as production unless explicitly overridden
    if os.getenv("VERCEL") == "1" or os.getenv("RENDER") == "true":
        return True
    return False


def get_signing_secret() -> bytes:
    """Return the HMAC signing secret.

    In production, fails closed with RuntimeError if TOKEN_SECRET is missing or weak.
    In local dev/testing, generates an ephemeral per-process secret (never hardcoded).
    """
    global _EPHEMERAL_DEV_SECRET
    raw = os.getenv("TOKEN_SECRET", "").strip()
    if raw and raw.lower() not in _INSECURE_PLACEHOLDERS and len(raw) >= 16:
        return raw.encode("utf-8")

    if _is_production():
        raise RuntimeError(
            "TOKEN_SECRET must be set to a random string of at least 16 characters in production."
        )

    if _EPHEMERAL_DEV_SECRET is None:
        logger.warning(
            "TOKEN_SECRET not configured (or too weak); using ephemeral dev secret for this process."
        )
        _EPHEMERAL_DEV_SECRET = secrets.token_bytes(32)
    return _EPHEMERAL_DEV_SECRET


# ---------------------------------------------------------------------------
# Lazy import of users_collection to avoid circular imports
# ---------------------------------------------------------------------------

def _users_col():
    try:
        from .database import users_collection
    except ImportError:
        from database import users_collection
    if users_collection is None:
        raise RuntimeError("Database is not configured (MONGO_URI missing).")
    return users_collection


# ---------------------------------------------------------------------------
# Password helpers
# ---------------------------------------------------------------------------

def validate_password_strength(password: str) -> None:
    """Raise ValueError if password does not meet minimum strength requirements."""
    if not password or len(password) < 8:
        raise ValueError("Password must be at least 8 characters long")
    if len(password) > 128:
        raise ValueError("Password must be at most 128 characters long")
    if not re.search(r"[A-Za-z]", password):
        raise ValueError("Password must contain at least one letter")
    if not re.search(r"\d", password):
        raise ValueError("Password must contain at least one number")


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        if not plain or not hashed:
            return False
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Token helpers
# ---------------------------------------------------------------------------

def _sign(user_id: str, ts: str) -> str:
    msg = f"{user_id}:{ts}".encode("utf-8")
    return hmac.new(get_signing_secret(), msg, hashlib.sha256).hexdigest()


def create_token(user_id: str) -> str:
    """Return a URL-safe HMAC-signed token string."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    sig = _sign(user_id, ts)
    raw = f"{user_id}:{ts}:{sig}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def decode_token(token: str) -> Optional[str]:
    """Validate token and return user_id, or None if invalid/expired."""
    if not token or not isinstance(token, str):
        return None
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        # Reject non-canonical trailing bytes (e.g., extra chars after '=' padding)
        if base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii") != token:
            return None
        parts = raw.split(":")
        if len(parts) != 3:
            return None
        user_id, ts, sig = parts
        if not user_id or not re.fullmatch(r"[A-Za-z0-9_\-]{6,64}", user_id):
            return None
        expected = _sign(user_id, ts)
        if not hmac.compare_digest(sig, expected):
            return None
        created = datetime.strptime(ts, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        # Reject tokens from far in the future or past expiry
        if created > now + timedelta(minutes=5):
            return None
        if now - created > timedelta(days=TOKEN_DAYS):
            return None
        return user_id
    except Exception:
        return None


# ---------------------------------------------------------------------------
# User CRUD
# ---------------------------------------------------------------------------

_USERNAME_RE = re.compile(r"^[a-z0-9._\-]{3,40}$")


def register_user(username: str, password: str, email: str = "") -> dict:
    """Create a new standard user (never admin). Returns user doc without password."""
    col = _users_col()
    username = (username or "").strip().lower()
    if not _USERNAME_RE.match(username):
        raise ValueError(
            "Username must be 3-40 characters and contain only letters, numbers, '.', '_', or '-'"
        )
    validate_password_strength(password)

    email_clean = (email or "").strip().lower()
    if email_clean and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email_clean):
        raise ValueError("Invalid email address format")

    if col.find_one({"username": username}):
        raise ValueError(f"Username '{username}' already exists")

    user_id = uuid.uuid4().hex
    doc = {
        "user_id": user_id,
        "username": username,
        "email": email_clean,
        "password": hash_password(password),
        "created_at": datetime.now(timezone.utc),
        "role": "user",  # Never allow public registration to assign admin
    }
    col.insert_one(doc)
    logger.info("New user registered: %s (%s)", username, user_id)
    return {"user_id": user_id, "username": username, "email": email_clean, "role": "user"}


def login_user(username: str, password: str) -> dict:
    """Validate credentials. Returns {user_id, username, token, role} or raises ValueError."""
    col = _users_col()
    username = (username or "").strip().lower()
    user = col.find_one({"username": username})

    if not user or not verify_password(password, user.get("password", "")):
        raise ValueError("Invalid username or password")

    token = create_token(user["user_id"])
    return {
        "user_id": user["user_id"],
        "username": user["username"],
        "token": token,
        "role": user.get("role", "user"),
    }


def get_user_by_id(user_id: str) -> Optional[dict]:
    col = _users_col()
    user = col.find_one({"user_id": user_id}, {"_id": 0, "password": 0})
    return user


# ---------------------------------------------------------------------------
# FastAPI dependencies
# ---------------------------------------------------------------------------

def get_current_user(x_user_token: str = Header(default="")) -> dict:
    """Validate X-User-Token header. Returns sanitized user dict or raises 401."""
    if not x_user_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="X-User-Token header missing",
        )
    user_id = decode_token(x_user_token)
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token. Please log in again.",
        )
    user = get_user_by_id(user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )
    # Defensive strip even if projection changes later
    user.pop("password", None)
    return user


def require_admin(user: dict = Depends(get_current_user)) -> dict:
    """Require an authenticated user with role == 'admin'."""
    if user.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator privileges required",
        )
    return user


def get_optional_user(x_user_token: str = Header(default="")) -> Optional[dict]:
    """Same as get_current_user but returns None instead of raising 401."""
    if not x_user_token:
        return None
    user_id = decode_token(x_user_token)
    if not user_id:
        return None
    user = get_user_by_id(user_id)
    if user:
        user.pop("password", None)
    return user
