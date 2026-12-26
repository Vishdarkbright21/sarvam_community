import base64
import json
import mimetypes
import os
import re
import signal
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

import ai_cache
import recall_store as store
from auth import AuthManager
from diff_utils import compute_line_diff
from document_ai_service import parse_pdf_with_doc_ai
from env_config import has_api_key
from mcp_server import TOOLS as MCP_TOOLS
from pdf_service import MAX_PDF_BYTES, extract_chapters_from_pdf
from sarvam_extensions import (
    create_pronunciation_dict,
    delete_pronunciation_dict,
    dictate_study_note,
    list_pronunciation_dicts,
    prism_classify_note,
    prism_review_proposal,
    prism_triage_chapter,
    voice_tutor_turn,
)
from sarvam_service import (
    CONVERSATIONS_MODEL,
    DICTATE_MODEL,
    MAX_AUDIO_BYTES,
    MAX_TTS_CHARS,
    MODEL_NAME,
    PRISM_MODEL,
    STT_MODEL,
    SUPPORTED_LANGUAGES,
    TOKEN_FACTORY_MODELS,
    TRANSLATE_MODEL,
    TRANSLATE_STYLES,
    TTS_MODEL,
    TTS_VOICES,
    chunk_text,
    explain_chapter,
    generate_quiz,
    grade_spoken_answer,
    identify_text_language,
    list_token_factory_models,
    propose_chapter_edit,
    synthesize_speech,
    transcribe_audio,
    translate_chapter,
    transliterate_text,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
SMALL_JSON_BYTES = 1 * 1024 * 1024
MEDIUM_JSON_BYTES = 5 * 1024 * 1024
UPLOAD_JSON_BYTES = 22 * 1024 * 1024
REQUEST_TIMEOUT_SEC = 30.0
AI_RATE_LIMIT_PER_MIN = max(1, int(os.environ.get("RECALL_AI_RATE_LIMIT_PER_MIN", "30")))
GENERAL_RATE_LIMIT_PER_MIN = max(10, int(os.environ.get("RECALL_RATE_LIMIT_PER_MIN", "180")))
LOGIN_RATE_LIMIT_PER_15M = 5
IDEMPOTENT_PATHS = {"/api/notes", "/api/chapters", "/api/pomodoro/log", "/api/quizzes/score"}
CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' data: blob:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


class PayloadTooLargeError(ValueError):
    pass


def _sanitize_label(raw: str, fallback: str, max_len: int = 120) -> str:
    cleaned = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", (raw or "")).strip()
    return (cleaned[:max_len] or fallback)


def _json_limit_for_path(path: str) -> int:
    if path in ("/api/pdf/parse", "/api/ai/doc-ai/parse", "/api/ai/stt", "/api/ai/dictate"):
        return UPLOAD_JSON_BYTES
    if path in (
        "/api/chapters",
        "/api/chapters/update",
        "/api/reviews/update",
        "/api/diff",
        "/api/ai/quiz",
        "/api/ai/propose-edit",
        "/api/ai/translate",
        "/api/ai/explain",
        "/api/ai/grade-recall",
        "/api/ai/prism/triage-chapter",
        "/api/ai/prism/review-pr",
        "/api/ai/voice-tutor",
    ):
        return MEDIUM_JSON_BYTES
    return SMALL_JSON_BYTES


class RecallHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: Tuple[str, int], handler_class: type, auth: AuthManager):
        self.auth = auth
        super().__init__(server_address, handler_class)


class RecallHandler(BaseHTTPRequestHandler):
    server_version = "RecallHTTP/2.1"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(REQUEST_TIMEOUT_SEC)

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[recall] {self.address_string()} - {format % args}")

    @property
    def auth(self) -> AuthManager:
        return self.server.auth  # type: ignore[attr-defined]

    def _client_ip(self) -> str:
        fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if fwd:
            return fwd
        return self.client_address[0] if self.client_address else "unknown"

    def _add_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Permissions-Policy", "microphone=(self), camera=(), geolocation=()")
        self.send_header("Content-Security-Policy", CSP_HEADER)
        if self.auth.is_cookie_secure(self.headers):
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if origin and origin in self.auth.allowed_origins:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")

    def _send_json(
        self,
        status: int,
        payload: Any,
        *,
        extra_headers: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._add_security_headers()
        for k, v in extra_headers or []:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_ai_json(self, payload: Dict[str, Any]) -> None:
        hit = bool(payload.get("cached"))
        self._send_json(HTTPStatus.OK, payload, extra_headers=[("X-Recall-Cache", "HIT" if hit else "MISS")])

    def _parse_content_length(self, max_bytes: int) -> int:
        raw = self.headers.get("Content-Length")
        if raw is None:
            raise ValueError("Missing Content-Length header.")
        try:
            length = int(raw.strip())
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header.") from exc
        if length <= 0:
            raise ValueError("Request body is empty.")
        if length > max_bytes:
            raise PayloadTooLargeError(f"Request body exceeds {max_bytes // (1024 * 1024) or 1} MB limit.")
        return length

    def _read_json(self, max_bytes: int = SMALL_JSON_BYTES) -> Dict[str, Any]:
        length = self._parse_content_length(max_bytes)
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError("Incomplete request body.")
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ValueError("Invalid JSON body.") from exc
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
        return data

    def _serve_static(self, req_path: str) -> None:
        clean = "/" if req_path in ("", "/") else req_path
        rel = "index.html" if clean == "/" else unquote(clean.lstrip("/"))
        target = (STATIC_DIR / rel).resolve()
        if not target.is_relative_to(STATIC_DIR.resolve()) or not target.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        mime, _ = mimetypes.guess_type(str(target))
        if target.suffix in (".js", ".mjs"):
            mime = "application/javascript; charset=utf-8"
        elif target.suffix == ".css":
            mime = "text/css; charset=utf-8"
        elif target.suffix == ".html":
            mime = "text/html; charset=utf-8"
        elif target.suffix == ".webmanifest":
            mime = "application/manifest+json; charset=utf-8"
        data = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache" if target.name in ("sw.js", "index.html") else "public, max-age=60")
        self._add_security_headers()
        self.end_headers()
        self.wfile.write(data)

    def _check_rate_limit(self, bucket: str, limit: int, window_sec: float) -> bool:
        allowed, retry_after = self.auth.rate_limiter.allow(bucket, limit, window_sec)
        if not allowed:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": "Too many requests. Please slow down and try again.", "retryAfter": retry_after},
                extra_headers=[("Retry-After", str(retry_after))],
            )
            return False
        return True

    def _require_auth(self, path: str, *, mutating: bool = False) -> Optional[Dict[str, Any]]:
        if not self.auth.check_origin(self.headers):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin request blocked."})
            return None
        info = self.auth.authenticate_headers(self.headers)
        if not info["authenticated"]:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Authentication required.", "authRequired": True})
            return None
        if mutating and path not in ("/api/auth/login", "/api/auth/logout"):
            if not self.auth.check_csrf(info, self.headers):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid or missing CSRF token."})
                return None
        return info

    def _idempotency_lookup(self, path: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        if path not in IDEMPOTENT_PATHS:
            return "", None
        key = (self.headers.get("Idempotency-Key") or "").strip()[:128]
        if not key:
            return "", None
        return key, ai_cache.get_idempotency(key, path)

    def _send_idempotent_json(self, path: str, idem_key: str, status: int, payload: Any) -> None:
        if idem_key:
            ai_cache.save_idempotency(idem_key, path, int(status), payload)
        self._send_json(status, payload)

    def do_OPTIONS(self) -> None:
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if origin and origin in self.auth.allowed_origins:
            self.send_response(HTTPStatus.NO_CONTENT)
            self._add_security_headers()
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-API-Key, X-CSRF-Token, Idempotency-Key, X-Filename, X-Language, X-Mode, X-Preset, X-Chapter-Id, X-Doc-Type, X-Pages-Per-Chapter, X-Section-Id, X-Section-Title, X-Persist, X-Force-Refresh")
            self.end_headers()
            return
        self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin preflight denied."})

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        try:
            if path == "/api/health":
                info = self.auth.authenticate_headers(self.headers)
                if info["auth_required"] and not info["authenticated"]:
                    self._send_json(HTTPStatus.OK, {"ok": True, "auth_required": True, "authenticated": False})
                    return
                languages = [{"code": code, "label": lang["label"]} for code, lang in SUPPORTED_LANGUAGES.items()]
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "auth_required": info["auth_required"],
                        "authenticated": True,
                        "model": MODEL_NAME,
                        "conversations_model": CONVERSATIONS_MODEL,
                        "prism_model": PRISM_MODEL,
                        "tts_model": TTS_MODEL,
                        "translate_model": TRANSLATE_MODEL,
                        "stt_model": STT_MODEL,
                        "dictate_model": DICTATE_MODEL,
                        "products": [
                            f"Chat ({MODEL_NAME})",
                            "Token Factory (completions_v2)",
                            f"Sarvam Prism ({PRISM_MODEL})",
                            f"STT ({STT_MODEL})",
                            f"Dictate ({DICTATE_MODEL})",
                            f"TTS ({TTS_MODEL})",
                            f"Translate ({TRANSLATE_MODEL} / mayura:v1)",
                            "Language ID & Transliterate",
                            "Document AI (parse)",
                            "Voice Tutor Agent",
                            "Pronunciation Glossary (Bulbul TTS)",
                            "MCP Server (Cowork-ready)",
                        ],
                        "token_factory_models": TOKEN_FACTORY_MODELS,
                        "mcp_tools": len(MCP_TOOLS),
                        "chapter_count": len(store.list_chapters()),
                        "pending_proposals": len(store.list_proposals(status="pending")),
                        "api_key_configured": has_api_key(),
                        "languages": languages,
                        "voices": TTS_VOICES,
                        "translate_styles": [{"code": k, "label": v["label"]} for k, v in TRANSLATE_STYLES.items()],
                        "cache": ai_cache.stats(),
                    },
                )
                return

            if path == "/api/auth/me":
                info = self.auth.authenticate_headers(self.headers)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "authenticated": info["authenticated"],
                        "auth_required": info["auth_required"],
                        "user": info["user"],
                        "csrf_token": info["csrf_token"],
                    },
                )
                return

            if path.startswith("/api/"):
                if not self._check_rate_limit(f"get:{self._client_ip()}", GENERAL_RATE_LIMIT_PER_MIN, 60.0):
                    return
                if self._require_auth(path, mutating=False) is None:
                    return

            if path == "/api/book":
                self._send_json(HTTPStatus.OK, store.get_book_snapshot())
                return
            if path == "/api/chapters/read":
                chapter_id = (qs.get("id") or [""])[0]
                self._send_json(HTTPStatus.OK, store.read_chapter(chapter_id))
                return
            if path in ("/api/reviews", "/api/reviews/"):
                status = (qs.get("status") or ["all"])[0]
                self._send_json(HTTPStatus.OK, {"proposals": store.list_proposals(status=status)})
                return
            if path.startswith("/api/reviews/"):
                pid = unquote(path[len("/api/reviews/"):])
                self._send_json(HTTPStatus.OK, store.get_proposal(pid))
                return
            if path == "/api/notes":
                self._send_json(HTTPStatus.OK, {"notes": store.load_notes()})
                return
            if path == "/api/pomodoro":
                self._send_json(HTTPStatus.OK, store.load_pomodoro())
                return
            if path == "/api/quizzes":
                self._send_json(HTTPStatus.OK, {"quizzes": store.load_quizzes()})
                return
            if path == "/api/search":
                query = (qs.get("q") or [""])[0]
                raw_types = (qs.get("type") or [""])[0]
                types = [t.strip() for t in raw_types.split(",") if t.strip() in ("chapter", "note", "quiz", "proposal")] or None
                limit = int((qs.get("limit") or ["12"])[0] or 12)
                self._send_json(HTTPStatus.OK, store.search_recall(query, limit=limit, types=types))
                return
            if path == "/api/cache/stats":
                self._send_json(HTTPStatus.OK, ai_cache.stats())
                return
            if path == "/api/ai/models":
                refresh = (qs.get("refresh") or ["0"])[0] == "1"
                self._send_ai_json(list_token_factory_models(refresh=refresh))
                return
            if path == "/api/ai/studio/pronunciations":
                self._send_json(HTTPStatus.OK, list_pronunciation_dicts())
                return
            if path.startswith("/api/"):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint not found."})
                return
            self._serve_static(path)
        except store.NotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except store.StoreError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            print(f"[recall] unhandled GET error on {path}: {exc}")
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal server error."})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        ip = self._client_ip()
        try:
            if path == "/api/auth/login":
                if not self.auth.check_origin(self.headers):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin request blocked."})
                    return
                if not self._check_rate_limit(f"login:{ip}", LOGIN_RATE_LIMIT_PER_15M, 15 * 60.0):
                    return
                body = self._read_json(SMALL_JSON_BYTES)
                username = str(body.get("username", "") or self.auth.user)
                password = str(body.get("password", ""))
                if not self.auth.auth_required:
                    self._send_json(HTTPStatus.OK, {"authenticated": True, "auth_required": False, "user": None, "csrf_token": None})
                    return
                if not self.auth.check_password(username, password):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid username or password."})
                    return
                self.auth.rate_limiter.reset(f"login:{ip}")
                token, payload = self.auth.create_session(self.auth.user)
                cookie = self.auth.build_session_cookie(token, secure=self.auth.is_cookie_secure(self.headers))
                self._send_json(
                    HTTPStatus.OK,
                    {"authenticated": True, "auth_required": True, "user": payload["u"], "csrf_token": payload["csrf"]},
                    extra_headers=[("Set-Cookie", cookie)],
                )
                return

            if path == "/api/auth/logout":
                info = self.auth.authenticate_headers(self.headers)
                if info.get("token"):
                    self.auth.revoke_session(info["token"])
                cookie = self.auth.build_session_cookie("", secure=self.auth.is_cookie_secure(self.headers), clear=True)
                self._send_json(HTTPStatus.OK, {"ok": True, "authenticated": False}, extra_headers=[("Set-Cookie", cookie)])
                return

            if not self._check_rate_limit(f"post:{ip}", GENERAL_RATE_LIMIT_PER_MIN, 60.0):
                return
            if path.startswith("/api/ai/"):
                if not self._check_rate_limit(f"ai:{ip}", AI_RATE_LIMIT_PER_MIN, 60.0):
                    return

            if self._require_auth(path, mutating=True) is None:
                return

            idem_key, cached_resp = self._idempotency_lookup(path)
            if cached_resp is not None:
                self._send_json(
                    cached_resp["status"],
                    cached_resp["payload"],
                    extra_headers=[("X-Idempotency-Replay", "1")],
                )
                return

            max_bytes = _json_limit_for_path(path)
            if path == "/api/chapters":
                body = self._read_json(max_bytes)
                created = store.create_chapter(
                    title=str(body.get("title", "Untitled Chapter")),
                    content=str(body.get("content", "")),
                    section_id=str(body.get("section_id", "general")),
                    section_title=body.get("section_title"),
                    source_pages=str(body.get("source_pages", "Manual Notes")),
                )
                self._send_idempotent_json(path, idem_key, HTTPStatus.CREATED, created)
            elif path == "/api/chapters/update":
                body = self._read_json(max_bytes)
                updated = store.update_chapter(
                    chapter_id=str(body.get("id", "")),
                    title=body.get("title"),
                    content=body.get("content"),
                    base_sha256=body.get("base_sha256"),
                )
                self._send_json(HTTPStatus.OK, updated)
            elif path == "/api/chapters/delete":
                body = self._read_json(max_bytes)
                self._send_json(HTTPStatus.OK, store.delete_chapter(str(body.get("id", ""))))
            elif path == "/api/reviews/update":
                body = self._read_json(max_bytes)
                updated = store.update_proposal_draft(
                    proposal_id=str(body.get("id", "")),
                    proposed_content=str(body.get("proposed_content", "")),
                    summary=body.get("summary"),
                )
                self._send_json(HTTPStatus.OK, updated)
            elif path == "/api/reviews/merge":
                body = self._read_json(max_bytes)
                self._send_json(HTTPStatus.OK, store.merge_proposal(str(body.get("id", "")), force=bool(body.get("force", False))))
            elif path == "/api/reviews/reject":
                body = self._read_json(max_bytes)
                self._send_json(HTTPStatus.OK, store.reject_proposal(str(body.get("id", ""))))
            elif path == "/api/reviews/revert":
                body = self._read_json(max_bytes)
                self._send_json(HTTPStatus.OK, store.revert_proposal(str(body.get("id", ""))))
            elif path == "/api/notes":
                body = self._read_json(max_bytes)
                note = store.add_note(
                    text=str(body.get("text", "")),
                    tag=str(body.get("tag", "Note")),
                    chapter_id=str(body.get("chapter_id", "")),
                    chapter_title=str(body.get("chapter_title", "")),
                    pinned=bool(body.get("pinned", False)),
                )
                self._send_idempotent_json(path, idem_key, HTTPStatus.CREATED, note)
            elif path == "/api/notes/pin":
                body = self._read_json(max_bytes)
                self._send_json(HTTPStatus.OK, store.toggle_note_pin(str(body.get("id", ""))))
            elif path == "/api/notes/delete":
                body = self._read_json(max_bytes)
                self._send_json(HTTPStatus.OK, store.delete_note(str(body.get("id", ""))))
            elif path == "/api/pomodoro/log":
                body = self._read_json(max_bytes)
                pomo = store.log_pomodoro_session(
                    chapter_title=str(body.get("chapter_title", "Study Session")),
                    minutes=int(body.get("minutes", 25)),
                    chapter_id=str(body.get("chapter_id", "")),
                )
                self._send_idempotent_json(path, idem_key, HTTPStatus.OK, pomo)
            elif path == "/api/pomodoro/settings":
                body = self._read_json(max_bytes)
                current = store.load_pomodoro()
                current["settings"] = {**current["settings"], **(body.get("settings") or {})}
                self._send_json(HTTPStatus.OK, store.save_pomodoro(current))
            elif path == "/api/quizzes/score":
                body = self._read_json(max_bytes)
                updated = store.record_quiz_score(
                    quiz_id=str(body.get("id", "")),
                    score=int(body.get("score", 0)),
                    total=int(body.get("total", 0)),
                )
                self._send_idempotent_json(path, idem_key, HTTPStatus.OK, updated)
            elif path == "/api/quizzes/delete":
                body = self._read_json(max_bytes)
                self._send_json(HTTPStatus.OK, store.delete_quiz(str(body.get("id", ""))))
            elif path == "/api/cache/clear":
                self._send_json(HTTPStatus.OK, ai_cache.clear_all())
            elif path == "/api/search/rebuild":
                count = store.rebuild_search_index()
                self._send_json(HTTPStatus.OK, {"rebuilt": True, "documents": count})
            elif path == "/api/pdf/parse":
                self._handle_pdf_parse()
            elif path == "/api/ai/doc-ai/parse":
                self._handle_doc_ai_parse()
            elif path == "/api/ai/quiz":
                body = self._read_json(max_bytes)
                title = str(body.get("title", "")).strip() or "Untitled Chapter"
                content = str(body.get("content", "")).strip()
                chapter_id = str(body.get("chapter_id", "")).strip()
                if not content and chapter_id:
                    ch = store.read_chapter(chapter_id)
                    title = ch["title"]
                    content = ch["content"]
                if not content:
                    raise ValueError("Chapter content is required.")
                num_questions = int(body.get("num_questions", 5))
                language = str(body.get("language", "en-IN"))
                model = str(body.get("model", "") or "") or None
                quiz_data = generate_quiz(
                    title,
                    content,
                    num_questions=num_questions,
                    language=language,
                    model=model,
                    use_cache=bool(body.get("cache", True)),
                    force_refresh=bool(body.get("force_refresh", False)),
                )
                saved = store.save_quiz(quiz_data.get("title") or f"{title} Quiz", quiz_data["questions"], chapter_id=chapter_id, language=language)
                saved["model"] = quiz_data.get("model", MODEL_NAME)
                saved["cached"] = bool(quiz_data.get("cached"))
                self._send_ai_json(saved)
            elif path == "/api/ai/propose-edit":
                body = self._read_json(max_bytes)
                chapter_id = str(body.get("chapter_id", "")).strip()
                title = str(body.get("title", "")).strip() or "Untitled Chapter"
                content = str(body.get("content", "")).strip()
                instruction = str(body.get("instruction", ""))
                model = str(body.get("model", "") or "") or None
                base_sha = None
                if chapter_id:
                    ch = store.read_chapter(chapter_id)
                    title = ch["title"]
                    content = ch["content"]
                    base_sha = ch["base_sha256"]
                if not content:
                    raise ValueError("Chapter content is required.")
                result = propose_chapter_edit(title, content, instruction, model=model)
                if chapter_id:
                    saved_pr = store.propose_chapter_edit(
                        chapter_id=chapter_id,
                        proposed_content=result["proposed_content"],
                        summary=result["summary"],
                        rationale=result["rationale"],
                        base_sha256=base_sha,
                        source=result.get("model", MODEL_NAME),
                    )
                    self._send_json(HTTPStatus.OK, saved_pr)
                else:
                    self._send_json(HTTPStatus.OK, result)
            elif path == "/api/ai/translate":
                body = self._read_json(max_bytes)
                chapter_id = str(body.get("chapter_id", "")).strip()
                title = str(body.get("title", "")).strip() or "Untitled Chapter"
                content = str(body.get("content", "")).strip()
                base_sha = None
                if chapter_id:
                    ch = store.read_chapter(chapter_id)
                    title = ch["title"]
                    content = ch["content"]
                    base_sha = ch["base_sha256"]
                target_language = str(body.get("target_language", "hi-IN"))
                source_language = str(body.get("source_language", "auto"))
                style = str(body.get("style", "formal"))
                create_pr = bool(body.get("create_pr", True))
                result = translate_chapter(
                    title,
                    content,
                    target_language=target_language,
                    source_language=source_language,
                    style=style,
                    force_refresh=bool(body.get("force_refresh", False)),
                )
                if chapter_id and create_pr:
                    saved_pr = store.propose_chapter_edit(
                        chapter_id=chapter_id,
                        proposed_content=result["proposed_content"],
                        summary=result["summary"],
                        rationale=result["rationale"],
                        base_sha256=base_sha,
                        source=result["model"],
                    )
                    saved_pr["cached"] = bool(result.get("cached"))
                    self._send_ai_json(saved_pr)
                else:
                    self._send_ai_json(result)
            elif path == "/api/ai/explain":
                body = self._read_json(max_bytes)
                title = str(body.get("title", "")).strip() or "Untitled Chapter"
                content = str(body.get("content", "")).strip()
                chapter_id = str(body.get("chapter_id", "")).strip()
                if not content and chapter_id:
                    ch = store.read_chapter(chapter_id)
                    title = ch["title"]
                    content = ch["content"]
                language = str(body.get("language", "en-IN"))
                focus = str(body.get("focus", ""))
                model = str(body.get("model", "") or "") or None
                if not content:
                    raise ValueError("Chapter content is required.")
                self._send_ai_json(
                    explain_chapter(
                        title,
                        content,
                        language=language,
                        focus=focus,
                        model=model,
                        force_refresh=bool(body.get("force_refresh", False)),
                    )
                )
            elif path == "/api/ai/tts":
                body = self._read_json(max_bytes)
                text = str(body.get("text", "")).strip()
                language = str(body.get("language", "en-IN"))
                speaker = body.get("speaker")
                pace = float(body.get("pace", 1.0))
                dict_id = str(body.get("dict_id", "") or "") or None
                if not text:
                    raise ValueError("Text is required.")
                self._send_ai_json(
                    synthesize_speech(
                        text,
                        language=language,
                        speaker=speaker,
                        pace=pace,
                        dict_id=dict_id,
                        force_refresh=bool(body.get("force_refresh", False)),
                    )
                )
            elif path == "/api/ai/tts-chunks":
                body = self._read_json(max_bytes)
                text = str(body.get("text", "")).strip()
                chunks = chunk_text(text, limit=MAX_TTS_CHARS, strip_markdown=True)
                self._send_json(HTTPStatus.OK, {"chunks": chunks, "count": len(chunks)})
            elif path == "/api/ai/grade-recall":
                body = self._read_json(max_bytes)
                chapter_id = str(body.get("chapter_id", "")).strip()
                title = str(body.get("title", "")).strip() or "Study Chapter"
                content = str(body.get("content", "")).strip()
                if not content and chapter_id:
                    ch = store.read_chapter(chapter_id)
                    title = ch["title"]
                    content = ch["content"]
                if not content:
                    raise ValueError("Chapter content is required.")
                result = grade_spoken_answer(
                    chapter_title=title,
                    chapter_content=content,
                    question=str(body.get("question", "")),
                    spoken_answer=str(body.get("answer", "")),
                    language=str(body.get("language", "en-IN")),
                    model=str(body.get("model", "") or "") or None,
                )
                self._send_json(HTTPStatus.OK, result)
            elif path == "/api/ai/prism/classify-note":
                body = self._read_json(max_bytes)
                self._send_json(HTTPStatus.OK, prism_classify_note(str(body.get("text", ""))))
            elif path == "/api/ai/prism/triage-chapter":
                body = self._read_json(max_bytes)
                chapter_id = str(body.get("chapter_id", "")).strip()
                title = str(body.get("title", "")).strip() or "Untitled Chapter"
                content = str(body.get("content", "")).strip()
                if not content and chapter_id:
                    ch = store.read_chapter(chapter_id)
                    title = ch["title"]
                    content = ch["content"]
                self._send_json(HTTPStatus.OK, prism_triage_chapter(title, content))
            elif path == "/api/ai/prism/review-pr":
                body = self._read_json(max_bytes)
                pid = str(body.get("proposal_id", "")).strip()
                if pid:
                    prop = store.get_proposal(pid)
                    summary = prop.get("summary", "")
                    rationale = prop.get("rationale", "")
                    diff_lines = (prop.get("diff") or {}).get("lines") or []
                else:
                    summary = str(body.get("summary", ""))
                    rationale = str(body.get("rationale", ""))
                    diff_lines = body.get("diff_lines") or []
                if not summary and not diff_lines:
                    raise ValueError("proposal_id or PR summary/diff is required.")
                self._send_json(HTTPStatus.OK, prism_review_proposal(summary, rationale, diff_lines))
            elif path == "/api/ai/voice-tutor":
                body = self._read_json(max_bytes)
                chapter_id = str(body.get("chapter_id", "")).strip()
                title = str(body.get("title", "")).strip() or "Study Chapter"
                content = str(body.get("content", "")).strip()
                if not content and chapter_id:
                    ch = store.read_chapter(chapter_id)
                    title = ch["title"]
                    content = ch["content"]
                if not content:
                    raise ValueError("Chapter content is required.")
                result = voice_tutor_turn(
                    chapter_title=title,
                    chapter_content=content,
                    user_text=str(body.get("user_text", "")),
                    history=body.get("history") or [],
                    language=str(body.get("language", "en-IN")),
                    speaker=body.get("speaker"),
                    pace=float(body.get("pace", 1.0)),
                    model=str(body.get("model", "") or "") or None,
                    synthesize=bool(body.get("synthesize", True)),
                    dict_id=str(body.get("dict_id", "") or "") or None,
                )
                self._send_json(HTTPStatus.OK, result)
            elif path == "/api/ai/studio/pronunciations":
                body = self._read_json(max_bytes)
                self._send_json(
                    HTTPStatus.CREATED,
                    create_pronunciation_dict(
                        language_code=str(body.get("language_code", "en-IN")),
                        pronunciations=body.get("pronunciations") or {},
                    ),
                )
            elif path == "/api/ai/studio/pronunciations/delete":
                body = self._read_json(max_bytes)
                self._send_json(HTTPStatus.OK, delete_pronunciation_dict(str(body.get("dict_id", ""))))
            elif path == "/api/ai/dictate":
                self._handle_dictate()
            elif path == "/api/ai/identify":
                body = self._read_json(max_bytes)
                text = str(body.get("text", "")).strip()
                chapter_id = str(body.get("chapter_id", "")).strip()
                result = identify_text_language(text, force_refresh=bool(body.get("force_refresh", False)))
                if chapter_id:
                    label = f"{result['language_label']} ({result['script_code']})" if result.get("script_code") else result["language_label"]
                    store.update_chapter(chapter_id, detected_language=label)
                self._send_ai_json(result)
            elif path == "/api/ai/transliterate":
                body = self._read_json(max_bytes)
                text = str(body.get("text", "")).strip()
                source_language = str(body.get("source_language", "hi-IN"))
                target_language = str(body.get("target_language", "en-IN"))
                self._send_ai_json(
                    transliterate_text(
                        text,
                        source_language=source_language,
                        target_language=target_language,
                        force_refresh=bool(body.get("force_refresh", False)),
                    )
                )
            elif path == "/api/ai/stt":
                self._handle_stt()
            elif path == "/api/diff":
                body = self._read_json(max_bytes)
                self._send_json(HTTPStatus.OK, compute_line_diff(str(body.get("original", "")), str(body.get("proposed", ""))))
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint not found."})
        except PayloadTooLargeError as exc:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": str(exc)})
        except store.ConflictError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except store.NotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except RuntimeError as exc:
            self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
        except Exception as exc:
            print(f"[recall] unhandled error on {path}: {exc}")
            self._send_json(HTTPStatus.BAD_GATEWAY, {"error": "Upstream request failed. Check server logs."})

    def _handle_pdf_parse(self) -> None:
        content_type = (self.headers.get("Content-Type") or "").lower()
        mode = "direct"
        section_id = "pdf-imports"
        section_title = "PDF Imports"
        if content_type.startswith("application/pdf"):
            length = self._parse_content_length(MAX_PDF_BYTES)
            raw_pdf = self.rfile.read(length)
            if len(raw_pdf) != length:
                raise ValueError("Incomplete PDF upload.")
            filename = _sanitize_label(unquote(self.headers.get("X-Filename", "document.pdf")), "document.pdf")
            pages_per_chapter = int(self.headers.get("X-Pages-Per-Chapter", "3") or 3)
            mode = unquote(self.headers.get("X-Mode", "direct"))
            section_title = _sanitize_label(unquote(self.headers.get("X-Section-Title", "PDF Imports")), "PDF Imports", 80)
            section_id = _sanitize_label(unquote(self.headers.get("X-Section-Id", "pdf-imports")), "pdf-imports", 64)
        else:
            body = self._read_json(UPLOAD_JSON_BYTES)
            encoded = str(body.get("data_base64", "")).strip()
            if not encoded:
                raise ValueError("Missing PDF data.")
            if "," in encoded and encoded.startswith("data:"):
                encoded = encoded.split(",", 1)[1]
            if len(encoded) > (MAX_PDF_BYTES * 4 // 3) + 4:
                raise PayloadTooLargeError("PDF exceeds the 15 MB limit.")
            try:
                raw_pdf = base64.b64decode(encoded, validate=True)
            except Exception as exc:
                raise ValueError("Invalid base64 PDF payload.") from exc
            filename = _sanitize_label(str(body.get("filename", "document.pdf")), "document.pdf")
            pages_per_chapter = int(body.get("pages_per_chapter", 3))
            mode = str(body.get("mode", "direct"))
            section_id = _sanitize_label(str(body.get("section_id", "pdf-imports")), "pdf-imports", 64)
            section_title = _sanitize_label(str(body.get("section_title", "PDF Imports")), "PDF Imports", 80)

        drafts = extract_chapters_from_pdf(raw_pdf, filename=filename, pages_per_chapter=pages_per_chapter)
        if mode == "review":
            queued = [
                store.propose_new_chapter(
                    title=c.title,
                    content=c.content,
                    section_id=section_id,
                    section_title=section_title,
                    source_pages=c.source_pages,
                    rationale=f"Extracted from {filename} ({c.source_pages}).",
                    source="pdf",
                )
                for c in drafts
            ]
            self._send_json(HTTPStatus.OK, {"filename": filename, "mode": "review", "proposal_count": len(queued), "proposals": queued})
            return

        if str(self.headers.get("X-Persist", "1")) == "0":
            self._send_json(
                HTTPStatus.OK,
                {"filename": filename, "chapter_count": len(drafts), "chapters": [c.model_dump() for c in drafts]},
            )
            return

        saved = [
            store.create_chapter(
                title=c.title,
                content=c.content,
                section_id=section_id,
                section_title=section_title,
                source_pages=c.source_pages,
            )
            for c in drafts
        ]
        self._send_json(HTTPStatus.OK, {"filename": filename, "mode": "direct", "chapter_count": len(saved), "chapters": saved})

    def _handle_stt(self) -> None:
        content_type = (self.headers.get("Content-Type") or "").lower()
        force_refresh = str(self.headers.get("X-Force-Refresh", "0")) == "1"
        if content_type.startswith("application/json"):
            body = self._read_json(UPLOAD_JSON_BYTES)
            encoded = str(body.get("data_base64", "")).strip()
            if not encoded:
                raise ValueError("Missing audio data.")
            if "," in encoded and encoded.startswith("data:"):
                encoded = encoded.split(",", 1)[1]
            if len(encoded) > (MAX_AUDIO_BYTES * 4 // 3) + 4:
                raise PayloadTooLargeError("Audio exceeds the 10 MB limit.")
            try:
                audio_bytes = base64.b64decode(encoded, validate=True)
            except Exception as exc:
                raise ValueError("Invalid base64 audio payload.") from exc
            filename = _sanitize_label(str(body.get("filename", "note.webm")), "note.webm")
            language = str(body.get("language", "unknown"))
            mode = str(body.get("mode", "transcribe"))
            force_refresh = bool(body.get("force_refresh", force_refresh))
        else:
            length = self._parse_content_length(MAX_AUDIO_BYTES)
            audio_bytes = self.rfile.read(length)
            if len(audio_bytes) != length:
                raise ValueError("Incomplete audio upload.")
            filename = _sanitize_label(unquote(self.headers.get("X-Filename", "note.webm")), "note.webm")
            language = unquote(self.headers.get("X-Language", "unknown"))
            mode = unquote(self.headers.get("X-Mode", "transcribe"))

        self._send_ai_json(transcribe_audio(audio_bytes, filename=filename, language=language, mode=mode, force_refresh=force_refresh))

    def _handle_dictate(self) -> None:
        content_type = (self.headers.get("Content-Type") or "").lower()
        force_refresh = str(self.headers.get("X-Force-Refresh", "0")) == "1"
        chapter_id = ""
        chapter_title = ""
        chapter_content = ""
        if content_type.startswith("application/json"):
            body = self._read_json(UPLOAD_JSON_BYTES)
            encoded = str(body.get("data_base64", "")).strip()
            if not encoded:
                raise ValueError("Missing audio data.")
            if "," in encoded and encoded.startswith("data:"):
                encoded = encoded.split(",", 1)[1]
            if len(encoded) > (MAX_AUDIO_BYTES * 4 // 3) + 4:
                raise PayloadTooLargeError("Audio exceeds the 10 MB limit.")
            try:
                audio_bytes = base64.b64decode(encoded, validate=True)
            except Exception as exc:
                raise ValueError("Invalid base64 audio payload.") from exc
            filename = _sanitize_label(str(body.get("filename", "dictation.webm")), "dictation.webm")
            language = str(body.get("language", "unknown"))
            preset = str(body.get("preset", "clean"))
            chapter_id = str(body.get("chapter_id", "")).strip()
            chapter_title = str(body.get("chapter_title", "")).strip()
            chapter_content = str(body.get("chapter_content", "")).strip()
            force_refresh = bool(body.get("force_refresh", force_refresh))
        else:
            length = self._parse_content_length(MAX_AUDIO_BYTES)
            audio_bytes = self.rfile.read(length)
            if len(audio_bytes) != length:
                raise ValueError("Incomplete audio upload.")
            filename = _sanitize_label(unquote(self.headers.get("X-Filename", "dictation.webm")), "dictation.webm")
            language = unquote(self.headers.get("X-Language", "unknown"))
            preset = unquote(self.headers.get("X-Preset", "clean"))
            chapter_id = unquote(self.headers.get("X-Chapter-Id", "")).strip()

        if chapter_id and not chapter_content:
            ch = store.read_chapter(chapter_id)
            chapter_title = ch["title"]
            chapter_content = ch["content"]

        self._send_ai_json(
            dictate_study_note(
                audio_bytes,
                filename=filename,
                language=language,
                style_preset=preset,
                chapter_content=chapter_content,
                chapter_title=chapter_title,
                force_refresh=force_refresh,
            )
        )

    def _handle_doc_ai_parse(self) -> None:
        content_type = (self.headers.get("Content-Type") or "").lower()
        mode = "review"
        doc_language = "en-IN"
        doc_kind = "printed"
        section_id = "doc-ai-imports"
        section_title = "Doc AI Imports"
        force_refresh = str(self.headers.get("X-Force-Refresh", "0")) == "1"
        if content_type.startswith("application/pdf"):
            length = self._parse_content_length(MAX_PDF_BYTES)
            raw_pdf = self.rfile.read(length)
            if len(raw_pdf) != length:
                raise ValueError("Incomplete PDF upload.")
            filename = _sanitize_label(unquote(self.headers.get("X-Filename", "document.pdf")), "document.pdf")
            doc_language = unquote(self.headers.get("X-Language", "en-IN"))
            doc_kind = unquote(self.headers.get("X-Doc-Type", "printed"))
            mode = unquote(self.headers.get("X-Mode", "review"))
            section_title = _sanitize_label(unquote(self.headers.get("X-Section-Title", "Doc AI Imports")), "Doc AI Imports", 80)
            section_id = _sanitize_label(unquote(self.headers.get("X-Section-Id", "doc-ai-imports")), "doc-ai-imports", 64)
        else:
            body = self._read_json(UPLOAD_JSON_BYTES)
            encoded = str(body.get("data_base64", "")).strip()
            if not encoded:
                raise ValueError("Missing PDF data.")
            if "," in encoded and encoded.startswith("data:"):
                encoded = encoded.split(",", 1)[1]
            if len(encoded) > (MAX_PDF_BYTES * 4 // 3) + 4:
                raise PayloadTooLargeError("PDF exceeds the 15 MB limit.")
            try:
                raw_pdf = base64.b64decode(encoded, validate=True)
            except Exception as exc:
                raise ValueError("Invalid base64 PDF payload.") from exc
            filename = _sanitize_label(str(body.get("filename", "document.pdf")), "document.pdf")
            doc_language = str(body.get("language", "en-IN"))
            doc_kind = str(body.get("content_type", "printed"))
            mode = str(body.get("mode", "review"))
            section_id = _sanitize_label(str(body.get("section_id", "doc-ai-imports")), "doc-ai-imports", 64)
            section_title = _sanitize_label(str(body.get("section_title", "Doc AI Imports")), "Doc AI Imports", 80)
            force_refresh = bool(body.get("force_refresh", force_refresh))

        parsed = parse_pdf_with_doc_ai(
            raw_pdf,
            filename=filename,
            language=doc_language,
            content_type=doc_kind,
            force_refresh=force_refresh,
        )
        if mode == "direct":
            saved = [
                store.create_chapter(
                    title=c["title"],
                    content=c["content"],
                    section_id=section_id,
                    section_title=section_title,
                    source_pages=f"Doc AI ({doc_kind})",
                )
                for c in parsed["chapters"]
            ]
            self._send_ai_json({**parsed, "mode": "direct", "chapters": saved, "chapter_count": len(saved)})
            return

        queued = [
            store.propose_new_chapter(
                title=c["title"],
                content=c["content"],
                section_id=section_id,
                section_title=section_title,
                source_pages=f"Doc AI ({doc_kind})",
                rationale=f"Parsed from {filename} via Sarvam Document AI (job {parsed['job_id']}). Review before merging.",
                source="sarvam-doc-ai",
            )
            for c in parsed["chapters"]
        ]
        self._send_ai_json({**parsed, "mode": "review", "proposal_count": len(queued), "proposals": queued})


def run_server(host: str = "127.0.0.1", port: int = 8000, auth: Optional[AuthManager] = None) -> RecallHTTPServer:
    store.ensure_layout()
    auth_manager = auth or AuthManager()
    auth_manager.validate_bind_host(host)
    return RecallHTTPServer((host, port), RecallHandler, auth_manager)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "127.0.0.1")
    httpd = run_server(host, port)

    def _shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _shutdown)
            except ValueError:
                pass

    auth_mode = "enabled" if httpd.auth.auth_required else "off (loopback only)"
    print(f"Recall running at http://{host}:{port} (model: {MODEL_NAME}, MCP tools: {len(MCP_TOOLS)}, auth: {auth_mode})")
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
