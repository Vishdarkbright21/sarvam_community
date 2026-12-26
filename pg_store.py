import hashlib
import json
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from auth import hash_password, verify_password
from crypto_vault import decrypt_secret, encrypt_secret, mask_last4
from diff_utils import compute_line_diff
from env_config import load_env
from recall_store import ConflictError, DEFAULT_POMODORO_SETTINGS, NotFoundError, StoreError

SCHEMA_PATH = Path(__file__).resolve().parent / "db_schema.sql"
DEFAULT_SESSION_TTL_SEC = 7 * 24 * 3600
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class DuplicateEmailError(ConflictError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _slugify(raw: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    return cleaned[:64] or fallback


def _uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _word_stats(content: str) -> Tuple[int, int]:
    words = len(re.findall(r"\S+", content or ""))
    return words, max(1, (words + 199) // 200)


def _snippet_and_highlights(text: str, query: str, window: int = 160) -> Tuple[str, List[List[int]]]:
    src = re.sub(r"\s+", " ", (text or "").strip())
    if not src:
        return "", []
    terms = [t for t in re.split(r"\s+", (query or "").strip()) if len(t) >= 2]
    low = src.lower()
    first_idx = -1
    for term in terms:
        pos = low.find(term.lower())
        if pos != -1 and (first_idx == -1 or pos < first_idx):
            first_idx = pos
    if first_idx == -1:
        return src[:window], []
    start = max(0, first_idx - 40)
    end = min(len(src), start + window)
    snippet = src[start:end]
    if start > 0:
        snippet = "..." + snippet
    if end < len(src):
        snippet = snippet + "..."
    s_low = snippet.lower()
    raw_ranges: List[Tuple[int, int]] = []
    for term in terms:
        t_low = term.lower()
        cursor = 0
        while True:
            hit = s_low.find(t_low, cursor)
            if hit == -1:
                break
            raw_ranges.append((hit, hit + len(t_low)))
            cursor = hit + len(t_low)
    raw_ranges.sort()
    merged: List[List[int]] = []
    for rs, re_ in raw_ranges:
        if merged and rs <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], re_)
        else:
            merged.append([rs, re_])
    return snippet, merged


def _iso(val: Any) -> str:
    if isinstance(val, datetime):
        return val.isoformat()
    return str(val or "")


class PostgresRecallStore:
    def __init__(self, database_url: Optional[str] = None, *, init_schema: bool = True) -> None:
        load_env()
        dsn = (database_url or os.environ.get("DATABASE_URL") or "").strip()
        if not dsn:
            raise RuntimeError("DATABASE_URL is required for multi-user PostgreSQL mode.")
        self.pool = ConnectionPool(
            conninfo=dsn,
            min_size=1,
            max_size=int(os.environ.get("RECALL_DB_POOL_MAX", "10")),
            max_idle=120.0,
            max_lifetime=600.0,
            check=ConnectionPool.check_connection,
            kwargs={
                "row_factory": dict_row,
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 3,
            },
            open=True,
        )
        if init_schema:
            self.init_schema()

    def close(self) -> None:
        self.pool.close()

    def init_schema(self) -> None:
        sql = SCHEMA_PATH.read_text(encoding="utf-8")
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
            conn.commit()

    def ping(self) -> bool:
        try:
            with self.pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
            return True
        except Exception:
            return False

    # ---- Users & Auth ----

    def create_user(self, email: str, password: str, display_name: str = "") -> Dict[str, Any]:
        norm_email = (email or "").strip().lower()
        if not EMAIL_RE.match(norm_email) or len(norm_email) > 254:
            raise StoreError("Please enter a valid email address.")
        if len(password or "") < 8:
            raise StoreError("Password must be at least 8 characters.")
        if len(password or "") > 256:
            raise StoreError("Password is too long.")
        user_id = _uid("usr")
        pw_hash = hash_password(password)
        name = (display_name or norm_email.split("@")[0]).strip()[:80]
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM users WHERE email = %s", (norm_email,))
                if cur.fetchone():
                    raise DuplicateEmailError("An account with this email already exists.")
                cur.execute(
                    """
                    INSERT INTO users (id, email, display_name, password_hash)
                    VALUES (%s, %s, %s, %s)
                    RETURNING id, email, display_name, created_at
                    """,
                    (user_id, norm_email, name, pw_hash),
                )
                row = cur.fetchone()
            conn.commit()
        return {
            "id": row["id"],
            "email": row["email"],
            "displayName": row["display_name"],
            "createdAt": _iso(row["created_at"]),
        }

    def authenticate_user(self, email: str, password: str) -> Optional[Dict[str, Any]]:
        norm_email = (email or "").strip().lower()
        if not norm_email or not password:
            return None
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, email, display_name, password_hash, created_at FROM users WHERE email = %s",
                    (norm_email,),
                )
                row = cur.fetchone()
        if not row or not verify_password(password, row["password_hash"]):
            return None
        return {
            "id": row["id"],
            "email": row["email"],
            "displayName": row["display_name"],
            "createdAt": _iso(row["created_at"]),
        }

    def get_user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, email, display_name, created_at FROM users WHERE id = %s",
                    (user_id,),
                )
                row = cur.fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "email": row["email"],
            "displayName": row["display_name"],
            "createdAt": _iso(row["created_at"]),
        }

    def delete_user_account(self, user_id: str) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM users WHERE id = %s", (user_id,))
            conn.commit()

    def create_session(self, user_id: str, ttl_sec: int = DEFAULT_SESSION_TTL_SEC) -> Tuple[str, str, datetime]:
        raw_token = secrets.token_urlsafe(32)
        token_hash = _sha256_text(raw_token)
        csrf_token = secrets.token_hex(24)
        expires_at = _now() + timedelta(seconds=max(300, int(ttl_sec)))
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM sessions WHERE user_id = %s AND expires_at <= NOW()",
                    (user_id,),
                )
                cur.execute(
                    """
                    INSERT INTO sessions (id_hash, user_id, csrf_token, expires_at)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (token_hash, user_id, csrf_token, expires_at),
                )
            conn.commit()
        return raw_token, csrf_token, expires_at

    def get_session(self, raw_token: str) -> Optional[Dict[str, Any]]:
        if not raw_token:
            return None
        token_hash = _sha256_text(raw_token)
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT s.user_id, s.csrf_token, s.expires_at, u.email, u.display_name
                    FROM sessions s
                    JOIN users u ON u.id = s.user_id
                    WHERE s.id_hash = %s
                    """,
                    (token_hash,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                if row["expires_at"] <= _now():
                    cur.execute("DELETE FROM sessions WHERE id_hash = %s", (token_hash,))
                    conn.commit()
                    return None
        return {
            "user_id": row["user_id"],
            "email": row["email"],
            "displayName": row["display_name"],
            "csrf_token": row["csrf_token"],
            "expires_at": _iso(row["expires_at"]),
        }

    def delete_session(self, raw_token: str) -> None:
        if not raw_token:
            return
        token_hash = _sha256_text(raw_token)
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM sessions WHERE id_hash = %s", (token_hash,))
            conn.commit()

    # ---- Encrypted BYOK Keys ----

    def save_user_api_key(self, user_id: str, api_key: str) -> Dict[str, Any]:
        clean = (api_key or "").strip()
        if len(clean) < 10 or len(clean) > 256:
            raise StoreError("Please enter a valid Sarvam API key.")
        ciphertext, nonce, last4 = encrypt_secret(clean, user_id)
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_api_keys (user_id, provider, encrypted_key, nonce, key_last4, updated_at)
                    VALUES (%s, 'sarvam', %s, %s, %s, NOW())
                    ON CONFLICT (user_id) DO UPDATE SET
                      encrypted_key = EXCLUDED.encrypted_key,
                      nonce = EXCLUDED.nonce,
                      key_last4 = EXCLUDED.key_last4,
                      updated_at = NOW()
                    RETURNING key_last4, updated_at
                    """,
                    (user_id, ciphertext, nonce, last4),
                )
                row = cur.fetchone()
            conn.commit()
        return {
            "configured": True,
            "key_last4": row["key_last4"],
            "masked": mask_last4(row["key_last4"]),
            "updatedAt": _iso(row["updated_at"]),
        }

    def get_user_api_key_meta(self, user_id: str) -> Dict[str, Any]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT key_last4, updated_at FROM user_api_keys WHERE user_id = %s",
                    (user_id,),
                )
                row = cur.fetchone()
        if not row:
            return {"configured": False, "key_last4": "", "masked": "", "updatedAt": None}
        return {
            "configured": True,
            "key_last4": row["key_last4"],
            "masked": mask_last4(row["key_last4"]),
            "updatedAt": _iso(row["updated_at"]),
        }

    def get_decrypted_user_api_key(self, user_id: str) -> Optional[str]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT encrypted_key, nonce FROM user_api_keys WHERE user_id = %s",
                    (user_id,),
                )
                row = cur.fetchone()
        if not row:
            return None
        return decrypt_secret(row["encrypted_key"], row["nonce"], user_id)

    def delete_user_api_key(self, user_id: str) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM user_api_keys WHERE user_id = %s", (user_id,))
            conn.commit()

    # ---- Per-user API / MCP Tokens ----

    def create_api_token(self, user_id: str, label: str = "MCP Token") -> Dict[str, Any]:
        raw = f"rcl_{secrets.token_urlsafe(24)}"
        tid = _uid("tok")
        tok_hash = _sha256_text(raw)
        last4 = raw[-4:]
        clean_label = (label or "MCP Token").strip()[:60]
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO api_tokens (id, user_id, label, token_hash, token_last4)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING id, label, token_last4, created_at
                    """,
                    (tid, user_id, clean_label, tok_hash, last4),
                )
                row = cur.fetchone()
            conn.commit()
        return {
            "id": row["id"],
            "label": row["label"],
            "token": raw,
            "masked": mask_last4(row["token_last4"]),
            "createdAt": _iso(row["created_at"]),
        }

    def list_api_tokens(self, user_id: str) -> List[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, label, token_last4, created_at
                    FROM api_tokens
                    WHERE user_id = %s AND revoked_at IS NULL
                    ORDER BY created_at DESC
                    """,
                    (user_id,),
                )
                rows = cur.fetchall()
        return [
            {
                "id": r["id"],
                "label": r["label"],
                "masked": mask_last4(r["token_last4"]),
                "createdAt": _iso(r["created_at"]),
            }
            for r in rows
        ]

    def revoke_api_token(self, user_id: str, token_id: str) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE api_tokens SET revoked_at = NOW() WHERE user_id = %s AND id = %s",
                    (user_id, token_id),
                )
            conn.commit()

    def resolve_api_token(self, raw_token: str) -> Optional[Dict[str, Any]]:
        if not raw_token:
            return None
        tok_hash = _sha256_text(raw_token)
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT t.user_id, u.email, u.display_name
                    FROM api_tokens t
                    JOIN users u ON u.id = t.user_id
                    WHERE t.token_hash = %s AND t.revoked_at IS NULL
                    """,
                    (tok_hash,),
                )
                row = cur.fetchone()
        if not row:
            return None
        return {
            "user_id": row["user_id"],
            "email": row["email"],
            "displayName": row["display_name"],
        }

    # ---- Workspace / Chapters ----

    def _ensure_section(self, cur: Any, user_id: str, section_id: str, section_title: str) -> str:
        sid = _slugify(section_id or section_title or "general", "general")
        stitle = (section_title or sid.replace("-", " ").title()).strip()[:100]
        cur.execute(
            """
            INSERT INTO sections (user_id, id, title, sort_order)
            VALUES (%s, %s, %s, (SELECT COALESCE(MAX(sort_order), -1) + 1 FROM sections WHERE user_id = %s))
            ON CONFLICT (user_id, id) DO NOTHING
            """,
            (user_id, sid, stitle, user_id),
        )
        return sid

    def _format_proposal(self, row: Dict[str, Any], *, include_content: bool = True) -> Dict[str, Any]:
        diff = row.get("diff_json") or {}
        if isinstance(diff, str):
            try:
                diff = json.loads(diff)
            except Exception:
                diff = {}
        can_revert = row["status"] == "approved" and row.get("backup_content") is not None
        out: Dict[str, Any] = {
            "id": row["id"],
            "chapterId": row["chapter_id"],
            "sectionId": row["section_id"],
            "sectionTitle": row["section_title"],
            "title": row["title"],
            "kind": row["kind"],
            "source": row["source"],
            "summary": row["summary"],
            "rationale": row["rationale"],
            "status": row["status"],
            "base_sha256": row["base_sha256"],
            "merged_sha256": row["merged_sha256"],
            "diff": diff,
            "canRevert": can_revert,
            "hasConflict": False,
            "createdAt": _iso(row["created_at"]),
            "updatedAt": _iso(row["updated_at"]),
        }
        if include_content:
            out["originalContent"] = row["original_content"]
            out["proposedContent"] = row["proposed_content"]
        return out

    def get_book(self, user_id: str) -> Dict[str, Any]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, title FROM sections WHERE user_id = %s ORDER BY sort_order, title",
                    (user_id,),
                )
                sec_rows = cur.fetchall()
                cur.execute(
                    """
                    SELECT id, section_id, title, source_pages, detected_language, base_sha256,
                           word_count, read_minutes, created_at, updated_at
                    FROM chapters
                    WHERE user_id = %s
                    ORDER BY sort_order, created_at
                    """,
                    (user_id,),
                )
                ch_rows = cur.fetchall()
                cur.execute(
                    """
                    SELECT id, chapter_id, section_id, section_title, title, kind, source, summary,
                           rationale, status, base_sha256, merged_sha256, backup_content, diff_json,
                           created_at, updated_at
                    FROM proposals
                    WHERE user_id = %s
                    ORDER BY created_at DESC
                    """,
                    (user_id,),
                )
                pr_rows = cur.fetchall()
                cur.execute(
                    """
                    SELECT id, chapter_id, chapter_title, tag, pinned, text, created_at
                    FROM notes
                    WHERE user_id = %s
                    ORDER BY created_at ASC
                    """,
                    (user_id,),
                )
                note_rows = cur.fetchall()
                cur.execute(
                    """
                    SELECT id, chapter_id, title, questions_json, last_score, created_at
                    FROM quizzes
                    WHERE user_id = %s
                    ORDER BY created_at ASC
                    """,
                    (user_id,),
                )
                quiz_rows = cur.fetchall()
                cur.execute(
                    "SELECT settings_json FROM pomodoro_settings WHERE user_id = %s",
                    (user_id,),
                )
                p_set = cur.fetchone()
                cur.execute(
                    """
                    SELECT id, chapter_id, chapter_title, minutes, completed_at
                    FROM pomodoro_sessions
                    WHERE user_id = %s
                    ORDER BY completed_at ASC
                    """,
                    (user_id,),
                )
                p_rows = cur.fetchall()

        pending_by_ch: Dict[str, int] = {}
        for pr in pr_rows:
            if pr["status"] == "pending" and pr["chapter_id"]:
                pending_by_ch[pr["chapter_id"]] = pending_by_ch.get(pr["chapter_id"], 0) + 1

        sec_map: Dict[str, Dict[str, Any]] = {
            s["id"]: {"id": s["id"], "title": s["title"], "chapters": []} for s in sec_rows
        }
        for c in ch_rows:
            sid = c["section_id"]
            if sid not in sec_map:
                sec_map[sid] = {"id": sid, "title": sid.replace("-", " ").title(), "chapters": []}
            sec_map[sid]["chapters"].append({
                "id": c["id"],
                "sectionId": sid,
                "sectionTitle": sec_map[sid]["title"],
                "title": c["title"],
                "sourcePages": c["source_pages"],
                "detectedLanguage": c["detected_language"],
                "base_sha256": c["base_sha256"],
                "wordCount": c["word_count"],
                "readMinutes": c["read_minutes"],
                "pendingPrCount": pending_by_ch.get(c["id"], 0),
                "createdAt": _iso(c["created_at"]),
                "updatedAt": _iso(c["updated_at"]),
            })

        sections = [s for s in sec_map.values() if s["chapters"]]
        proposals = [self._format_proposal(p, include_content=False) for p in pr_rows]
        notes = [
            {
                "id": n["id"],
                "chapterId": n["chapter_id"],
                "chapterTitle": n["chapter_title"],
                "tag": n["tag"],
                "pinned": bool(n["pinned"]),
                "text": n["text"],
                "createdAt": _iso(n["created_at"]),
            }
            for n in note_rows
        ]
        quizzes = [
            {
                "id": q["id"],
                "chapterId": q["chapter_id"],
                "title": q["title"],
                "questions": q["questions_json"] or [],
                "lastScore": q["last_score"],
                "createdAt": _iso(q["created_at"]),
            }
            for q in quiz_rows
        ]
        pomodoro = {
            "settings": {**DEFAULT_POMODORO_SETTINGS, **((p_set or {}).get("settings_json") or {})},
            "sessions": [
                {
                    "id": s["id"],
                    "chapterId": s["chapter_id"],
                    "chapterTitle": s["chapter_title"],
                    "minutes": s["minutes"],
                    "completedAt": _iso(s["completed_at"]),
                }
                for s in p_rows
            ],
        }
        return {
            "sections": sections,
            "proposals": proposals,
            "notes": notes,
            "quizzes": quizzes,
            "pomodoro": pomodoro,
        }

    def list_chapters(self, user_id: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for sec in self.get_book(user_id)["sections"]:
            out.extend(sec["chapters"])
        return out

    def read_chapter(self, user_id: str, chapter_id: str) -> Dict[str, Any]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT c.id, c.section_id, COALESCE(s.title, c.section_id) AS section_title,
                           c.title, c.content, c.source_pages, c.detected_language,
                           c.base_sha256, c.word_count, c.read_minutes, c.created_at, c.updated_at
                    FROM chapters c
                    LEFT JOIN sections s ON s.user_id = c.user_id AND s.id = c.section_id
                    WHERE c.user_id = %s AND c.id = %s
                    """,
                    (user_id, chapter_id),
                )
                row = cur.fetchone()
        if not row:
            raise NotFoundError(f"Chapter not found: {chapter_id}")
        return {
            "id": row["id"],
            "sectionId": row["section_id"],
            "sectionTitle": row["section_title"],
            "title": row["title"],
            "content": row["content"],
            "sourcePages": row["source_pages"],
            "detectedLanguage": row["detected_language"],
            "base_sha256": row["base_sha256"],
            "wordCount": row["word_count"],
            "readMinutes": row["read_minutes"],
            "createdAt": _iso(row["created_at"]),
            "updatedAt": _iso(row["updated_at"]),
        }

    def create_chapter(
        self,
        user_id: str,
        title: str,
        content: str,
        *,
        section_id: str = "general",
        section_title: str = "General",
        source_pages: str = "Markdown",
    ) -> Dict[str, Any]:
        clean_title = (title or "Untitled Chapter").strip()[:200]
        clean_content = content or ""
        sha = _sha256_text(clean_content)
        words, mins = _word_stats(clean_content)
        cid = f"{_slugify(clean_title, 'chapter')}-{uuid.uuid4().hex[:6]}"
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                sid = self._ensure_section(cur, user_id, section_id, section_title)
                cur.execute(
                    """
                    INSERT INTO chapters (
                      user_id, id, section_id, title, content, source_pages,
                      base_sha256, word_count, read_minutes, sort_order
                    )
                    VALUES (
                      %s, %s, %s, %s, %s, %s, %s, %s, %s,
                      (SELECT COALESCE(MAX(sort_order), -1) + 1 FROM chapters WHERE user_id = %s AND section_id = %s)
                    )
                    """,
                    (user_id, cid, sid, clean_title, clean_content, source_pages, sha, words, mins, user_id, sid),
                )
            conn.commit()
        return self.read_chapter(user_id, cid)

    def create_chapters_bulk(
        self,
        user_id: str,
        items: List[Dict[str, Any]],
        *,
        section_id: str = "pdf-imports",
        section_title: str = "PDF Imports",
    ) -> List[Dict[str, Any]]:
        if not items:
            return []
        created_ids: List[str] = []
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                sid = self._ensure_section(cur, user_id, section_id, section_title)
                cur.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) + 1 AS next_order FROM chapters WHERE user_id = %s AND section_id = %s",
                    (user_id, sid),
                )
                order = int((cur.fetchone() or {}).get("next_order", 0))
                rows = []
                for idx, item in enumerate(items):
                    clean_title = (str(item.get("title") or "Untitled Chapter")).strip()[:200]
                    clean_content = str(item.get("content") or "")
                    source_pages = str(item.get("source_pages") or "Markdown")
                    sha = _sha256_text(clean_content)
                    words, mins = _word_stats(clean_content)
                    cid = f"{_slugify(clean_title, 'chapter')}-{uuid.uuid4().hex[:6]}"
                    created_ids.append(cid)
                    rows.append((user_id, cid, sid, clean_title, clean_content, source_pages, sha, words, mins, order + idx))
                cur.executemany(
                    """
                    INSERT INTO chapters (
                      user_id, id, section_id, title, content, source_pages,
                      base_sha256, word_count, read_minutes, sort_order
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    rows,
                )
                cur.execute(
                    """
                    SELECT c.id, c.section_id, COALESCE(s.title, c.section_id) AS section_title,
                           c.title, c.content, c.source_pages, c.detected_language,
                           c.base_sha256, c.word_count, c.read_minutes, c.created_at, c.updated_at
                    FROM chapters c
                    LEFT JOIN sections s ON s.user_id = c.user_id AND s.id = c.section_id
                    WHERE c.user_id = %s AND c.id = ANY(%s)
                    ORDER BY c.sort_order, c.created_at
                    """,
                    (user_id, created_ids),
                )
                fetched = cur.fetchall()
            conn.commit()
        return [
            {
                "id": row["id"],
                "sectionId": row["section_id"],
                "sectionTitle": row["section_title"],
                "title": row["title"],
                "content": row["content"],
                "sourcePages": row["source_pages"],
                "detectedLanguage": row["detected_language"],
                "base_sha256": row["base_sha256"],
                "wordCount": row["word_count"],
                "readMinutes": row["read_minutes"],
                "createdAt": _iso(row["created_at"]),
                "updatedAt": _iso(row["updated_at"]),
            }
            for row in fetched
        ]

    def update_chapter(
        self,
        user_id: str,
        chapter_id: str,
        *,
        title: Optional[str] = None,
        content: Optional[str] = None,
        base_sha256: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT title, content, base_sha256 FROM chapters WHERE user_id = %s AND id = %s FOR UPDATE",
                    (user_id, chapter_id),
                )
                row = cur.fetchone()
                if not row:
                    raise NotFoundError(f"Chapter not found: {chapter_id}")
                if base_sha256 and base_sha256 != row["base_sha256"]:
                    raise ConflictError("Chapter changed on disk since you opened it. Reload and retry.")
                new_title = (title if title is not None else row["title"]).strip()[:200] or "Untitled Chapter"
                new_content = content if content is not None else row["content"]
                sha = _sha256_text(new_content)
                words, mins = _word_stats(new_content)
                cur.execute(
                    """
                    UPDATE chapters
                    SET title = %s, content = %s, base_sha256 = %s, word_count = %s,
                        read_minutes = %s, updated_at = NOW()
                    WHERE user_id = %s AND id = %s
                    """,
                    (new_title, new_content, sha, words, mins, user_id, chapter_id),
                )
            conn.commit()
        return self.read_chapter(user_id, chapter_id)

    def set_chapter_language(self, user_id: str, chapter_id: str, language_label: str) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE chapters SET detected_language = %s, updated_at = NOW() WHERE user_id = %s AND id = %s",
                    ((language_label or "").strip()[:80], user_id, chapter_id),
                )
            conn.commit()

    def delete_chapter(self, user_id: str, chapter_id: str) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM chapters WHERE user_id = %s AND id = %s", (user_id, chapter_id))
                if cur.rowcount == 0:
                    raise NotFoundError(f"Chapter not found: {chapter_id}")
                cur.execute(
                    """
                    UPDATE proposals
                    SET backup_content = NULL,
                        status = CASE WHEN status = 'pending' THEN 'rejected' ELSE status END,
                        updated_at = NOW()
                    WHERE user_id = %s AND chapter_id = %s
                    """,
                    (user_id, chapter_id),
                )
            conn.commit()

    # ---- Pull Requests / Proposals ----

    def _insert_proposal(
        self,
        user_id: str,
        *,
        chapter_id: str,
        section_id: str,
        section_title: str,
        title: str,
        kind: str,
        source: str,
        summary: str,
        rationale: str,
        original_content: str,
        proposed_content: str,
        base_sha256: str,
    ) -> Dict[str, Any]:
        pid = _uid("pr")
        diff = compute_line_diff(original_content, proposed_content)
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO proposals (
                      user_id, id, chapter_id, section_id, section_title, title, kind, source,
                      summary, rationale, status, original_content, proposed_content, base_sha256, diff_json
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s, %s, %s)
                    RETURNING *
                    """,
                    (
                        user_id, pid, chapter_id, section_id, section_title, title, kind, source,
                        summary, rationale, original_content, proposed_content, base_sha256, Jsonb(diff),
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        return self._format_proposal(row, include_content=True)

    def propose_chapter_edit(
        self,
        user_id: str,
        chapter_id: str,
        proposed_content: str,
        summary: str,
        rationale: str = "",
        *,
        kind: str = "edit",
        source: str = "sarvam",
        base_sha256: Optional[str] = None,
    ) -> Dict[str, Any]:
        ch = self.read_chapter(user_id, chapter_id)
        if base_sha256 and base_sha256 != ch["base_sha256"]:
            raise ConflictError("Chapter changed since you started this proposal.")
        return self._insert_proposal(
            user_id,
            chapter_id=ch["id"],
            section_id=ch["sectionId"],
            section_title=ch["sectionTitle"],
            title=ch["title"],
            kind=kind,
            source=source,
            summary=summary,
            rationale=rationale,
            original_content=ch["content"],
            proposed_content=proposed_content,
            base_sha256=ch["base_sha256"],
        )

    def propose_new_chapter(
        self,
        user_id: str,
        title: str,
        content: str,
        *,
        section_id: str = "general",
        section_title: str = "General",
        summary: str = "",
        rationale: str = "",
        source: str = "pdf",
    ) -> Dict[str, Any]:
        clean_title = (title or "Untitled Chapter").strip()[:200]
        return self._insert_proposal(
            user_id,
            chapter_id="",
            section_id=_slugify(section_id, "general"),
            section_title=(section_title or "General").strip()[:100],
            title=clean_title,
            kind="new_chapter",
            source=source,
            summary=summary or f"Add chapter '{clean_title}'",
            rationale=rationale or "Proposed new chapter awaiting approval.",
            original_content="",
            proposed_content=content or "",
            base_sha256="",
        )

    def get_proposal(self, user_id: str, proposal_id: str) -> Dict[str, Any]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM proposals WHERE user_id = %s AND id = %s",
                    (user_id, proposal_id),
                )
                row = cur.fetchone()
                if not row:
                    raise NotFoundError(f"Proposal not found: {proposal_id}")
                out = self._format_proposal(row, include_content=True)
                if row["status"] == "pending" and row["chapter_id"]:
                    cur.execute(
                        "SELECT base_sha256 FROM chapters WHERE user_id = %s AND id = %s",
                        (user_id, row["chapter_id"]),
                    )
                    ch = cur.fetchone()
                    if ch and row["base_sha256"] and ch["base_sha256"] != row["base_sha256"]:
                        out["hasConflict"] = True
        return out

    def update_proposal(self, user_id: str, proposal_id: str, *, proposed_content: Optional[str] = None, summary: Optional[str] = None) -> Dict[str, Any]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM proposals WHERE user_id = %s AND id = %s FOR UPDATE",
                    (user_id, proposal_id),
                )
                row = cur.fetchone()
                if not row:
                    raise NotFoundError(f"Proposal not found: {proposal_id}")
                if row["status"] != "pending":
                    raise StoreError("Only pending proposals can be edited.")
                new_content = proposed_content if proposed_content is not None else row["proposed_content"]
                new_summary = summary if summary is not None else row["summary"]
                diff = compute_line_diff(row["original_content"], new_content)
                cur.execute(
                    """
                    UPDATE proposals
                    SET proposed_content = %s, summary = %s, diff_json = %s, updated_at = NOW()
                    WHERE user_id = %s AND id = %s
                    RETURNING *
                    """,
                    (new_content, new_summary, Jsonb(diff), user_id, proposal_id),
                )
                updated = cur.fetchone()
            conn.commit()
        return self._format_proposal(updated, include_content=True)

    def merge_proposal(self, user_id: str, proposal_id: str, *, force: bool = False) -> Dict[str, Any]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM proposals WHERE user_id = %s AND id = %s FOR UPDATE",
                    (user_id, proposal_id),
                )
                row = cur.fetchone()
                if not row:
                    raise NotFoundError(f"Proposal not found: {proposal_id}")
                if row["status"] != "pending":
                    raise StoreError("Proposal is not pending.")

                merged_sha = _sha256_text(row["proposed_content"])
                words, mins = _word_stats(row["proposed_content"])
                backup_content: Optional[str] = None
                target_cid = row["chapter_id"]

                if not target_cid:
                    sid = self._ensure_section(cur, user_id, row["section_id"], row["section_title"])
                    target_cid = f"{_slugify(row['title'], 'chapter')}-{uuid.uuid4().hex[:6]}"
                    cur.execute(
                        """
                        INSERT INTO chapters (
                          user_id, id, section_id, title, content, source_pages,
                          base_sha256, word_count, read_minutes, sort_order
                        )
                        VALUES (
                          %s, %s, %s, %s, %s, %s, %s, %s, %s,
                          (SELECT COALESCE(MAX(sort_order), -1) + 1 FROM chapters WHERE user_id = %s AND section_id = %s)
                        )
                        """,
                        (
                            user_id, target_cid, sid, row["title"], row["proposed_content"],
                            row["source"] or "PR", merged_sha, words, mins, user_id, sid,
                        ),
                    )
                else:
                    cur.execute(
                        "SELECT content, base_sha256 FROM chapters WHERE user_id = %s AND id = %s FOR UPDATE",
                        (user_id, target_cid),
                    )
                    ch = cur.fetchone()
                    if not ch:
                        raise NotFoundError(f"Target chapter not found: {target_cid}")
                    if not force and row["base_sha256"] and ch["base_sha256"] != row["base_sha256"]:
                        raise ConflictError("Target chapter changed since this PR was created.")
                    backup_content = ch["content"]
                    cur.execute(
                        """
                        UPDATE chapters
                        SET content = %s, base_sha256 = %s, word_count = %s, read_minutes = %s, updated_at = NOW()
                        WHERE user_id = %s AND id = %s
                        """,
                        (row["proposed_content"], merged_sha, words, mins, user_id, target_cid),
                    )

                cur.execute(
                    """
                    UPDATE proposals
                    SET status = 'approved', chapter_id = %s, merged_sha256 = %s,
                        backup_content = %s, updated_at = NOW()
                    WHERE user_id = %s AND id = %s
                    RETURNING *
                    """,
                    (target_cid, merged_sha, backup_content, user_id, proposal_id),
                )
                updated = cur.fetchone()
            conn.commit()
        return self._format_proposal(updated, include_content=True)

    def reject_proposal(self, user_id: str, proposal_id: str) -> Dict[str, Any]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE proposals SET status = 'rejected', updated_at = NOW()
                    WHERE user_id = %s AND id = %s AND status = 'pending'
                    RETURNING *
                    """,
                    (user_id, proposal_id),
                )
                row = cur.fetchone()
                if not row:
                    raise NotFoundError(f"Pending proposal not found: {proposal_id}")
            conn.commit()
        return self._format_proposal(row, include_content=True)

    def revert_proposal(self, user_id: str, proposal_id: str) -> Dict[str, Any]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM proposals WHERE user_id = %s AND id = %s FOR UPDATE",
                    (user_id, proposal_id),
                )
                row = cur.fetchone()
                if not row:
                    raise NotFoundError(f"Proposal not found: {proposal_id}")
                if row["status"] != "approved" or row["backup_content"] is None:
                    raise StoreError("This proposal cannot be reverted.")
                cur.execute(
                    "SELECT base_sha256 FROM chapters WHERE user_id = %s AND id = %s FOR UPDATE",
                    (user_id, row["chapter_id"]),
                )
                ch = cur.fetchone()
                if not ch:
                    raise NotFoundError("Target chapter no longer exists.")
                if row["merged_sha256"] and ch["base_sha256"] != row["merged_sha256"]:
                    raise ConflictError("Chapter was modified after this merge; refusing automatic revert.")
                restored = row["backup_content"]
                sha = _sha256_text(restored)
                words, mins = _word_stats(restored)
                cur.execute(
                    """
                    UPDATE chapters
                    SET content = %s, base_sha256 = %s, word_count = %s, read_minutes = %s, updated_at = NOW()
                    WHERE user_id = %s AND id = %s
                    """,
                    (restored, sha, words, mins, user_id, row["chapter_id"]),
                )
                cur.execute(
                    """
                    UPDATE proposals
                    SET status = 'reverted', backup_content = NULL, updated_at = NOW()
                    WHERE user_id = %s AND id = %s
                    RETURNING *
                    """,
                    (user_id, proposal_id),
                )
                updated = cur.fetchone()
            conn.commit()
        return self._format_proposal(updated, include_content=True)

    # ---- Notes ----

    def list_notes(self, user_id: str) -> List[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, chapter_id, chapter_title, tag, pinned, text, created_at FROM notes WHERE user_id = %s ORDER BY created_at ASC",
                    (user_id,),
                )
                rows = cur.fetchall()
        return [
            {
                "id": n["id"],
                "chapterId": n["chapter_id"],
                "chapterTitle": n["chapter_title"],
                "tag": n["tag"],
                "pinned": bool(n["pinned"]),
                "text": n["text"],
                "createdAt": _iso(n["created_at"]),
            }
            for n in rows
        ]

    def add_note(
        self,
        user_id: str,
        text: str,
        *,
        tag: str = "Note",
        chapter_id: str = "",
        chapter_title: str = "General",
        pinned: bool = False,
    ) -> Dict[str, Any]:
        clean = (text or "").strip()
        if not clean:
            raise StoreError("Note text is required.")
        nid = _uid("note")
        clean_tag = tag if tag in ("Note", "Goal", "Mistake") else "Note"
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO notes (user_id, id, chapter_id, chapter_title, tag, pinned, text)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING id, chapter_id, chapter_title, tag, pinned, text, created_at
                    """,
                    (user_id, nid, chapter_id or "", (chapter_title or "General")[:200], clean_tag, bool(pinned), clean),
                )
                n = cur.fetchone()
            conn.commit()
        return {
            "id": n["id"],
            "chapterId": n["chapter_id"],
            "chapterTitle": n["chapter_title"],
            "tag": n["tag"],
            "pinned": bool(n["pinned"]),
            "text": n["text"],
            "createdAt": _iso(n["created_at"]),
        }

    def toggle_note_pin(self, user_id: str, note_id: str) -> Dict[str, Any]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE notes SET pinned = NOT pinned
                    WHERE user_id = %s AND id = %s
                    RETURNING id, chapter_id, chapter_title, tag, pinned, text, created_at
                    """,
                    (user_id, note_id),
                )
                n = cur.fetchone()
                if not n:
                    raise NotFoundError(f"Note not found: {note_id}")
            conn.commit()
        return {
            "id": n["id"],
            "chapterId": n["chapter_id"],
            "chapterTitle": n["chapter_title"],
            "tag": n["tag"],
            "pinned": bool(n["pinned"]),
            "text": n["text"],
            "createdAt": _iso(n["created_at"]),
        }

    def delete_note(self, user_id: str, note_id: str) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM notes WHERE user_id = %s AND id = %s", (user_id, note_id))
            conn.commit()

    # ---- Quizzes ----

    def list_quizzes(self, user_id: str) -> List[Dict[str, Any]]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, chapter_id, title, questions_json, last_score, created_at FROM quizzes WHERE user_id = %s ORDER BY created_at ASC",
                    (user_id,),
                )
                rows = cur.fetchall()
        return [
            {
                "id": q["id"],
                "chapterId": q["chapter_id"],
                "title": q["title"],
                "questions": q["questions_json"] or [],
                "lastScore": q["last_score"],
                "createdAt": _iso(q["created_at"]),
            }
            for q in rows
        ]

    def save_quiz(self, user_id: str, title: str, questions: List[Dict[str, Any]], *, chapter_id: str = "") -> Dict[str, Any]:
        qid = _uid("quiz")
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO quizzes (user_id, id, chapter_id, title, questions_json)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING id, chapter_id, title, questions_json, last_score, created_at
                    """,
                    (user_id, qid, chapter_id or "", (title or "Quiz")[:200], Jsonb(questions)),
                )
                q = cur.fetchone()
            conn.commit()
        return {
            "id": q["id"],
            "chapterId": q["chapter_id"],
            "title": q["title"],
            "questions": q["questions_json"] or [],
            "lastScore": q["last_score"],
            "createdAt": _iso(q["created_at"]),
        }

    def score_quiz(self, user_id: str, quiz_id: str, score: int, total: int) -> Dict[str, Any]:
        label = f"{int(score)}/{int(total)}"
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE quizzes SET last_score = %s
                    WHERE user_id = %s AND id = %s
                    RETURNING id, chapter_id, title, questions_json, last_score, created_at
                    """,
                    (label, user_id, quiz_id),
                )
                q = cur.fetchone()
                if not q:
                    raise NotFoundError(f"Quiz not found: {quiz_id}")
            conn.commit()
        return {
            "id": q["id"],
            "chapterId": q["chapter_id"],
            "title": q["title"],
            "questions": q["questions_json"] or [],
            "lastScore": q["last_score"],
            "createdAt": _iso(q["created_at"]),
        }

    def delete_quiz(self, user_id: str, quiz_id: str) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM quizzes WHERE user_id = %s AND id = %s", (user_id, quiz_id))
            conn.commit()

    # ---- Pomodoro ----

    def get_pomodoro(self, user_id: str) -> Dict[str, Any]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT settings_json FROM pomodoro_settings WHERE user_id = %s", (user_id,))
                srow = cur.fetchone()
                cur.execute(
                    "SELECT id, chapter_id, chapter_title, minutes, completed_at FROM pomodoro_sessions WHERE user_id = %s ORDER BY completed_at ASC",
                    (user_id,),
                )
                rows = cur.fetchall()
        return {
            "settings": {**DEFAULT_POMODORO_SETTINGS, **((srow or {}).get("settings_json") or {})},
            "sessions": [
                {
                    "id": r["id"],
                    "chapterId": r["chapter_id"],
                    "chapterTitle": r["chapter_title"],
                    "minutes": r["minutes"],
                    "completedAt": _iso(r["completed_at"]),
                }
                for r in rows
            ],
        }

    def log_pomodoro_session(self, user_id: str, chapter_title: str, minutes: int = 25, *, chapter_id: str = "") -> Dict[str, Any]:
        sid = _uid("pom")
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO pomodoro_sessions (user_id, id, chapter_id, chapter_title, minutes)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING id, chapter_id, chapter_title, minutes, completed_at
                    """,
                    (user_id, sid, chapter_id or "", (chapter_title or "Study Session")[:200], max(1, min(180, int(minutes)))),
                )
                r = cur.fetchone()
            conn.commit()
        return {
            "id": r["id"],
            "chapterId": r["chapter_id"],
            "chapterTitle": r["chapter_title"],
            "minutes": r["minutes"],
            "completedAt": _iso(r["completed_at"]),
        }

    def update_pomodoro_settings(self, user_id: str, settings: Dict[str, Any]) -> Dict[str, Any]:
        merged = {**DEFAULT_POMODORO_SETTINGS, **(settings or {})}
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO pomodoro_settings (user_id, settings_json)
                    VALUES (%s, %s)
                    ON CONFLICT (user_id) DO UPDATE SET settings_json = EXCLUDED.settings_json
                    """,
                    (user_id, Jsonb(merged)),
                )
            conn.commit()
        return merged

    # ---- Full-Text Search (Per-User) ----

    def search_all(self, user_id: str, query: str, limit: int = 6) -> Dict[str, Any]:
        q = (query or "").strip()
        if not q:
            return {"engine": "postgres", "chapters": [], "notes": [], "quizzes": [], "proposals": []}
        like = f"%{q}%"
        lim = max(1, min(25, int(limit)))
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT c.id, c.section_id, COALESCE(s.title, c.section_id) AS section_title, c.title, c.content
                    FROM chapters c
                    LEFT JOIN sections s ON s.user_id = c.user_id AND s.id = c.section_id
                    WHERE c.user_id = %s
                      AND (c.tsv @@ plainto_tsquery('simple', %s) OR c.title ILIKE %s OR c.content ILIKE %s)
                    ORDER BY ts_rank(c.tsv, plainto_tsquery('simple', %s)) DESC, c.updated_at DESC
                    LIMIT %s
                    """,
                    (user_id, q, like, like, q, lim),
                )
                ch_rows = cur.fetchall()
                cur.execute(
                    """
                    SELECT id, chapter_id, chapter_title, tag, text
                    FROM notes
                    WHERE user_id = %s
                      AND (tsv @@ plainto_tsquery('simple', %s) OR text ILIKE %s OR chapter_title ILIKE %s)
                    ORDER BY ts_rank(tsv, plainto_tsquery('simple', %s)) DESC, created_at DESC
                    LIMIT %s
                    """,
                    (user_id, q, like, like, q, lim),
                )
                note_rows = cur.fetchall()
                cur.execute(
                    """
                    SELECT id, title, chapter_id
                    FROM quizzes
                    WHERE user_id = %s AND title ILIKE %s
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (user_id, like, lim),
                )
                quiz_rows = cur.fetchall()
                cur.execute(
                    """
                    SELECT id, title, summary, status
                    FROM proposals
                    WHERE user_id = %s AND (title ILIKE %s OR summary ILIKE %s)
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (user_id, like, like, lim),
                )
                pr_rows = cur.fetchall()

        chapters = []
        for r in ch_rows:
            snippet, highlights = _snippet_and_highlights(r["content"], q)
            chapters.append({
                "id": r["id"],
                "title": r["title"],
                "sectionTitle": r["section_title"],
                "snippet": snippet,
                "highlights": highlights,
            })
        notes = []
        for r in note_rows:
            snippet, highlights = _snippet_and_highlights(r["text"], q)
            notes.append({
                "id": r["id"],
                "chapterId": r["chapter_id"],
                "chapterTitle": r["chapter_title"],
                "tag": r["tag"],
                "text": r["text"],
                "snippet": snippet,
                "highlights": highlights,
            })
        return {
            "engine": "postgres",
            "chapters": chapters,
            "notes": notes,
            "quizzes": [{"id": r["id"], "title": r["title"], "chapterId": r["chapter_id"]} for r in quiz_rows],
            "proposals": [{"id": r["id"], "title": r["title"], "summary": r["summary"], "status": r["status"]} for r in pr_rows],
        }

    # ---- Per-User Idempotency & AI Cache ----

    def get_idempotency(self, user_id: str, endpoint: str, idem_key: str) -> Optional[Dict[str, Any]]:
        clean = (idem_key or "").strip()
        if not clean:
            return None
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT status_code, response_json, expires_at
                    FROM idempotency_keys
                    WHERE user_id = %s AND endpoint = %s AND idem_key = %s
                    """,
                    (user_id, endpoint, clean),
                )
                row = cur.fetchone()
                if not row:
                    return None
                if row["expires_at"] <= _now():
                    cur.execute(
                        "DELETE FROM idempotency_keys WHERE user_id = %s AND endpoint = %s AND idem_key = %s",
                        (user_id, endpoint, clean),
                    )
                    conn.commit()
                    return None
        return {"status": int(row["status_code"]), "payload": row["response_json"]}

    def save_idempotency(
        self,
        user_id: str,
        endpoint: str,
        idem_key: str,
        status_code: int,
        payload: Any,
        ttl_sec: int = 7 * 24 * 3600,
    ) -> None:
        clean = (idem_key or "").strip()
        if not clean:
            return
        expires = _now() + timedelta(seconds=ttl_sec)
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO idempotency_keys (user_id, endpoint, idem_key, status_code, response_json, expires_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (user_id, endpoint, idem_key) DO UPDATE SET
                      status_code = EXCLUDED.status_code,
                      response_json = EXCLUDED.response_json,
                      expires_at = EXCLUDED.expires_at
                    """,
                    (user_id, endpoint, clean, int(status_code), Jsonb(payload), expires),
                )
            conn.commit()

    def clear_ai_cache(self, user_id: str) -> None:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM ai_cache WHERE user_id = %s", (user_id,))
            conn.commit()

    def ai_cache_stats(self, user_id: str) -> Dict[str, Any]:
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS cnt FROM ai_cache WHERE user_id = %s", (user_id,))
                cnt = int((cur.fetchone() or {}).get("cnt", 0))
        return {"engine": "postgres", "entries": cnt}

    def export_user_data(self, user_id: str) -> Dict[str, Any]:
        user = self.get_user_by_id(user_id)
        book = self.get_book(user_id)
        full_chapters = [self.read_chapter(user_id, c["id"]) for c in self.list_chapters(user_id)]
        return {
            "exportedAt": _now().isoformat(),
            "user": user,
            "chapters": full_chapters,
            "proposals": book["proposals"],
            "notes": book["notes"],
            "quizzes": book["quizzes"],
            "pomodoro": book["pomodoro"],
        }
