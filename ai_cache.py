import base64
import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

ROOT_DIR = Path(__file__).resolve().parent
CACHE_DIR = ROOT_DIR / "cache"
CACHE_DB = CACHE_DIR / "ai_cache.db"
TTS_CACHE_DIR = CACHE_DIR / "tts"

DEFAULT_MAX_BYTES = int(os.environ.get("RECALL_CACHE_MAX_MB", "250")) * 1024 * 1024
DEFAULT_IDEMPOTENCY_TTL_SEC = 7 * 24 * 3600

_LOCK = threading.RLock()
_CONN: Optional[sqlite3.Connection] = None
_CONN_PATH: Optional[str] = None


def _now() -> float:
    return time.time()


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data or b"").hexdigest()


def make_cache_key(endpoint: str, model: str, content_hash: str, params: Optional[Dict[str, Any]] = None) -> str:
    payload = {
        "endpoint": endpoint,
        "model": model,
        "content_sha256": content_hash,
        "params": params or {},
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def close_connection() -> None:
    global _CONN, _CONN_PATH
    with _LOCK:
        if _CONN is not None:
            try:
                _CONN.close()
            except sqlite3.Error:
                pass
            _CONN = None
            _CONN_PATH = None


def _connect() -> sqlite3.Connection:
    global _CONN, _CONN_PATH
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    TTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    target = str(CACHE_DB.resolve())
    if _CONN is not None and _CONN_PATH == target:
        return _CONN
    if _CONN is not None:
        try:
            _CONN.close()
        except sqlite3.Error:
            pass
    conn = sqlite3.connect(target, timeout=10.0, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ai_entries (
            cache_key TEXT PRIMARY KEY,
            endpoint TEXT NOT NULL,
            model TEXT NOT NULL,
            payload_json TEXT,
            blob_path TEXT,
            size_bytes INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            last_accessed REAL NOT NULL,
            hit_count INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS idempotency_keys (
            idem_key TEXT PRIMARY KEY,
            endpoint TEXT NOT NULL,
            status_code INTEGER NOT NULL,
            response_json TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS revoked_sessions (
            jti TEXT PRIMARY KEY,
            expires_at INTEGER NOT NULL
        )
        """
    )
    conn.commit()
    _CONN = conn
    _CONN_PATH = target
    return conn


def _unlink_safe(path_str: Optional[str]) -> None:
    if not path_str:
        return
    try:
        p = Path(path_str)
        if p.exists() and p.resolve().is_relative_to(TTS_CACHE_DIR.resolve()):
            p.unlink()
    except OSError:
        pass


def get_json(cache_key: str) -> Optional[Dict[str, Any]]:
    now = _now()
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT payload_json, expires_at, blob_path FROM ai_entries WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            payload_json, expires_at, blob_path = row
            if expires_at <= now:
                conn.execute("DELETE FROM ai_entries WHERE cache_key = ?", (cache_key,))
                conn.commit()
                _unlink_safe(blob_path)
                return None
            conn.execute(
                "UPDATE ai_entries SET last_accessed = ?, hit_count = hit_count + 1 WHERE cache_key = ?",
                (now, cache_key),
            )
            conn.commit()
            return json.loads(payload_json) if payload_json else None
        except Exception:
            return None


def set_json(
    cache_key: str,
    endpoint: str,
    model: str,
    payload: Dict[str, Any],
    *,
    ttl_sec: float = 30 * 24 * 3600,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> None:
    now = _now()
    serialized = json.dumps(payload, ensure_ascii=False)
    size = len(serialized.encode("utf-8"))
    with _LOCK:
        conn = _connect()
        conn.execute(
            """
            INSERT INTO ai_entries (cache_key, endpoint, model, payload_json, blob_path, size_bytes, created_at, expires_at, last_accessed, hit_count)
            VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, 0)
            ON CONFLICT(cache_key) DO UPDATE SET
                payload_json = excluded.payload_json,
                size_bytes = excluded.size_bytes,
                created_at = excluded.created_at,
                expires_at = excluded.expires_at,
                last_accessed = excluded.last_accessed
            """,
            (cache_key, endpoint, model, serialized, size, now, now + ttl_sec, now),
        )
        _evict_if_needed(conn, now, max_bytes)
        conn.commit()


def get_tts(cache_key: str) -> Optional[Dict[str, Any]]:
    now = _now()
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT payload_json, blob_path, expires_at FROM ai_entries WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            meta_json, blob_path, expires_at = row
            if expires_at <= now or not blob_path or not Path(blob_path).is_file():
                conn.execute("DELETE FROM ai_entries WHERE cache_key = ?", (cache_key,))
                conn.commit()
                _unlink_safe(blob_path)
                return None
            audio_bytes = Path(blob_path).read_bytes()
            meta = json.loads(meta_json) if meta_json else {}
            meta["audio_base64"] = base64.b64encode(audio_bytes).decode("ascii")
            conn.execute(
                "UPDATE ai_entries SET last_accessed = ?, hit_count = hit_count + 1 WHERE cache_key = ?",
                (now, cache_key),
            )
            conn.commit()
            return meta
        except Exception:
            return None


def set_tts(
    cache_key: str,
    model: str,
    result: Dict[str, Any],
    *,
    ttl_sec: float = 30 * 24 * 3600,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> None:
    audio_b64 = str(result.get("audio_base64") or "")
    if not audio_b64:
        return
    try:
        audio_bytes = base64.b64decode(audio_b64)
    except Exception:
        return
    meta = {k: v for k, v in result.items() if k != "audio_base64"}
    meta_json = json.dumps(meta, ensure_ascii=False)
    now = _now()
    with _LOCK:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        TTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        wav_path = TTS_CACHE_DIR / f"{cache_key}.wav"
        tmp_path = wav_path.with_suffix(".tmp")
        tmp_path.write_bytes(audio_bytes)
        os.replace(tmp_path, wav_path)
        size = len(audio_bytes) + len(meta_json.encode("utf-8"))
        conn = _connect()
        conn.execute(
            """
            INSERT INTO ai_entries (cache_key, endpoint, model, payload_json, blob_path, size_bytes, created_at, expires_at, last_accessed, hit_count)
            VALUES (?, 'tts', ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(cache_key) DO UPDATE SET
                payload_json = excluded.payload_json,
                blob_path = excluded.blob_path,
                size_bytes = excluded.size_bytes,
                created_at = excluded.created_at,
                expires_at = excluded.expires_at,
                last_accessed = excluded.last_accessed
            """,
            (cache_key, model, meta_json, str(wav_path), size, now, now + ttl_sec, now),
        )
        _evict_if_needed(conn, now, max_bytes)
        conn.commit()


def _evict_if_needed(conn: sqlite3.Connection, now: float, max_bytes: int) -> None:
    expired = conn.execute("SELECT cache_key, blob_path FROM ai_entries WHERE expires_at <= ?", (now,)).fetchall()
    for key, blob_path in expired:
        conn.execute("DELETE FROM ai_entries WHERE cache_key = ?", (key,))
        _unlink_safe(blob_path)

    total = conn.execute("SELECT COALESCE(SUM(size_bytes), 0) FROM ai_entries").fetchone()[0]
    if total <= max_bytes:
        return
    rows = conn.execute("SELECT cache_key, blob_path, size_bytes FROM ai_entries ORDER BY last_accessed ASC").fetchall()
    for key, blob_path, size in rows:
        if total <= max_bytes:
            break
        conn.execute("DELETE FROM ai_entries WHERE cache_key = ?", (key,))
        _unlink_safe(blob_path)
        total -= size


def stats() -> Dict[str, Any]:
    with _LOCK:
        conn = _connect()
        count, total_bytes, total_hits = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(size_bytes), 0), COALESCE(SUM(hit_count), 0) FROM ai_entries"
        ).fetchone()
        by_endpoint = [
            {"endpoint": ep, "entries": cnt, "bytes": sz, "hits": hits}
            for ep, cnt, sz, hits in conn.execute(
                "SELECT endpoint, COUNT(*), COALESCE(SUM(size_bytes), 0), COALESCE(SUM(hit_count), 0) FROM ai_entries GROUP BY endpoint ORDER BY endpoint"
            ).fetchall()
        ]
        return {
            "entries": int(count),
            "totalBytes": int(total_bytes),
            "totalHits": int(total_hits),
            "maxBytes": DEFAULT_MAX_BYTES,
            "byEndpoint": by_endpoint,
        }


def clear_all() -> Dict[str, Any]:
    with _LOCK:
        conn = _connect()
        rows = conn.execute("SELECT blob_path FROM ai_entries WHERE blob_path IS NOT NULL").fetchall()
        count = conn.execute("SELECT COUNT(*) FROM ai_entries").fetchone()[0]
        conn.execute("DELETE FROM ai_entries")
        conn.commit()
        for (blob_path,) in rows:
            _unlink_safe(blob_path)
        return {"cleared": int(count)}


def get_idempotency(idem_key: str, endpoint: str) -> Optional[Dict[str, Any]]:
    clean = (idem_key or "").strip()
    if not clean:
        return None
    scoped = f"{endpoint}::{clean}"
    now = _now()
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT status_code, response_json, expires_at FROM idempotency_keys WHERE idem_key = ?",
                (scoped,),
            ).fetchone()
            if not row:
                return None
            status_code, response_json, expires_at = row
            if expires_at <= now:
                conn.execute("DELETE FROM idempotency_keys WHERE idem_key = ?", (scoped,))
                conn.commit()
                return None
            return {"status": int(status_code), "payload": json.loads(response_json)}
        except Exception:
            return None


def save_idempotency(
    idem_key: str,
    endpoint: str,
    status_code: int,
    payload: Any,
    *,
    ttl_sec: float = DEFAULT_IDEMPOTENCY_TTL_SEC,
) -> None:
    clean = (idem_key or "").strip()
    if not clean:
        return
    scoped = f"{endpoint}::{clean}"
    now = _now()
    serialized = json.dumps(payload, ensure_ascii=False)
    with _LOCK:
        conn = _connect()
        conn.execute("DELETE FROM idempotency_keys WHERE expires_at <= ?", (now,))
        conn.execute(
            """
            INSERT OR REPLACE INTO idempotency_keys (idem_key, endpoint, status_code, response_json, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (scoped, endpoint, int(status_code), serialized, now, now + ttl_sec),
        )
        conn.commit()


def revoke_jti(jti: str, expires_at: int) -> None:
    if not jti:
        return
    now = int(_now())
    with _LOCK:
        conn = _connect()
        conn.execute("DELETE FROM revoked_sessions WHERE expires_at <= ?", (now,))
        conn.execute(
            "INSERT OR REPLACE INTO revoked_sessions (jti, expires_at) VALUES (?, ?)",
            (jti, int(expires_at)),
        )
        conn.commit()


def is_jti_revoked(jti: str) -> bool:
    if not jti:
        return False
    now = int(_now())
    with _LOCK:
        conn = _connect()
        row = conn.execute(
            "SELECT expires_at FROM revoked_sessions WHERE jti = ?",
            (jti,),
        ).fetchone()
        if not row:
            return False
        if int(row[0]) <= now:
            conn.execute("DELETE FROM revoked_sessions WHERE jti = ?", (jti,))
            conn.commit()
            return False
        return True
