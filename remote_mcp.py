import json
from typing import Any, Callable, Dict, List, Optional

import ai_cache
import sarvam_service
from sarvam_extensions import prism_classify_note, prism_triage_chapter
from sarvam_service import (
    MissingApiKeyError,
    explain_chapter,
    generate_quiz,
    identify_text_language,
    translate_chapter,
    transliterate_text,
)

REMOTE_MCP_TOOLS: List[Dict[str, Any]] = [
    {"name": "list_chapters", "description": "List all chapters in your private Recall workspace.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "read_chapter", "description": "Read full Markdown content of one of your chapters.", "inputSchema": {"type": "object", "properties": {"chapter_id": {"type": "string"}}, "required": ["chapter_id"]}},
    {"name": "search_recall", "description": "Full-text search across your chapters, notes, quizzes, and PRs.", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["query"]}},
    {"name": "get_study_context", "description": "Get compact summary of your chapters, pending PRs, notes, and quizzes.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_proposals", "description": "List your pull-request proposals (optionally filtered by status).", "inputSchema": {"type": "object", "properties": {"status": {"type": "string"}}}},
    {"name": "get_proposal", "description": "Inspect one of your proposals and its line diff.", "inputSchema": {"type": "object", "properties": {"proposal_id": {"type": "string"}}, "required": ["proposal_id"]}},
    {"name": "propose_chapter_edit", "description": "Create a reviewable PR editing one of your chapters (never overwrites directly).", "inputSchema": {"type": "object", "properties": {"chapter_id": {"type": "string"}, "proposed_content": {"type": "string"}, "summary": {"type": "string"}, "rationale": {"type": "string"}}, "required": ["chapter_id", "proposed_content", "summary"]}},
    {"name": "propose_new_chapter", "description": "Create a reviewable PR proposing a new chapter in your workspace.", "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}, "content": {"type": "string"}, "section_id": {"type": "string"}, "section_title": {"type": "string"}}, "required": ["title", "content"]}},
    {"name": "add_note", "description": "Add a study note (Note/Goal/Mistake) to your private Notes Log.", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}, "tag": {"type": "string"}, "chapter_id": {"type": "string"}, "chapter_title": {"type": "string"}}, "required": ["text"]}},
    {"name": "sarvam_generate_quiz", "description": "Generate and save an MCQ quiz using your personal Sarvam API key.", "inputSchema": {"type": "object", "properties": {"chapter_id": {"type": "string"}, "num_questions": {"type": "integer"}, "language": {"type": "string"}}, "required": ["chapter_id"]}},
    {"name": "sarvam_translate_pr", "description": "Translate a chapter as a reviewable PR using your personal Sarvam API key.", "inputSchema": {"type": "object", "properties": {"chapter_id": {"type": "string"}, "target_language": {"type": "string"}, "style": {"type": "string"}}, "required": ["chapter_id", "target_language"]}},
    {"name": "sarvam_explain_chapter", "description": "Explain a chapter in your chosen language using your personal Sarvam API key.", "inputSchema": {"type": "object", "properties": {"chapter_id": {"type": "string"}, "language": {"type": "string"}, "focus": {"type": "string"}}, "required": ["chapter_id"]}},
    {"name": "sarvam_detect_language", "description": "Detect language/script using your personal Sarvam API key.", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "sarvam_transliterate", "description": "Transliterate text using your personal Sarvam API key.", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}, "source_language": {"type": "string"}, "target_language": {"type": "string"}}, "required": ["text", "target_language"]}},
    {"name": "sarvam_prism_triage", "description": "Triage chapter difficulty and study mode with Sarvam Prism.", "inputSchema": {"type": "object", "properties": {"chapter_id": {"type": "string"}}, "required": ["chapter_id"]}},
    {"name": "sarvam_prism_classify_note", "description": "Classify a study note tag with Sarvam Prism.", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
]


def _text_result(payload: Any, *, is_error: bool = False) -> Dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _call_tool(
    store: Any,
    user_id: str,
    get_user_key: Callable[[], Optional[str]],
    name: str,
    args: Dict[str, Any],
) -> Dict[str, Any]:
    if name == "list_chapters":
        return _text_result(store.list_chapters(user_id))
    if name == "read_chapter":
        return _text_result(store.read_chapter(user_id, str(args.get("chapter_id") or "")))
    if name == "search_recall":
        return _text_result(store.search_all(user_id, str(args.get("query") or ""), int(args.get("limit") or 6)))
    if name == "get_study_context":
        book = store.get_book(user_id)
        return _text_result({
            "chapters": [{"id": c["id"], "title": c["title"], "section": c.get("sectionTitle")} for s in book["sections"] for c in s["chapters"]],
            "pendingProposals": [{"id": p["id"], "summary": p["summary"], "chapterId": p["chapterId"]} for p in book["proposals"] if p["status"] == "pending"],
            "noteCount": len(book["notes"]),
            "quizCount": len(book["quizzes"]),
        })
    if name == "list_proposals":
        status_filter = str(args.get("status") or "").strip().lower()
        prs = store.get_book(user_id)["proposals"]
        if status_filter:
            prs = [p for p in prs if p.get("status") == status_filter]
        return _text_result(prs)
    if name == "get_proposal":
        return _text_result(store.get_proposal(user_id, str(args.get("proposal_id") or "")))
    if name == "propose_chapter_edit":
        pr = store.propose_chapter_edit(
            user_id,
            str(args.get("chapter_id") or ""),
            str(args.get("proposed_content") or ""),
            str(args.get("summary") or "MCP edit proposal"),
            str(args.get("rationale") or "Proposed via remote MCP."),
            kind="edit",
            source="mcp",
        )
        return _text_result(pr)
    if name == "propose_new_chapter":
        pr = store.propose_new_chapter(
            user_id,
            str(args.get("title") or "Untitled Chapter"),
            str(args.get("content") or ""),
            section_id=str(args.get("section_id") or "general"),
            section_title=str(args.get("section_title") or "General"),
            source="mcp",
        )
        return _text_result(pr)
    if name == "add_note":
        note = store.add_note(
            user_id,
            str(args.get("text") or ""),
            tag=str(args.get("tag") or "Note"),
            chapter_id=str(args.get("chapter_id") or ""),
            chapter_title=str(args.get("chapter_title") or "General"),
        )
        return _text_result(note)

    if name.startswith("sarvam_"):
        key = get_user_key()
        if not key:
            raise MissingApiKeyError("No Sarvam API key saved for your account. Add your key in Settings.")
        with ai_cache.disable_global_cache(), sarvam_service.use_api_key(key, strict=True):
            if name == "sarvam_generate_quiz":
                ch = store.read_chapter(user_id, str(args.get("chapter_id") or ""))
                quiz = generate_quiz(ch["title"], ch["content"], num_questions=int(args.get("num_questions") or 5), language=str(args.get("language") or "en-IN"))
                return _text_result(store.save_quiz(user_id, quiz["title"], quiz["questions"], chapter_id=ch["id"]))
            if name == "sarvam_translate_pr":
                ch = store.read_chapter(user_id, str(args.get("chapter_id") or ""))
                tr = translate_chapter(ch["title"], ch["content"], target_language=str(args.get("target_language") or "hi-IN"), style=str(args.get("style") or "code-mixed"))
                pr = store.propose_chapter_edit(user_id, ch["id"], tr["proposed_content"], tr["summary"], tr.get("rationale", ""), kind="translation", source="mcp-translate", base_sha256=tr.get("base_sha256"))
                return _text_result(pr)
            if name == "sarvam_explain_chapter":
                ch = store.read_chapter(user_id, str(args.get("chapter_id") or ""))
                return _text_result(explain_chapter(ch["title"], ch["content"], language=str(args.get("language") or "hi-IN"), focus=str(args.get("focus") or "")))
            if name == "sarvam_detect_language":
                return _text_result(identify_text_language(str(args.get("text") or "")))
            if name == "sarvam_transliterate":
                return _text_result(transliterate_text(str(args.get("text") or ""), source_language=str(args.get("source_language") or "auto"), target_language=str(args.get("target_language") or "hi-IN")))
            if name == "sarvam_prism_triage":
                ch = store.read_chapter(user_id, str(args.get("chapter_id") or ""))
                return _text_result(prism_triage_chapter(ch["title"], ch["content"]))
            if name == "sarvam_prism_classify_note":
                return _text_result(prism_classify_note(str(args.get("text") or "")))

    raise ValueError(f"Unknown MCP tool: {name}")


def handle_mcp_request(
    msg: Dict[str, Any],
    *,
    store: Any,
    user_id: str,
    get_user_key: Callable[[], Optional[str]],
) -> Optional[Dict[str, Any]]:
    req_id = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "recall-remote", "version": "2.0.0"},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": REMOTE_MCP_TOOLS}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        try:
            res = _call_tool(store, user_id, get_user_key, name, args)
            return {"jsonrpc": "2.0", "id": req_id, "result": res}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "result": _text_result(str(exc), is_error=True)}

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }
