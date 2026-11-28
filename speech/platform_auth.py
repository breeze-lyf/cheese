"""Owner session check & per-user owner_key resolution."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import time
from urllib.parse import urlparse

ALLOWED_ORIGINS = [
    o.strip().rstrip("/")
    for o in os.environ.get("ALLOWED_ORIGINS", "http://localhost:8080,http://127.0.0.1:8080").split(",")
    if o.strip()
]
PLATFORM_AUTH_URL = os.environ.get("PLATFORM_AUTH_URL", "http://127.0.0.1:3300/api/auth/check")
PLATFORM_AUTH_ME_URL = os.environ.get("PLATFORM_AUTH_ME_URL", "http://127.0.0.1:3300/api/platform-auth/me")
PLATFORM_AUTH_HOST = os.environ.get("PLATFORM_AUTH_HOST", "localhost")

_cache: dict[str, tuple[bool, float]] = {}
_owner_cache: dict[str, tuple[str | None, float]] = {}
_CACHE_TTL = 20.0


def origin_ok(origin: str | None) -> bool:
    if not origin:
        return True
    return origin.rstrip("/") in ALLOWED_ORIGINS


def _digest(cookie: str) -> str:
    return hashlib.sha256(cookie.encode("utf-8", "replace")).hexdigest()


def platform_cookie_ok(cookie: str | None) -> bool:
    if not cookie or len(cookie) < 8:
        return False
    key = _digest(cookie)
    now = time.time()
    hit = _cache.get(key)
    if hit and hit[1] > now:
        return hit[0]
    parsed = urlparse(PLATFORM_AUTH_URL)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/api/auth/check"
    ok = False
    try:
        conn = http.client.HTTPConnection(host, port, timeout=3)
        conn.request(
            "GET", path,
            headers={
                "Host": PLATFORM_AUTH_HOST,
                "Cookie": cookie,
                "X-Forwarded-Proto": "https",
                "Accept": "application/json",
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        ok = 200 <= resp.status < 300
        resp.read()
        conn.close()
    except Exception:
        ok = False
    _cache[key] = (ok, now + _CACHE_TTL)
    if len(_cache) > 256:
        for k in [k for k, v in _cache.items() if v[1] <= now]:
            _cache.pop(k, None)
    return ok


def _fetch_username(cookie: str) -> str | None:
    parsed = urlparse(PLATFORM_AUTH_ME_URL)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/api/platform-auth/me"
    try:
        conn = http.client.HTTPConnection(host, port, timeout=3)
        conn.request(
            "GET", path,
            headers={
                "Host": PLATFORM_AUTH_HOST,
                "Cookie": cookie,
                "X-Forwarded-Proto": "https",
                "Accept": "application/json",
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        if not (200 <= resp.status < 300):
            return None
        data = json.loads(raw.decode("utf-8", "replace"))
        if not isinstance(data, dict):
            return None
        u = data.get("user") if isinstance(data.get("user"), dict) else data
        name = u.get("username") or u.get("id") or u.get("userId")
        name = str(name or "").strip()
        return name or None
    except Exception:
        return None


def owner_key(*, cookie: str | None = None, token_ok: bool = False) -> str | None:
    """Stable hashed owner key matching live-assist backend isolation."""
    if cookie and len(cookie) >= 8:
        now = time.time()
        ck = _digest(cookie)
        hit = _owner_cache.get(ck)
        if hit and hit[1] > now:
            return hit[0]
        username = _fetch_username(cookie)
        if username:
            key = "user:" + hashlib.sha256(("platform:" + username).encode()).hexdigest()[:24]
        elif platform_cookie_ok(cookie):
            key = "sess:" + ck[:24]
        else:
            key = None
        _owner_cache[ck] = (key, now + _CACHE_TTL)
        return key
    if token_ok:
        tok = os.environ.get("SPEECH_TOKEN") or os.environ.get("ACCESS_TOKEN") or ""
        if len(tok) >= 8:
            return "token:" + hashlib.sha256(("token:" + tok).encode()).hexdigest()[:24]
    return None
