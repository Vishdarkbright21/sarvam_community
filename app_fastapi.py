import base64
import hmac
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import unquote

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

import ai_cache
import sarvam_service
from auth import SESSION_COOKIE_NAME, SlidingWindowRateLimiter
from crypto_vault import VaultConfigError, is_master_key_configured
from diff_utils import compute_line_diff
from document_ai_service import parse_pdf_with_doc_ai
from env_config import load_env
from mcp_server import TOOLS as MCP_TOOLS
from pdf_service import MAX_PDF_BYTES, extract_chapters_from_pdf
from pg_store import DEFAULT_SESSION_TTL_SEC, DuplicateEmailError, PostgresRecallStore
from recall_store import ConflictError, NotFoundError, StoreError
from remote_mcp import REMOTE_MCP_TOOLS, handle_mcp_request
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
    MissingApiKeyError,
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
    verify_api_key,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
AI_RATE_LIMIT_PER_MIN = max(1, int(os.environ.get("RECALL_AI_RATE_LIMIT_PER_MIN", "30")))
GENERAL_RATE_LIMIT_PER_MIN = max(10, int(os.environ.get("RECALL_RATE_LIMIT_PER_MIN", "180")))
LOGIN_RATE_LIMIT_PER_15M = 10
SIGNUP_RATE_LIMIT_PER_HOUR = 15
PRODUCTS = [
    "Sarvam 105B",
    "Token Factory",
    "Sarvam Prism",
    "Sarvam Dictate",
    "Saaras STT",
    "Bulbul TTS",
    "Translate & Mayura",
    "Language ID & Transliterate",
    "Document AI",
    "Voice Tutor",
    "Pronunciation Dictionary",
    "MCP Server",
]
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


def _client_ip(request: Request) -> str:
    fwd = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if fwd:
        return fwd
    return request.client.host if request.client else "unknown"


def _is_secure_cookie(request: Request) -> bool:
    override = (os.environ.get("RECALL_COOKIE_SECURE") or "").strip().lower()
    if override in ("1", "true", "yes", "on"):
        return True
    if override in ("0", "false", "no", "off"):
        return False
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if proto == "https":
        return True
    return request.url.scheme == "https"


def _sanitize_label(raw: str, fallback: str, max_len: int = 120) -> str:
    cleaned = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", (raw or "")).strip()
    return cleaned[:max_len] or fallback


def _decode_b64_payload(raw_b64: str, max_bytes: int, label: str) -> bytes:
    clean = (raw_b64 or "").strip()
    if not clean:
        raise ValueError(f"{label} data is required.")
    if "," in clean and clean.startswith("data:"):
        clean = clean.split(",", 1)[1]
    try:
        data = base64.b64decode(clean)
    except Exception as exc:
        raise ValueError(f"Invalid base64 {label.lower()} data.") from exc
    if not data:
        raise ValueError(f"{label} file is empty.")
    if len(data) > max_bytes:
        raise ValueError(f"{label} exceeds maximum size ({max_bytes // (1024 * 1024)} MB).")
    return data


def _error_response(status: int, message: str, *, code: Optional[str] = None) -> JSONResponse:
    body: Dict[str, Any] = {"error": message}
    if code:
        body["code"] = code
    return JSONResponse(status_code=status, content=body)


def _run_with_user_key(user_key: str, fn: Callable[[], Any]) -> Any:
    with ai_cache.disable_global_cache(), sarvam_service.use_api_key(user_key, strict=True):
        return fn()


def _map_exception(exc: Exception) -> JSONResponse:
    if isinstance(exc, MissingApiKeyError):
        return _error_response(400, str(exc), code="missing_api_key")
    if isinstance(exc, VaultConfigError):
        return _error_response(500, "Server encryption key is not configured.", code="vault_unconfigured")
    if isinstance(exc, DuplicateEmailError):
        return _error_response(409, str(exc), code="email_exists")
    if isinstance(exc, ConflictError):
        return _error_response(409, str(exc), code="conflict")
    if isinstance(exc, NotFoundError):
        return _error_response(404, str(exc), code="not_found")
    if isinstance(exc, (StoreError, ValueError)):
        return _error_response(400, str(exc), code="bad_request")
    msg = str(exc)
    low = msg.lower()
    if "401" in low or "unauthorized" in low or "invalid api" in low or "subscription" in low:
        return _error_response(401, "Your Sarvam API key was rejected. Check or update it in Settings.", code="invalid_api_key")
    return _error_response(502, msg or "Upstream Sarvam request failed.", code="upstream_error")


def _session_cookie_set(response: Response, request: Request, token: str, max_age: int = DEFAULT_SESSION_TTL_SEC) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=_is_secure_cookie(request),
        path="/",
    )


def create_app(store: Optional[Any] = None) -> FastAPI:
    load_env()
    rate_limiter = SlidingWindowRateLimiter()
    owns_store = store is None
    state: Dict[str, Any] = {"store": store}

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if state["store"] is None:
            state["store"] = PostgresRecallStore()
        try:
            yield
        finally:
            if owns_store and state["store"] is not None:
                state["store"].close()

    app = FastAPI(title="Recall Multi-User BYOK API", docs_url=None, redoc_url=None, lifespan=lifespan)

    def get_store() -> Any:
        if state["store"] is None:
            state["store"] = PostgresRecallStore()
        return state["store"]

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next: Any):
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP_HEADER)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    @app.exception_handler(HTTPException)
    async def http_exc_handler(_request: Request, exc: HTTPException):
        detail = exc.detail if isinstance(exc.detail, dict) else {"error": str(exc.detail)}
        return JSONResponse(status_code=exc.status_code, content=detail)

    def _resolve_session_or_token(request: Request) -> Optional[Dict[str, Any]]:
        st = get_store()
        auth_header = (request.headers.get("authorization") or "").strip()
        if auth_header.lower().startswith("bearer "):
            raw = auth_header[7:].strip()
            tok_user = st.resolve_api_token(raw)
            if tok_user:
                return {**tok_user, "auth_type": "bearer", "csrf_token": None}
            return None
        api_key_hdr = (request.headers.get("x-api-key") or "").strip()
        if api_key_hdr:
            tok_user = st.resolve_api_token(api_key_hdr)
            if tok_user:
                return {**tok_user, "auth_type": "bearer", "csrf_token": None}
            return None
        cookie_tok = request.cookies.get(SESSION_COOKIE_NAME) or ""
        if cookie_tok:
            sess = st.get_session(cookie_tok)
            if sess:
                return {**sess, "auth_type": "cookie"}
        return None

    async def require_user(request: Request) -> Dict[str, Any]:
        ctx = _resolve_session_or_token(request)
        if not ctx:
            raise HTTPException(status_code=401, detail={"error": "Authentication required.", "code": "unauthorized"})
        uid = ctx["user_id"]
        if not rate_limiter.allow(f"gen:{uid}", GENERAL_RATE_LIMIT_PER_MIN, 60.0):
            raise HTTPException(status_code=429, detail={"error": "Too many requests. Slow down briefly."})
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and ctx["auth_type"] == "cookie":
            csrf_hdr = (request.headers.get("x-csrf-token") or "").strip()
            expected = ctx.get("csrf_token") or ""
            if not csrf_hdr or not expected or not hmac.compare_digest(csrf_hdr, expected):
                raise HTTPException(status_code=403, detail={"error": "Invalid or missing CSRF token.", "code": "csrf_invalid"})
        return ctx

    def _require_user_sarvam_key(user_id: str) -> str:
        st = get_store()
        key = st.get_decrypted_user_api_key(user_id)
        if not key:
            raise MissingApiKeyError("No Sarvam API key saved for your account. Add your key in Settings.")
        if not rate_limiter.allow(f"ai:{user_id}", AI_RATE_LIMIT_PER_MIN, 60.0):
            raise HTTPException(status_code=429, detail={"error": "AI rate limit reached. Try again in a minute."})
        return key

    async def _json_body(request: Request) -> Dict[str, Any]:
        try:
            data = await request.json()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    async def _with_idempotency(request: Request, user_id: str, path: str, handler: Callable[[], Any]):
        st = get_store()
        idem_key = (request.headers.get("idempotency-key") or "").strip()
        if idem_key:
            hit = st.get_idempotency(user_id, path, idem_key)
            if hit:
                return JSONResponse(status_code=hit["status"], content=hit["payload"])
        status_code, payload = await run_in_threadpool(handler)
        if idem_key and 200 <= status_code < 300:
            st.save_idempotency(user_id, path, idem_key, status_code, payload)
        return JSONResponse(status_code=status_code, content=payload)

    # ---- Health & Auth ----

    @app.get("/api/health")
    async def health(request: Request):
        st = get_store()
        ctx = _resolve_session_or_token(request)
        key_meta = st.get_user_api_key_meta(ctx["user_id"]) if ctx else {"configured": False}
        db_ok = await run_in_threadpool(st.ping)
        return {
            "ok": db_ok,
            "mode": "multi-user-byok",
            "multi_user": True,
            "auth_required": True,
            "authenticated": bool(ctx),
            "db_ok": db_ok,
            "vault_configured": is_master_key_configured(),
            "api_key_configured": bool(key_meta.get("configured")),
            "model": MODEL_NAME,
            "conversations_model": CONVERSATIONS_MODEL,
            "prism_model": PRISM_MODEL,
            "tts_model": TTS_MODEL,
            "translate_model": TRANSLATE_MODEL,
            "stt_model": STT_MODEL,
            "dictate_model": DICTATE_MODEL,
            "mcp_tools": len(REMOTE_MCP_TOOLS),
            "remote_mcp_tools": len(REMOTE_MCP_TOOLS),
            "local_mcp_tools": len(MCP_TOOLS),
            "products": PRODUCTS,
            "languages": [{"code": k, "label": v["label"]} for k, v in SUPPORTED_LANGUAGES.items()],
            "voices": TTS_VOICES,
            "translate_styles": [{"id": k, "label": v["label"]} for k, v in TRANSLATE_STYLES.items()],
            "token_factory_models": TOKEN_FACTORY_MODELS,
        }

    @app.get("/api/auth/me")
    async def auth_me(request: Request):
        ctx = _resolve_session_or_token(request)
        if not ctx:
            return {
                "auth_required": True,
                "multi_user": True,
                "authenticated": False,
                "user": None,
                "csrf_token": None,
                "api_key": {"configured": False, "masked": "", "key_last4": ""},
            }
        key_meta = get_store().get_user_api_key_meta(ctx["user_id"])
        return {
            "auth_required": True,
            "multi_user": True,
            "authenticated": True,
            "user": {
                "id": ctx["user_id"],
                "email": ctx["email"],
                "displayName": ctx["displayName"],
            },
            "csrf_token": ctx.get("csrf_token"),
            "api_key": key_meta,
        }

    @app.post("/api/auth/signup")
    async def auth_signup(request: Request):
        ip = _client_ip(request)
        if not rate_limiter.allow(f"signup:{ip}", SIGNUP_RATE_LIMIT_PER_HOUR, 3600.0):
            return _error_response(429, "Too many signup attempts. Please try again later.")
        body = await _json_body(request)
        email = str(body.get("email") or body.get("username") or "").strip()
        password = str(body.get("password") or "")
        display_name = str(body.get("display_name") or body.get("displayName") or "").strip()
        st = get_store()
        try:
            user = await run_in_threadpool(lambda: st.create_user(email, password, display_name))
            raw_tok, csrf_tok, _ = await run_in_threadpool(lambda: st.create_session(user["id"]))
        except Exception as exc:
            return _map_exception(exc)
        resp = JSONResponse(
            status_code=201,
            content={
                "authenticated": True,
                "user": user,
                "csrf_token": csrf_tok,
                "api_key": {"configured": False, "masked": "", "key_last4": ""},
            },
        )
        _session_cookie_set(resp, request, raw_tok)
        return resp

    @app.post("/api/auth/login")
    async def auth_login(request: Request):
        ip = _client_ip(request)
        body = await _json_body(request)
        email = str(body.get("email") or body.get("username") or "").strip().lower()
        password = str(body.get("password") or "")
        if not rate_limiter.allow(f"login:{ip}:{email}", LOGIN_RATE_LIMIT_PER_15M, 900.0):
            return _error_response(429, "Too many failed login attempts. Try again in 15 minutes.")
        st = get_store()
        user = await run_in_threadpool(lambda: st.authenticate_user(email, password))
        if not user:
            return _error_response(401, "Invalid email or password.")
        raw_tok, csrf_tok, _ = await run_in_threadpool(lambda: st.create_session(user["id"]))
        key_meta = await run_in_threadpool(lambda: st.get_user_api_key_meta(user["id"]))
        resp = JSONResponse(
            status_code=200,
            content={
                "authenticated": True,
                "user": user,
                "csrf_token": csrf_tok,
                "api_key": key_meta,
            },
        )
        _session_cookie_set(resp, request, raw_tok)
        return resp

    @app.post("/api/auth/logout")
    async def auth_logout(request: Request):
        cookie_tok = request.cookies.get(SESSION_COOKIE_NAME) or ""
        if cookie_tok:
            await run_in_threadpool(lambda: get_store().delete_session(cookie_tok))
        resp = JSONResponse(status_code=200, content={"ok": True})
        resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    @app.delete("/api/account")
    async def delete_account(request: Request, user: Dict[str, Any] = Depends(require_user)):
        await run_in_threadpool(lambda: get_store().delete_user_account(user["user_id"]))
        resp = JSONResponse(status_code=200, content={"ok": True})
        resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    @app.get("/api/account/export")
    async def export_account(user: Dict[str, Any] = Depends(require_user)):
        data = await run_in_threadpool(lambda: get_store().export_user_data(user["user_id"]))
        return data

    # ---- BYOK Settings & MCP Tokens ----

    @app.get("/api/settings/api-key")
    async def get_api_key_settings(user: Dict[str, Any] = Depends(require_user)):
        return await run_in_threadpool(lambda: get_store().get_user_api_key_meta(user["user_id"]))

    @app.post("/api/settings/api-key")
    async def save_api_key_settings(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        api_key = str(body.get("api_key") or "").strip()
        should_verify = bool(body.get("verify", False))
        try:
            if should_verify:
                await run_in_threadpool(lambda: verify_api_key(api_key))
            meta = await run_in_threadpool(lambda: get_store().save_user_api_key(user["user_id"], api_key))
            return meta
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/settings/api-key/test")
    async def test_api_key_settings(user: Dict[str, Any] = Depends(require_user)):
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            res = await run_in_threadpool(lambda: verify_api_key(key))
            return {"ok": True, "detail": res}
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.delete("/api/settings/api-key")
    async def delete_api_key_settings(user: Dict[str, Any] = Depends(require_user)):
        await run_in_threadpool(lambda: get_store().delete_user_api_key(user["user_id"]))
        return {"configured": False, "key_last4": "", "masked": "", "updatedAt": None}

    @app.get("/api/settings/tokens")
    async def list_tokens(user: Dict[str, Any] = Depends(require_user)):
        tokens = await run_in_threadpool(lambda: get_store().list_api_tokens(user["user_id"]))
        return {"tokens": tokens}

    @app.post("/api/settings/tokens")
    async def create_token(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        label = str(body.get("label") or "MCP Token").strip()
        created = await run_in_threadpool(lambda: get_store().create_api_token(user["user_id"], label))
        return JSONResponse(status_code=201, content=created)

    @app.post("/api/settings/tokens/revoke")
    async def revoke_token(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        tid = str(body.get("id") or "").strip()
        await run_in_threadpool(lambda: get_store().revoke_api_token(user["user_id"], tid))
        return {"ok": True}

    # ---- Book, Chapters, Reviews, Notes, Quizzes, Pomodoro, Search ----

    @app.get("/api/book")
    async def api_book(user: Dict[str, Any] = Depends(require_user)):
        return await run_in_threadpool(lambda: get_store().get_book(user["user_id"]))

    @app.get("/api/chapters/read")
    async def api_read_chapter(id: str = "", user: Dict[str, Any] = Depends(require_user)):
        try:
            return await run_in_threadpool(lambda: get_store().read_chapter(user["user_id"], id))
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/chapters")
    async def api_create_chapter(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)

        def op():
            try:
                created = get_store().create_chapter(
                    user["user_id"],
                    str(body.get("title") or "Untitled Chapter"),
                    str(body.get("content") or ""),
                    section_id=str(body.get("section_id") or "general"),
                    section_title=str(body.get("section_title") or "General"),
                    source_pages=str(body.get("source_pages") or "Markdown"),
                )
                return 201, created
            except Exception as exc:
                mapped = _map_exception(exc)
                return mapped.status_code, json_from_resp(mapped)

        return await _with_idempotency(request, user["user_id"], "/api/chapters", op)

    @app.post("/api/chapters/update")
    async def api_update_chapter(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            return await run_in_threadpool(
                lambda: get_store().update_chapter(
                    user["user_id"],
                    str(body.get("id") or ""),
                    title=body.get("title"),
                    content=body.get("content"),
                    base_sha256=body.get("base_sha256"),
                )
            )
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/chapters/delete")
    async def api_delete_chapter(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            await run_in_threadpool(lambda: get_store().delete_chapter(user["user_id"], str(body.get("id") or "")))
            return {"ok": True}
        except Exception as exc:
            return _map_exception(exc)

    @app.get("/api/reviews/{proposal_id:path}")
    async def api_get_review(proposal_id: str, user: Dict[str, Any] = Depends(require_user)):
        st = get_store()
        if not proposal_id:
            return {"proposals": st.get_book(user["user_id"])["proposals"]}
        try:
            return await run_in_threadpool(lambda: st.get_proposal(user["user_id"], proposal_id))
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/reviews/update")
    async def api_update_review(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            return await run_in_threadpool(
                lambda: get_store().update_proposal(
                    user["user_id"],
                    str(body.get("id") or ""),
                    proposed_content=body.get("proposed_content"),
                    summary=body.get("summary"),
                )
            )
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/reviews/merge")
    async def api_merge_review(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            return await run_in_threadpool(
                lambda: get_store().merge_proposal(user["user_id"], str(body.get("id") or ""), force=bool(body.get("force")))
            )
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/reviews/reject")
    async def api_reject_review(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            return await run_in_threadpool(lambda: get_store().reject_proposal(user["user_id"], str(body.get("id") or "")))
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/reviews/revert")
    async def api_revert_review(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            return await run_in_threadpool(lambda: get_store().revert_proposal(user["user_id"], str(body.get("id") or "")))
        except Exception as exc:
            return _map_exception(exc)

    @app.get("/api/notes")
    async def api_list_notes(user: Dict[str, Any] = Depends(require_user)):
        return {"notes": await run_in_threadpool(lambda: get_store().list_notes(user["user_id"]))}

    @app.post("/api/notes")
    async def api_add_note(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)

        def op():
            try:
                note = get_store().add_note(
                    user["user_id"],
                    str(body.get("text") or ""),
                    tag=str(body.get("tag") or "Note"),
                    chapter_id=str(body.get("chapter_id") or ""),
                    chapter_title=str(body.get("chapter_title") or "General"),
                    pinned=bool(body.get("pinned", False)),
                )
                return 201, note
            except Exception as exc:
                mapped = _map_exception(exc)
                return mapped.status_code, json_from_resp(mapped)

        return await _with_idempotency(request, user["user_id"], "/api/notes", op)

    @app.post("/api/notes/pin")
    async def api_pin_note(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            return await run_in_threadpool(lambda: get_store().toggle_note_pin(user["user_id"], str(body.get("id") or "")))
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/notes/delete")
    async def api_delete_note(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        await run_in_threadpool(lambda: get_store().delete_note(user["user_id"], str(body.get("id") or "")))
        return {"ok": True}

    @app.get("/api/quizzes")
    async def api_list_quizzes(user: Dict[str, Any] = Depends(require_user)):
        return {"quizzes": await run_in_threadpool(lambda: get_store().list_quizzes(user["user_id"]))}

    @app.post("/api/quizzes/score")
    async def api_score_quiz(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)

        def op():
            try:
                saved = get_store().score_quiz(
                    user["user_id"],
                    str(body.get("id") or ""),
                    int(body.get("score") or 0),
                    int(body.get("total") or 0),
                )
                return 200, saved
            except Exception as exc:
                mapped = _map_exception(exc)
                return mapped.status_code, json_from_resp(mapped)

        return await _with_idempotency(request, user["user_id"], "/api/quizzes/score", op)

    @app.post("/api/quizzes/delete")
    async def api_delete_quiz(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        await run_in_threadpool(lambda: get_store().delete_quiz(user["user_id"], str(body.get("id") or "")))
        return {"ok": True}

    @app.get("/api/pomodoro")
    async def api_get_pomodoro(user: Dict[str, Any] = Depends(require_user)):
        return await run_in_threadpool(lambda: get_store().get_pomodoro(user["user_id"]))

    @app.post("/api/pomodoro/log")
    async def api_log_pomodoro(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)

        def op():
            entry = get_store().log_pomodoro_session(
                user["user_id"],
                str(body.get("chapter_title") or "Study Session"),
                int(body.get("minutes") or 25),
                chapter_id=str(body.get("chapter_id") or ""),
            )
            return 201, entry

        return await _with_idempotency(request, user["user_id"], "/api/pomodoro/log", op)

    @app.post("/api/pomodoro/settings")
    async def api_pomodoro_settings(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        return await run_in_threadpool(
            lambda: get_store().update_pomodoro_settings(user["user_id"], body.get("settings") or {})
        )

    @app.get("/api/search")
    async def api_search(q: str = "", limit: int = 6, user: Dict[str, Any] = Depends(require_user)):
        return await run_in_threadpool(lambda: get_store().search_all(user["user_id"], q, limit))

    @app.get("/api/cache/stats")
    async def api_cache_stats(user: Dict[str, Any] = Depends(require_user)):
        return await run_in_threadpool(lambda: get_store().ai_cache_stats(user["user_id"]))

    @app.post("/api/cache/clear")
    async def api_cache_clear(user: Dict[str, Any] = Depends(require_user)):
        await run_in_threadpool(lambda: get_store().clear_ai_cache(user["user_id"]))
        return {"ok": True}

    @app.post("/api/search/rebuild")
    async def api_search_rebuild(user: Dict[str, Any] = Depends(require_user)):
        return {"ok": True, "engine": "postgres"}

    @app.post("/api/diff")
    async def api_diff(request: Request, _user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        return compute_line_diff(str(body.get("old") or ""), str(body.get("new") or ""))

    @app.post("/api/pdf/parse")
    async def api_pdf_parse(request: Request, user: Dict[str, Any] = Depends(require_user)):
        ctype = (request.headers.get("content-type") or "").lower()
        try:
            if "application/json" in ctype:
                body = await _json_body(request)
                filename = _sanitize_label(str(body.get("filename") or "upload.pdf"), "upload.pdf")
                mode = str(body.get("mode") or "direct")
                persist = body.get("persist", True)
                pages_per = int(body.get("pages_per_chapter") or 3)
                pdf_bytes = _decode_b64_payload(str(body.get("data_base64") or ""), MAX_PDF_BYTES, "PDF")
            else:
                filename = _sanitize_label(unquote(request.headers.get("x-filename") or "upload.pdf"), "upload.pdf")
                mode = request.headers.get("x-mode") or "direct"
                persist = (request.headers.get("x-persist") or "1") != "0"
                pages_per = int(request.headers.get("x-pages-per-chapter") or 3)
                pdf_bytes = await request.body()
                if not pdf_bytes or len(pdf_bytes) > MAX_PDF_BYTES:
                    raise ValueError("Invalid or oversized PDF file.")

            extracted = await run_in_threadpool(lambda: extract_chapters_from_pdf(pdf_bytes, filename=filename, pages_per_chapter=pages_per))
            st = get_store()
            if not persist:
                return {"chapter_count": len(extracted), "chapters": [{"title": c.title, "content": c.content, "sourcePages": c.source_pages} for c in extracted]}
            if mode == "review":
                proposals = [
                    st.propose_new_chapter(user["user_id"], c.title, c.content, section_id="pdf-imports", section_title="PDF Imports", source="pdf")
                    for c in extracted
                ]
                return {"proposal_count": len(proposals), "proposals": proposals}
            bulk_items = [{"title": c.title, "content": c.content, "source_pages": c.source_pages} for c in extracted]
            if hasattr(st, "create_chapters_bulk"):
                saved = await run_in_threadpool(
                    lambda: st.create_chapters_bulk(user["user_id"], bulk_items, section_id="pdf-imports", section_title="PDF Imports")
                )
            else:
                saved = [
                    st.create_chapter(user["user_id"], c.title, c.content, section_id="pdf-imports", section_title="PDF Imports", source_pages=c.source_pages)
                    for c in extracted
                ]
            return {"chapter_count": len(saved), "chapters": saved}
        except Exception as exc:
            return _map_exception(exc)

    # ---- Sarvam AI Endpoints (Strictly BYOK per user) ----

    def _chapter_or_body(user_id: str, body: Dict[str, Any]):
        cid = str(body.get("chapter_id") or "").strip()
        if cid:
            ch = get_store().read_chapter(user_id, cid)
            return cid, ch["title"], ch["content"]
        return "", str(body.get("title") or "Untitled"), str(body.get("content") or "")

    @app.get("/api/ai/models")
    async def api_ai_models(refresh: int = 0, user: Dict[str, Any] = Depends(require_user)):
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            return await run_in_threadpool(lambda: _run_with_user_key(key, lambda: list_token_factory_models(refresh=bool(refresh))))
        except MissingApiKeyError:
            return {"source": "curated", "models": TOKEN_FACTORY_MODELS, "cached": True}
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/doc-ai/parse")
    async def api_doc_ai_parse(request: Request, user: Dict[str, Any] = Depends(require_user)):
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            ctype = (request.headers.get("content-type") or "").lower()
            if "application/json" in ctype:
                body = await _json_body(request)
                filename = _sanitize_label(str(body.get("filename") or "upload.pdf"), "upload.pdf")
                lang = str(body.get("language") or "en-IN")
                doc_type = str(body.get("content_type") or "printed")
                pdf_bytes = _decode_b64_payload(str(body.get("data_base64") or ""), MAX_PDF_BYTES, "PDF")
            else:
                filename = _sanitize_label(unquote(request.headers.get("x-filename") or "upload.pdf"), "upload.pdf")
                lang = unquote(request.headers.get("x-language") or "en-IN")
                doc_type = unquote(request.headers.get("x-doc-type") or "printed")
                pdf_bytes = await request.body()
                if not pdf_bytes or len(pdf_bytes) > MAX_PDF_BYTES:
                    raise ValueError("Invalid or oversized PDF file.")
            parsed = await run_in_threadpool(lambda: _run_with_user_key(key, lambda: parse_pdf_with_doc_ai(pdf_bytes, filename=filename, language=lang, content_type=doc_type)))
            proposals = [
                get_store().propose_new_chapter(user["user_id"], c["title"], c["content"], section_id="pdf-imports", section_title="PDF Imports", source="doc-ai")
                for c in (parsed.get("chapters") or [])
            ]
            return {"proposal_count": len(proposals), "proposals": proposals}
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/quiz")
    async def api_ai_quiz(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            cid, title, content = await run_in_threadpool(lambda: _chapter_or_body(user["user_id"], body))
            quiz = await run_in_threadpool(
                lambda: _run_with_user_key(
                    key,
                    lambda: generate_quiz(
                        title, content,
                        num_questions=int(body.get("num_questions") or 5),
                        language=str(body.get("language") or "en-IN"),
                        model=body.get("model"),
                    ),
                )
            )
            saved = await run_in_threadpool(lambda: get_store().save_quiz(user["user_id"], quiz["title"], quiz["questions"], chapter_id=cid))
            return saved
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/propose-edit")
    async def api_ai_propose_edit(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            cid, title, content = await run_in_threadpool(lambda: _chapter_or_body(user["user_id"], body))
            proposal_data = await run_in_threadpool(
                lambda: _run_with_user_key(
                    key,
                    lambda: propose_chapter_edit(title, content, str(body.get("instruction") or ""), model=body.get("model")),
                )
            )
            if cid:
                return await run_in_threadpool(
                    lambda: get_store().propose_chapter_edit(
                        user["user_id"], cid, proposal_data["proposed_content"],
                        proposal_data["summary"], proposal_data.get("rationale", ""),
                        kind="edit", source="sarvam", base_sha256=proposal_data.get("base_sha256"),
                    )
                )
            return proposal_data
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/translate")
    async def api_ai_translate(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            cid, title, content = await run_in_threadpool(lambda: _chapter_or_body(user["user_id"], body))
            res = await run_in_threadpool(
                lambda: _run_with_user_key(
                    key,
                    lambda: translate_chapter(
                        title, content,
                        target_language=str(body.get("target_language") or "hi-IN"),
                        source_language=str(body.get("source_language") or "auto"),
                        style=str(body.get("style") or "formal"),
                        force_refresh=bool(body.get("force_refresh", False)),
                    ),
                )
            )
            if body.get("create_pr") and cid:
                return await run_in_threadpool(
                    lambda: get_store().propose_chapter_edit(
                        user["user_id"], cid, res["proposed_content"],
                        res["summary"], res.get("rationale", ""),
                        kind="translation", source="sarvam-translate", base_sha256=res.get("base_sha256"),
                    )
                )
            return res
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/explain")
    async def api_ai_explain(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            _cid, title, content = await run_in_threadpool(lambda: _chapter_or_body(user["user_id"], body))
            return await run_in_threadpool(
                lambda: _run_with_user_key(
                    key,
                    lambda: explain_chapter(
                        title, content,
                        language=str(body.get("language") or "hi-IN"),
                        focus=str(body.get("focus") or ""),
                        model=body.get("model"),
                        force_refresh=bool(body.get("force_refresh", False)),
                    ),
                )
            )
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/tts")
    async def api_ai_tts(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            return await run_in_threadpool(
                lambda: _run_with_user_key(
                    key,
                    lambda: synthesize_speech(
                        str(body.get("text") or ""),
                        language=str(body.get("language") or "en-IN"),
                        speaker=str(body.get("speaker") or ""),
                        pace=float(body.get("pace") or 1.0),
                        dict_id=str(body.get("dict_id") or ""),
                    ),
                )
            )
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/tts-chunks")
    async def api_ai_tts_chunks(request: Request, _user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        chunks = chunk_text(str(body.get("text") or ""), limit=MAX_TTS_CHARS, strip_markdown=True)
        return {"count": len(chunks), "chunks": chunks}

    @app.post("/api/ai/grade-recall")
    async def api_ai_grade_recall(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            _cid, title, content = await run_in_threadpool(lambda: _chapter_or_body(user["user_id"], body))
            return await run_in_threadpool(
                lambda: _run_with_user_key(
                    key,
                    lambda: grade_spoken_answer(
                        title, content,
                        str(body.get("answer") or ""),
                        question=str(body.get("question") or ""),
                        language=str(body.get("language") or "en-IN"),
                        model=body.get("model"),
                    ),
                )
            )
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/prism/classify-note")
    async def api_prism_classify(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            return await run_in_threadpool(lambda: _run_with_user_key(key, lambda: prism_classify_note(str(body.get("text") or ""))))
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/prism/triage-chapter")
    async def api_prism_triage(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            _cid, title, content = await run_in_threadpool(lambda: _chapter_or_body(user["user_id"], body))
            return await run_in_threadpool(lambda: _run_with_user_key(key, lambda: prism_triage_chapter(title, content)))
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/prism/review-pr")
    async def api_prism_review_pr(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            pr_id = str(body.get("id") or body.get("proposal_id") or "").strip()
            if pr_id:
                pr = await run_in_threadpool(lambda: get_store().get_proposal(user["user_id"], pr_id))
                summary, rationale, rows = pr["summary"], pr["rationale"], (pr.get("diff") or {}).get("rows") or []
            else:
                summary = str(body.get("summary") or "")
                rationale = str(body.get("rationale") or "")
                rows = body.get("diff_rows") or []
            return await run_in_threadpool(lambda: _run_with_user_key(key, lambda: prism_review_proposal(summary, rationale, rows)))
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/voice-tutor")
    async def api_voice_tutor(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            _cid, title, content = await run_in_threadpool(lambda: _chapter_or_body(user["user_id"], body))
            return await run_in_threadpool(
                lambda: _run_with_user_key(
                    key,
                    lambda: voice_tutor_turn(
                        title, content,
                        str(body.get("user_text") or body.get("message") or ""),
                        history=body.get("history") or [],
                        language=str(body.get("language") or "en-IN"),
                        model=body.get("model"),
                        synthesize=bool(body.get("synthesize", body.get("speak", True))),
                        speaker=str(body.get("speaker") or "") or None,
                        pace=float(body.get("pace") or 1.0),
                        dict_id=str(body.get("dict_id") or "") or None,
                    ),
                )
            )
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.get("/api/ai/studio/pronunciations")
    async def api_list_pronunciations(user: Dict[str, Any] = Depends(require_user)):
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            return await run_in_threadpool(lambda: _run_with_user_key(key, list_pronunciation_dicts))
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/studio/pronunciations")
    async def api_create_pronunciation(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            return await run_in_threadpool(
                lambda: _run_with_user_key(
                    key,
                    lambda: create_pronunciation_dict(
                        str(body.get("language") or body.get("language_code") or "hi-IN"),
                        body.get("pronunciations") or body.get("entries") or {},
                    ),
                )
            )
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/studio/pronunciations/delete")
    async def api_delete_pronunciation(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            return await run_in_threadpool(lambda: _run_with_user_key(key, lambda: delete_pronunciation_dict(str(body.get("dict_id") or ""))))
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/identify")
    async def api_identify(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            cid = str(body.get("chapter_id") or "").strip()
            text = str(body.get("text") or "")
            res = await run_in_threadpool(lambda: _run_with_user_key(key, lambda: identify_text_language(text)))
            if cid:
                await run_in_threadpool(lambda: get_store().set_chapter_language(user["user_id"], cid, res.get("language_label", "")))
            return res
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/transliterate")
    async def api_transliterate(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            return await run_in_threadpool(
                lambda: _run_with_user_key(
                    key,
                    lambda: transliterate_text(
                        str(body.get("text") or ""),
                        source_language=str(body.get("source_language") or "auto"),
                        target_language=str(body.get("target_language") or "hi-IN"),
                    ),
                )
            )
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/stt")
    async def api_stt(request: Request, user: Dict[str, Any] = Depends(require_user)):
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            ctype = (request.headers.get("content-type") or "").lower()
            if "application/json" in ctype:
                body = await _json_body(request)
                filename = _sanitize_label(str(body.get("filename") or "audio.webm"), "audio.webm")
                lang = str(body.get("language") or "auto")
                mode = str(body.get("mode") or "transcribe")
                audio_bytes = _decode_b64_payload(str(body.get("data_base64") or ""), MAX_AUDIO_BYTES, "Audio")
            else:
                filename = _sanitize_label(unquote(request.headers.get("x-filename") or "audio.webm"), "audio.webm")
                lang = unquote(request.headers.get("x-language") or "auto")
                mode = unquote(request.headers.get("x-mode") or "transcribe")
                audio_bytes = await request.body()
                if not audio_bytes or len(audio_bytes) > MAX_AUDIO_BYTES:
                    raise ValueError("Invalid or oversized audio file.")
            return await run_in_threadpool(lambda: _run_with_user_key(key, lambda: transcribe_audio(audio_bytes, filename=filename, language=lang, mode=mode)))
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    @app.post("/api/ai/dictate")
    async def api_dictate(request: Request, user: Dict[str, Any] = Depends(require_user)):
        try:
            key = await run_in_threadpool(lambda: _require_user_sarvam_key(user["user_id"]))
            ctype = (request.headers.get("content-type") or "").lower()
            if "application/json" in ctype:
                body = await _json_body(request)
                filename = _sanitize_label(str(body.get("filename") or "note.webm"), "note.webm")
                lang = str(body.get("language") or "auto")
                cleanup = str(body.get("style_preset") or body.get("cleanup") or "clean")
                cid = str(body.get("chapter_id") or "").strip()
                audio_bytes = _decode_b64_payload(str(body.get("data_base64") or ""), MAX_AUDIO_BYTES, "Audio")
            else:
                filename = _sanitize_label(unquote(request.headers.get("x-filename") or "note.webm"), "note.webm")
                lang = unquote(request.headers.get("x-language") or "auto")
                cleanup = unquote(request.headers.get("x-preset") or request.headers.get("x-cleanup") or "clean")
                cid = unquote(request.headers.get("x-chapter-id") or "").strip()
                audio_bytes = await request.body()
                if not audio_bytes or len(audio_bytes) > MAX_AUDIO_BYTES:
                    raise ValueError("Invalid or oversized audio file.")
            ch_content = ""
            if cid:
                ch_content = (await run_in_threadpool(lambda: get_store().read_chapter(user["user_id"], cid)))["content"]
            return await run_in_threadpool(
                lambda: _run_with_user_key(
                    key,
                    lambda: dictate_study_note(audio_bytes, filename=filename, language=lang, style_preset=cleanup, chapter_content=ch_content),
                )
            )
        except HTTPException:
            raise
        except Exception as exc:
            return _map_exception(exc)

    # ---- Per-User Remote MCP (JSON-RPC 2.0 over HTTP, Bearer token) ----

    @app.post("/api/mcp")
    async def api_remote_mcp(request: Request, user: Dict[str, Any] = Depends(require_user)):
        body = await _json_body(request)
        uid = user["user_id"]
        reply = await run_in_threadpool(
            lambda: handle_mcp_request(
                body,
                store=get_store(),
                user_id=uid,
                get_user_key=lambda: _require_user_sarvam_key(uid),
            )
        )
        if reply is None:
            return Response(status_code=204)
        return JSONResponse(status_code=200, content=reply)

    # ---- Static SPA ----

    @app.get("/{full_path:path}")
    async def serve_static(full_path: str):
        if full_path.startswith("api/"):
            return _error_response(404, "API route not found.")
        rel = (full_path or "index.html").lstrip("/")
        candidate = (STATIC_DIR / rel).resolve()
        if candidate.is_relative_to(STATIC_DIR.resolve()) and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(STATIC_DIR / "index.html")

    return app


def json_from_resp(resp: JSONResponse) -> Dict[str, Any]:
    import json
    try:
        return json.loads(resp.body.decode("utf-8"))
    except Exception:
        return {"error": "Request failed."}


app = create_app()
