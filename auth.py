import argparse
import base64
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import threading
import time
from collections import deque
from http.cookies import SimpleCookie
from typing import Any, Deque, Dict, Optional, Tuple

from env_config import load_env
import ai_cache

SESSION_COOKIE_NAME = "recall_session"
DEFAULT_SESSION_TTL_SEC = 7 * 24 * 3600
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_KEY_LEN = 32

_FALLBACK_SECRET = secrets.token_hex(32)


def _truthy(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


def hash_password(password: str, *, salt: Optional[bytes] = None) -> str:
    raw_salt = salt if salt is not None else secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=raw_salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_KEY_LEN,
    )
    salt_b64 = base64.urlsafe_b64encode(raw_salt).decode("ascii").rstrip("=")
    key_b64 = base64.urlsafe_b64encode(derived).decode("ascii").rstrip("=")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${key_b64}"


def _b64_decode_unpadded(value: str) -> bytes:
    pad = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + pad)


def verify_password(password: str, encoded_hash: str) -> bool:
    parts = (encoded_hash or "").split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = _b64_decode_unpadded(parts[4])
        expected = _b64_decode_unpadded(parts[5])
    except Exception:
        return False
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=len(expected),
    )
    return hmac.compare_digest(derived, expected)


def is_loopback_host(host: str) -> bool:
    cleaned = (host or "").strip().lower().strip("[]")
    if cleaned in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


class SlidingWindowRateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: Dict[str, Deque[float]] = {}

    def allow(self, key: str, limit: int, window_sec: float) -> Tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - window_sec
        with self._lock:
            dq = self._buckets.get(key)
            if dq is None:
                dq = deque()
                self._buckets[key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                retry_after = max(1, int(dq[0] + window_sec - now) + 1)
                return False, retry_after
            dq.append(now)
            if len(self._buckets) > 4096:
                stale = [k for k, v in self._buckets.items() if not v or v[-1] <= cutoff]
                for k in stale:
                    self._buckets.pop(k, None)
            return True, 0

    def reset(self, key: Optional[str] = None) -> None:
        with self._lock:
            if key is None:
                self._buckets.clear()
            else:
                self._buckets.pop(key, None)


class AuthManager:
    def __init__(self, env: Optional[Dict[str, str]] = None) -> None:
        load_env()
        src = env if env is not None else os.environ
        self.user = (src.get("RECALL_AUTH_USER") or "admin").strip() or "admin"
        self.password_hash = (src.get("RECALL_PASSWORD_HASH") or "").strip()
        self.plain_password = (src.get("RECALL_AUTH_PASSWORD") or "").strip()
        self.api_token = (src.get("RECALL_API_TOKEN") or "").strip()
        self.session_secret = ((src.get("RECALL_SESSION_SECRET") or "").strip() or _FALLBACK_SECRET).encode("utf-8")
        self.session_ttl_sec = max(300, int((src.get("RECALL_SESSION_TTL_SEC") or DEFAULT_SESSION_TTL_SEC)))
        self.force_require = _truthy(src.get("RECALL_REQUIRE_AUTH") or "")
        self.allow_unauthenticated = _truthy(src.get("RECALL_ALLOW_UNAUTHENTICATED") or "")
        self.cookie_secure_override = (src.get("RECALL_COOKIE_SECURE") or "").strip().lower()
        origins_raw = src.get("RECALL_ALLOWED_ORIGINS") or ""
        self.allowed_origins = {o.strip().rstrip("/") for o in origins_raw.split(",") if o.strip()}
        self._revoked: Dict[str, int] = {}
        self._lock = threading.Lock()
        self.rate_limiter = SlidingWindowRateLimiter()

    @property
    def has_credentials(self) -> bool:
        return bool(self.password_hash or self.plain_password or self.api_token)

    @property
    def auth_required(self) -> bool:
        return self.force_require or self.has_credentials

    def validate_bind_host(self, host: str) -> None:
        if not is_loopback_host(host) and not self.has_credentials and not self.allow_unauthenticated:
            raise RuntimeError(
                f"Refusing to bind non-loopback host '{host}' without auth configured. "
                "Set RECALL_PASSWORD_HASH (or RECALL_AUTH_PASSWORD / RECALL_API_TOKEN), "
                "or set RECALL_ALLOW_UNAUTHENTICATED=1 to override."
            )

    def check_password(self, username: str, password: str) -> bool:
        if not hmac.compare_digest((username or "").strip(), self.user):
            return False
        if self.password_hash:
            return verify_password(password or "", self.password_hash)
        if self.plain_password:
            return hmac.compare_digest(password or "", self.plain_password)
        return False

    def create_session(self, username: str) -> Tuple[str, Dict[str, Any]]:
        now = int(time.time())
        payload = {
            "u": username,
            "iat": now,
            "exp": now + self.session_ttl_sec,
            "jti": secrets.token_hex(12),
            "csrf": secrets.token_urlsafe(24),
        }
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        sig = hmac.new(self.session_secret, body.encode("ascii"), hashlib.sha256).digest()
        sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
        return f"{body}.{sig_b64}", payload

    def verify_session(self, token: str) -> Optional[Dict[str, Any]]:
        if not token or "." not in token:
            return None
        body, sig_b64 = token.split(".", 1)
        expected = hmac.new(self.session_secret, body.encode("ascii"), hashlib.sha256).digest()
        expected_b64 = base64.urlsafe_b64encode(expected).decode("ascii").rstrip("=")
        if not hmac.compare_digest(sig_b64, expected_b64):
            return None
        try:
            payload = json.loads(_b64_decode_unpadded(body).decode("utf-8"))
        except Exception:
            return None
        now = int(time.time())
        if not isinstance(payload, dict) or int(payload.get("exp", 0)) <= now:
            return None
        jti = str(payload.get("jti", ""))
        with self._lock:
            self._prune_revoked(now)
            if jti in self._revoked:
                return None
        try:
            if ai_cache.is_jti_revoked(jti):
                return None
        except Exception:
            pass
        return payload

    def revoke_session(self, token: str) -> None:
        payload = self.verify_session(token)
        if not payload:
            return
        jti = str(payload.get("jti", ""))
        exp = int(payload.get("exp", 0))
        with self._lock:
            self._revoked[jti] = exp
        try:
            ai_cache.revoke_jti(jti, exp)
        except Exception:
            pass

    def _prune_revoked(self, now: int) -> None:
        expired = [k for k, exp in self._revoked.items() if exp <= now]
        for k in expired:
            self._revoked.pop(k, None)

    def extract_session_cookie(self, cookie_header: str) -> str:
        if not cookie_header:
            return ""
        jar = SimpleCookie()
        try:
            jar.load(cookie_header)
        except Exception:
            return ""
        morsel = jar.get(SESSION_COOKIE_NAME)
        return morsel.value if morsel else ""

    def authenticate_headers(self, headers: Any) -> Dict[str, Any]:
        if not self.auth_required:
            return {"authenticated": True, "auth_required": False, "method": "none", "user": None, "csrf_token": None}

        auth_header = (headers.get("Authorization") or "").strip()
        bearer = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
        api_key = (headers.get("X-API-Key") or "").strip()
        candidate_token = bearer or api_key
        if self.api_token and candidate_token and hmac.compare_digest(candidate_token, self.api_token):
            return {"authenticated": True, "auth_required": True, "method": "token", "user": "api-token", "csrf_token": None}

        cookie_token = self.extract_session_cookie(headers.get("Cookie") or "")
        session = self.verify_session(cookie_token)
        if session:
            return {
                "authenticated": True,
                "auth_required": True,
                "method": "cookie",
                "user": session.get("u"),
                "csrf_token": session.get("csrf"),
                "session": session,
                "token": cookie_token,
            }
        return {"authenticated": False, "auth_required": True, "method": None, "user": None, "csrf_token": None}

    def is_cookie_secure(self, headers: Any) -> bool:
        if self.cookie_secure_override in ("1", "true", "yes", "on"):
            return True
        if self.cookie_secure_override in ("0", "false", "no", "off"):
            return False
        proto = (headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        return proto == "https"

    def build_session_cookie(self, token: str, *, secure: bool, clear: bool = False) -> str:
        max_age = 0 if clear else self.session_ttl_sec
        val = "" if clear else token
        parts = [f"{SESSION_COOKIE_NAME}={val}", "Path=/", "HttpOnly", "SameSite=Lax", f"Max-Age={max_age}"]
        if secure:
            parts.append("Secure")
        return "; ".join(parts)

    def check_csrf(self, auth_info: Dict[str, Any], headers: Any) -> bool:
        if auth_info.get("method") != "cookie":
            return True
        expected = str(auth_info.get("csrf_token") or "")
        supplied = (headers.get("X-CSRF-Token") or "").strip()
        if not expected or not supplied or not hmac.compare_digest(supplied, expected):
            return False
        return self.check_origin(headers)

    def check_origin(self, headers: Any) -> bool:
        origin = (headers.get("Origin") or "").strip().rstrip("/")
        if not origin:
            return True
        if origin in self.allowed_origins:
            return True
        host = (headers.get("Host") or "").strip()
        if not host:
            return False
        return origin in (f"http://{host}", f"https://{host}")


def _cli() -> None:
    parser = argparse.ArgumentParser(description="Recall auth helper")
    parser.add_argument("--hash-password", action="store_true", help="Generate a scrypt password hash for RECALL_PASSWORD_HASH")
    parser.add_argument("--password", default="", help="Password to hash (prompts securely if omitted)")
    args = parser.parse_args()
    if args.hash_password:
        pw = args.password or getpass.getpass("Password: ")
        if not pw:
            raise SystemExit("Password cannot be empty.")
        print(hash_password(pw))
    else:
        parser.print_help()


if __name__ == "__main__":
    _cli()
