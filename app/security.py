"""Authentication (bcrypt + JWT in httpOnly cookie or Bearer header), CSRF double-submit,
and lightweight in-process sliding-window rate limiting."""
from __future__ import annotations

import logging
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from fastapi import HTTPException, Request, Response, status

from .config import get_settings

SESSION_COOKIE = "pd_session"
CSRF_COOKIE = "pd_csrf"
CSRF_HEADER = "x-csrf-token"

_INSECURE_JWT_SECRETS = {
    "",
    "dev-only-insecure-secret-change-me",
    "replace-with-a-long-random-secret",
    "change-me",
    "changeme",
    "secret",
}
_sec_log = logging.getLogger("practice_desk.security")


def validate_security_config() -> None:
    """Refuse startup in production (COOKIE_SECURE=true) if JWT_SECRET is insecure/default.
    In local dev/tests (COOKIE_SECURE=false), emit a clear warning instead."""
    s = get_settings()
    secret = (s.jwt_secret or "").strip()
    is_weak = secret.lower() in _INSECURE_JWT_SECRETS or len(secret) < 16
    if not is_weak:
        return
    if s.cookie_secure:
        raise RuntimeError(
            "Refusing to start with an insecure or default JWT_SECRET while COOKIE_SECURE=true. "
            "Set a strong random JWT_SECRET (>= 16 characters) in the environment."
        )
    _sec_log.warning(
        "insecure_jwt_secret_detected cookie_secure=false — set a strong random JWT_SECRET before deploying"
    )


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except Exception:
        return False


def create_access_token(user_id: str, firm_id: str, role: str) -> str:
    s = get_settings()
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "firm_id": firm_id,
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=s.session_hours)).timestamp()),
    }
    return jwt.encode(payload, s.jwt_secret, algorithm="HS256")


def decode_access_token(token: str) -> dict:
    s = get_settings()
    try:
        return jwt.decode(token, s.jwt_secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired session")


def set_session_cookies(response: Response, token: str) -> str:
    s = get_settings()
    csrf = secrets.token_urlsafe(24)
    max_age = s.session_hours * 3600
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=s.cookie_secure,
        max_age=max_age,
        path="/",
    )
    response.set_cookie(
        CSRF_COOKIE,
        csrf,
        httponly=False,
        samesite="lax",
        secure=s.cookie_secure,
        max_age=max_age,
        path="/",
    )
    return csrf


def clear_session_cookies(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")


def extract_token_and_check_csrf(request: Request) -> str:
    """Accept Bearer header (API clients, eval scripts) OR httpOnly cookie (browser SPA, <img>).
    Enforce double-submit CSRF token on mutating cookie-authenticated requests."""
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()

    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")

    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        cookie_csrf = request.cookies.get(CSRF_COOKIE)
        header_csrf = request.headers.get(CSRF_HEADER)
        if not cookie_csrf or not header_csrf or not secrets.compare_digest(cookie_csrf, header_csrf):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF token missing or invalid")
    return token


class RateLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self.enabled = True

    def check(self, bucket: str, limit: int, window_s: int = 60) -> None:
        if not self.enabled:
            return
        now = time.monotonic()
        with self._lock:
            q = self._hits[bucket]
            while q and now - q[0] > window_s:
                q.popleft()
            if len(q) >= limit:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded; retry shortly",
                )
            q.append(now)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


rate_limiter = RateLimiter()
