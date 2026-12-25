import base64
import json
import mimetypes
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict
from urllib.parse import parse_qs, unquote, urlparse

import recall_store as store
from diff_utils import compute_line_diff
from document_ai_service import parse_pdf_with_doc_ai
from env_config import has_api_key
from mcp_server import TOOLS as MCP_TOOLS
from pdf_service import MAX_PDF_BYTES, extract_chapters_from_pdf
from sarvam_service import (
    MAX_AUDIO_BYTES,
    MAX_TTS_CHARS,
    MODEL_NAME,
    STT_MODEL,
    SUPPORTED_LANGUAGES,
    TRANSLATE_MODEL,
    TRANSLATE_STYLES,
    TTS_MODEL,
    TTS_VOICES,
    chunk_text,
    explain_chapter,
    generate_quiz,
    grade_spoken_answer,
    identify_text_language,
    propose_chapter_edit,
    synthesize_speech,
    transcribe_audio,
    translate_chapter,
    transliterate_text,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_JSON_BYTES = 22 * 1024 * 1024


class RecallHandler(BaseHTTPRequestHandler):
    server_version = "RecallHTTP/2.0"

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[recall] {self.address_string()} - {format % args}")

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            raise ValueError("Request body is empty.")
        if length > MAX_JSON_BYTES:
            raise ValueError("Request body exceeds allowed size.")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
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
        if target.suffix == ".js":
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
        self.send_header("Cache-Control", "no-cache" if target.name == "sw.js" else "public, max-age=60")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        try:
            if path == "/api/health":
                languages = [{"code": code, "label": info["label"]} for code, info in SUPPORTED_LANGUAGES.items()]
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "model": MODEL_NAME,
                        "tts_model": TTS_MODEL,
                        "translate_model": TRANSLATE_MODEL,
                        "stt_model": STT_MODEL,
                        "products": [
                            f"Chat ({MODEL_NAME})",
                            f"TTS ({TTS_MODEL})",
                            f"Translate ({TRANSLATE_MODEL})",
                            f"STT ({STT_MODEL})",
                            "Language ID & Transliterate",
                            "Document AI (parse)",
                        ],
                        "mcp_tools": len(MCP_TOOLS),
                        "chapter_count": len(store.list_chapters()),
                        "pending_proposals": len(store.list_proposals(status="pending")),
                        "api_key_configured": has_api_key(),
                        "languages": languages,
                        "voices": TTS_VOICES,
                        "translate_styles": [{"code": k, "label": v["label"]} for k, v in TRANSLATE_STYLES.items()],
                    },
                )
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
                self._send_json(HTTPStatus.OK, store.search_recall(query))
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
        try:
            if path == "/api/chapters":
                body = self._read_json()
                created = store.create_chapter(
                    title=str(body.get("title", "Untitled Chapter")),
                    content=str(body.get("content", "")),
                    section_id=str(body.get("section_id", "general")),
                    section_title=body.get("section_title"),
                    source_pages=str(body.get("source_pages", "Manual Notes")),
                )
                self._send_json(HTTPStatus.CREATED, created)
            elif path == "/api/chapters/update":
                body = self._read_json()
                updated = store.update_chapter(
                    chapter_id=str(body.get("id", "")),
                    title=body.get("title"),
                    content=body.get("content"),
                )
                self._send_json(HTTPStatus.OK, updated)
            elif path == "/api/chapters/delete":
                body = self._read_json()
                self._send_json(HTTPStatus.OK, store.delete_chapter(str(body.get("id", ""))))
            elif path == "/api/reviews/update":
                body = self._read_json()
                updated = store.update_proposal_draft(
                    proposal_id=str(body.get("id", "")),
                    proposed_content=str(body.get("proposed_content", "")),
                    summary=body.get("summary"),
                )
                self._send_json(HTTPStatus.OK, updated)
            elif path == "/api/reviews/merge":
                body = self._read_json()
                self._send_json(HTTPStatus.OK, store.merge_proposal(str(body.get("id", "")), force=bool(body.get("force", False))))
            elif path == "/api/reviews/reject":
                body = self._read_json()
                self._send_json(HTTPStatus.OK, store.reject_proposal(str(body.get("id", ""))))
            elif path == "/api/reviews/revert":
                body = self._read_json()
                self._send_json(HTTPStatus.OK, store.revert_proposal(str(body.get("id", ""))))
            elif path == "/api/notes":
                body = self._read_json()
                note = store.add_note(
                    text=str(body.get("text", "")),
                    tag=str(body.get("tag", "Note")),
                    chapter_id=str(body.get("chapter_id", "")),
                    chapter_title=str(body.get("chapter_title", "")),
                    pinned=bool(body.get("pinned", False)),
                )
                self._send_json(HTTPStatus.CREATED, note)
            elif path == "/api/notes/pin":
                body = self._read_json()
                self._send_json(HTTPStatus.OK, store.toggle_note_pin(str(body.get("id", ""))))
            elif path == "/api/notes/delete":
                body = self._read_json()
                self._send_json(HTTPStatus.OK, store.delete_note(str(body.get("id", ""))))
            elif path == "/api/pomodoro/log":
                body = self._read_json()
                pomo = store.log_pomodoro_session(
                    chapter_title=str(body.get("chapter_title", "Study Session")),
                    minutes=int(body.get("minutes", 25)),
                    chapter_id=str(body.get("chapter_id", "")),
                )
                self._send_json(HTTPStatus.OK, pomo)
            elif path == "/api/pomodoro/settings":
                body = self._read_json()
                current = store.load_pomodoro()
                current["settings"] = {**current["settings"], **(body.get("settings") or {})}
                self._send_json(HTTPStatus.OK, store.save_pomodoro(current))
            elif path == "/api/quizzes/score":
                body = self._read_json()
                updated = store.record_quiz_score(
                    quiz_id=str(body.get("id", "")),
                    score=int(body.get("score", 0)),
                    total=int(body.get("total", 0)),
                )
                self._send_json(HTTPStatus.OK, updated)
            elif path == "/api/quizzes/delete":
                body = self._read_json()
                self._send_json(HTTPStatus.OK, store.delete_quiz(str(body.get("id", ""))))
            elif path == "/api/pdf/parse":
                self._handle_pdf_parse()
            elif path == "/api/ai/doc-ai/parse":
                self._handle_doc_ai_parse()
            elif path == "/api/ai/quiz":
                body = self._read_json()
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
                quiz_data = generate_quiz(title, content, num_questions=num_questions, language=language)
                saved = store.save_quiz(quiz_data.get("title") or f"{title} Quiz", quiz_data["questions"], chapter_id=chapter_id, language=language)
                self._send_json(HTTPStatus.OK, saved)
            elif path == "/api/ai/propose-edit":
                body = self._read_json()
                chapter_id = str(body.get("chapter_id", "")).strip()
                title = str(body.get("title", "")).strip() or "Untitled Chapter"
                content = str(body.get("content", "")).strip()
                instruction = str(body.get("instruction", ""))
                base_sha = None
                if chapter_id:
                    ch = store.read_chapter(chapter_id)
                    title = ch["title"]
                    content = ch["content"]
                    base_sha = ch["base_sha256"]
                if not content:
                    raise ValueError("Chapter content is required.")
                result = propose_chapter_edit(title, content, instruction)
                if chapter_id:
                    saved_pr = store.propose_chapter_edit(
                        chapter_id=chapter_id,
                        proposed_content=result["proposed_content"],
                        summary=result["summary"],
                        rationale=result["rationale"],
                        base_sha256=base_sha,
                        source=MODEL_NAME,
                    )
                    self._send_json(HTTPStatus.OK, saved_pr)
                else:
                    self._send_json(HTTPStatus.OK, result)
            elif path == "/api/ai/translate":
                body = self._read_json()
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
                result = translate_chapter(title, content, target_language=target_language, source_language=source_language, style=style)
                if chapter_id and create_pr:
                    saved_pr = store.propose_chapter_edit(
                        chapter_id=chapter_id,
                        proposed_content=result["proposed_content"],
                        summary=result["summary"],
                        rationale=result["rationale"],
                        base_sha256=base_sha,
                        source=result["model"],
                    )
                    self._send_json(HTTPStatus.OK, saved_pr)
                else:
                    self._send_json(HTTPStatus.OK, result)
            elif path == "/api/ai/explain":
                body = self._read_json()
                title = str(body.get("title", "")).strip() or "Untitled Chapter"
                content = str(body.get("content", "")).strip()
                chapter_id = str(body.get("chapter_id", "")).strip()
                if not content and chapter_id:
                    ch = store.read_chapter(chapter_id)
                    title = ch["title"]
                    content = ch["content"]
                language = str(body.get("language", "en-IN"))
                focus = str(body.get("focus", ""))
                if not content:
                    raise ValueError("Chapter content is required.")
                self._send_json(HTTPStatus.OK, explain_chapter(title, content, language=language, focus=focus))
            elif path == "/api/ai/tts":
                body = self._read_json()
                text = str(body.get("text", "")).strip()
                language = str(body.get("language", "en-IN"))
                speaker = body.get("speaker")
                pace = float(body.get("pace", 1.0))
                if not text:
                    raise ValueError("Text is required.")
                self._send_json(HTTPStatus.OK, synthesize_speech(text, language=language, speaker=speaker, pace=pace))
            elif path == "/api/ai/tts-chunks":
                body = self._read_json()
                text = str(body.get("text", "")).strip()
                chunks = chunk_text(text, limit=MAX_TTS_CHARS, strip_markdown=True)
                self._send_json(HTTPStatus.OK, {"chunks": chunks, "count": len(chunks)})
            elif path == "/api/ai/grade-recall":
                body = self._read_json()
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
                )
                self._send_json(HTTPStatus.OK, result)
            elif path == "/api/ai/identify":
                body = self._read_json()
                text = str(body.get("text", "")).strip()
                chapter_id = str(body.get("chapter_id", "")).strip()
                result = identify_text_language(text)
                if chapter_id:
                    label = f"{result['language_label']} ({result['script_code']})" if result.get("script_code") else result["language_label"]
                    store.update_chapter(chapter_id, detected_language=label)
                self._send_json(HTTPStatus.OK, result)
            elif path == "/api/ai/transliterate":
                body = self._read_json()
                text = str(body.get("text", "")).strip()
                source_language = str(body.get("source_language", "hi-IN"))
                target_language = str(body.get("target_language", "en-IN"))
                self._send_json(HTTPStatus.OK, transliterate_text(text, source_language=source_language, target_language=target_language))
            elif path == "/api/ai/stt":
                self._handle_stt()
            elif path == "/api/diff":
                body = self._read_json()
                self._send_json(HTTPStatus.OK, compute_line_diff(str(body.get("original", "")), str(body.get("proposed", ""))))
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint not found."})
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
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > MAX_PDF_BYTES:
                raise ValueError("PDF must be between 1 byte and 15 MB.")
            raw_pdf = self.rfile.read(length)
            filename = unquote(self.headers.get("X-Filename", "document.pdf"))
            pages_per_chapter = int(self.headers.get("X-Pages-Per-Chapter", "3") or 3)
            mode = unquote(self.headers.get("X-Mode", "direct"))
            section_title = unquote(self.headers.get("X-Section-Title", "PDF Imports"))
            section_id = unquote(self.headers.get("X-Section-Id", "pdf-imports"))
        else:
            body = self._read_json()
            encoded = str(body.get("data_base64", "")).strip()
            if not encoded:
                raise ValueError("Missing PDF data.")
            if "," in encoded and encoded.startswith("data:"):
                encoded = encoded.split(",", 1)[1]
            if len(encoded) > (MAX_PDF_BYTES * 4 // 3) + 4:
                raise ValueError("PDF exceeds the 15 MB limit.")
            try:
                raw_pdf = base64.b64decode(encoded, validate=True)
            except Exception as exc:
                raise ValueError("Invalid base64 PDF payload.") from exc
            filename = str(body.get("filename", "document.pdf"))
            pages_per_chapter = int(body.get("pages_per_chapter", 3))
            mode = str(body.get("mode", "direct"))
            section_id = str(body.get("section_id", "pdf-imports"))
            section_title = str(body.get("section_title", "PDF Imports"))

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
        if content_type.startswith("application/json"):
            body = self._read_json()
            encoded = str(body.get("data_base64", "")).strip()
            if not encoded:
                raise ValueError("Missing audio data.")
            if "," in encoded and encoded.startswith("data:"):
                encoded = encoded.split(",", 1)[1]
            if len(encoded) > (MAX_AUDIO_BYTES * 4 // 3) + 4:
                raise ValueError("Audio exceeds the 10 MB limit.")
            try:
                audio_bytes = base64.b64decode(encoded, validate=True)
            except Exception as exc:
                raise ValueError("Invalid base64 audio payload.") from exc
            filename = str(body.get("filename", "note.webm"))
            language = str(body.get("language", "unknown"))
            mode = str(body.get("mode", "transcribe"))
        else:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > MAX_AUDIO_BYTES:
                raise ValueError("Audio must be between 1 byte and 10 MB.")
            audio_bytes = self.rfile.read(length)
            filename = unquote(self.headers.get("X-Filename", "note.webm"))
            language = unquote(self.headers.get("X-Language", "unknown"))
            mode = unquote(self.headers.get("X-Mode", "transcribe"))

        self._send_json(HTTPStatus.OK, transcribe_audio(audio_bytes, filename=filename, language=language, mode=mode))

    def _handle_doc_ai_parse(self) -> None:
        content_type = (self.headers.get("Content-Type") or "").lower()
        mode = "review"
        doc_language = "en-IN"
        doc_kind = "printed"
        section_id = "doc-ai-imports"
        section_title = "Doc AI Imports"
        if content_type.startswith("application/pdf"):
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > MAX_PDF_BYTES:
                raise ValueError("PDF must be between 1 byte and 15 MB.")
            raw_pdf = self.rfile.read(length)
            filename = unquote(self.headers.get("X-Filename", "document.pdf"))
            doc_language = unquote(self.headers.get("X-Language", "en-IN"))
            doc_kind = unquote(self.headers.get("X-Doc-Type", "printed"))
            mode = unquote(self.headers.get("X-Mode", "review"))
            section_title = unquote(self.headers.get("X-Section-Title", "Doc AI Imports"))
            section_id = unquote(self.headers.get("X-Section-Id", "doc-ai-imports"))
        else:
            body = self._read_json()
            encoded = str(body.get("data_base64", "")).strip()
            if not encoded:
                raise ValueError("Missing PDF data.")
            if "," in encoded and encoded.startswith("data:"):
                encoded = encoded.split(",", 1)[1]
            if len(encoded) > (MAX_PDF_BYTES * 4 // 3) + 4:
                raise ValueError("PDF exceeds the 15 MB limit.")
            try:
                raw_pdf = base64.b64decode(encoded, validate=True)
            except Exception as exc:
                raise ValueError("Invalid base64 PDF payload.") from exc
            filename = str(body.get("filename", "document.pdf"))
            doc_language = str(body.get("language", "en-IN"))
            doc_kind = str(body.get("content_type", "printed"))
            mode = str(body.get("mode", "review"))
            section_id = str(body.get("section_id", "doc-ai-imports"))
            section_title = str(body.get("section_title", "Doc AI Imports"))

        parsed = parse_pdf_with_doc_ai(raw_pdf, filename=filename, language=doc_language, content_type=doc_kind)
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
            self._send_json(HTTPStatus.OK, {**parsed, "mode": "direct", "chapters": saved, "chapter_count": len(saved)})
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
        self._send_json(HTTPStatus.OK, {**parsed, "mode": "review", "proposal_count": len(queued), "proposals": queued})


def run_server(host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    store.ensure_layout()
    return ThreadingHTTPServer((host, port), RecallHandler)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "127.0.0.1")
    httpd = run_server(host, port)
    print(f"Recall running at http://{host}:{port} (model: {MODEL_NAME}, MCP tools: {len(MCP_TOOLS)})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Recall.")
        httpd.server_close()
