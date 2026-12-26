import base64
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import recall_store as store
from document_ai_service import parse_pdf_with_doc_ai
from pdf_service import extract_chapters_from_pdf
from sarvam_review import ask_sarvam
from sarvam_extensions import (
    dictate_study_note,
    list_pronunciation_dicts,
    prism_classify_note,
    prism_triage_chapter,
    voice_tutor_turn,
)
from sarvam_service import (
    explain_chapter,
    generate_quiz,
    grade_spoken_answer,
    identify_text_language,
    list_token_factory_models,
    synthesize_speech,
    transcribe_audio,
    translate_chapter,
    transliterate_text,
)

AUDIO_OUT_DIR = store.ROOT_DIR / "audio"

SERVER_INFO = {"name": "recall", "version": "1.0.0"}
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "list_chapters",
        "description": "List all sections and chapters in Recall with word counts, languages, and pending PR counts.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "read_chapter",
        "description": "Read a chapter's Markdown content and base_sha256 before proposing edits.",
        "inputSchema": {
            "type": "object",
            "properties": {"chapter_id": {"type": "string", "description": "Relative chapter ID from list_chapters"}},
            "required": ["chapter_id"],
        },
    },
    {
        "name": "search_recall",
        "description": "Full-text search across Recall chapters, notes, and saved quizzes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 12},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_study_context",
        "description": "Return recent notes, pinned goals, mistakes, Pomodoro stats, quiz scores, and pending PR count.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_proposals",
        "description": "List Pull Request proposals in Recall's review queue.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["all", "pending", "approved", "rejected", "reverted"], "default": "all"},
                "chapter_id": {"type": "string"},
            },
        },
    },
    {
        "name": "get_proposal",
        "description": "Inspect one PR proposal including unified line diff, conflict status, and revertability.",
        "inputSchema": {
            "type": "object",
            "properties": {"proposal_id": {"type": "string"}},
            "required": ["proposal_id"],
        },
    },
    {
        "name": "propose_replace_snippet",
        "description": "Proposal-only surgical replacement inside a chapter. Never modifies the live chapter until approved in the UI.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chapter_id": {"type": "string"},
                "find_text": {"type": "string"},
                "replace_text": {"type": "string"},
                "summary": {"type": "string"},
                "rationale": {"type": "string"},
                "base_sha256": {"type": "string"},
            },
            "required": ["chapter_id", "find_text", "replace_text", "summary"],
        },
    },
    {
        "name": "propose_append_section",
        "description": "Proposal-only append of a Markdown section (examples, Q&A, takeaways) to an existing chapter.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chapter_id": {"type": "string"},
                "markdown_block": {"type": "string"},
                "summary": {"type": "string"},
                "rationale": {"type": "string"},
                "base_sha256": {"type": "string"},
            },
            "required": ["chapter_id", "markdown_block", "summary"],
        },
    },
    {
        "name": "propose_chapter_edit",
        "description": "Proposal-only full chapter rewrite queued in Pull Requests for user approval.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chapter_id": {"type": "string"},
                "proposed_content": {"type": "string"},
                "summary": {"type": "string"},
                "rationale": {"type": "string"},
                "base_sha256": {"type": "string"},
            },
            "required": ["chapter_id", "proposed_content", "summary"],
        },
    },
    {
        "name": "propose_new_chapter",
        "description": "Queue a new Markdown chapter inside an existing or new section as a Pull Request.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "content": {"type": "string"},
                "section_id": {"type": "string", "default": "general"},
                "section_title": {"type": "string"},
                "summary": {"type": "string"},
                "rationale": {"type": "string"},
            },
            "required": ["title", "content"],
        },
    },
    {
        "name": "propose_new_section",
        "description": "Queue a new collapsible section and its first Markdown chapter as a Pull Request.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "section_title": {"type": "string"},
                "chapter_title": {"type": "string"},
                "content": {"type": "string"},
                "section_id": {"type": "string"},
                "rationale": {"type": "string"},
            },
            "required": ["section_title", "chapter_title", "content"],
        },
    },
    {
        "name": "update_proposal",
        "description": "Update the draft Markdown or summary of a pending Pull Request.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "proposal_id": {"type": "string"},
                "proposed_content": {"type": "string"},
                "summary": {"type": "string"},
            },
            "required": ["proposal_id", "proposed_content"],
        },
    },
    {
        "name": "import_pdf_to_proposals",
        "description": "Parse a local PDF file using pypdf and queue each extracted chapter as a Pull Request for approval.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdf_path": {"type": "string", "description": "Path to a local PDF file"},
                "section_id": {"type": "string", "default": "pdf-imports"},
                "section_title": {"type": "string", "default": "PDF Imports"},
                "pages_per_chapter": {"type": "integer", "default": 3},
            },
            "required": ["pdf_path"],
        },
    },
    {
        "name": "sarvam_generate_quiz",
        "description": "Generate grounded MCQs from a chapter via Sarvam 105B (online) and save them into Recall's offline quiz bank.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chapter_id": {"type": "string"},
                "num_questions": {"type": "integer", "default": 5},
                "language": {"type": "string", "default": "en-IN"},
            },
            "required": ["chapter_id"],
        },
    },
    {
        "name": "sarvam_translate_pr",
        "description": "Translate a chapter into an Indian language via sarvam-translate:v1 (formal) or mayura:v1 (colloquial / code-mixed Hinglish) and open a Pull Request diff.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chapter_id": {"type": "string"},
                "target_language": {"type": "string", "default": "hi-IN"},
                "style": {"type": "string", "enum": ["formal", "colloquial", "code-mixed"], "default": "formal"},
            },
            "required": ["chapter_id"],
        },
    },
    {
        "name": "sarvam_explain_chapter",
        "description": "Explain a chapter in any supported Indian language via Sarvam 105B (online).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chapter_id": {"type": "string"},
                "language": {"type": "string", "default": "en-IN"},
                "focus": {"type": "string", "default": ""},
            },
            "required": ["chapter_id"],
        },
    },
    {
        "name": "sarvam_detect_language",
        "description": "Detect the language and script of a chapter via Sarvam Language ID (online) and update its metadata badge.",
        "inputSchema": {
            "type": "object",
            "properties": {"chapter_id": {"type": "string"}},
            "required": ["chapter_id"],
        },
    },
    {
        "name": "sarvam_transliterate",
        "description": "Transliterate short text between Roman and native Indian scripts via Sarvam AI (online).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "source_language": {"type": "string", "default": "auto"},
                "target_language": {"type": "string", "default": "hi-IN"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "sarvam_doc_ai_parse_pdf",
        "description": "Parse scanned, handwritten, or table-heavy PDFs using Sarvam Document AI (online) and queue structured Markdown chapters as Pull Requests.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pdf_path": {"type": "string"},
                "language": {"type": "string", "default": "en-IN"},
                "content_type": {"type": "string", "enum": ["printed", "handwritten", "mixed"], "default": "printed"},
                "section_id": {"type": "string", "default": "doc-ai-imports"},
                "section_title": {"type": "string", "default": "Doc AI Imports"},
            },
            "required": ["pdf_path"],
        },
    },
    {
        "name": "sarvam_tts",
        "description": "Synthesize speech using Sarvam Bulbul v4 Flash (online) with optional tutor voice and speed control; optionally saves WAV under audio/.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "language": {"type": "string", "default": "hi-IN"},
                "speaker": {"type": "string"},
                "pace": {"type": "number", "default": 1.0},
                "save_filename": {"type": "string", "description": "Optional WAV filename saved inside audio/"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "sarvam_stt_transcribe",
        "description": "Transcribe a local audio file using Sarvam Saaras v3 (online) and optionally save the transcript as a tagged Note.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "audio_path": {"type": "string"},
                "language": {"type": "string", "default": "unknown"},
                "mode": {"type": "string", "enum": ["transcribe", "translate", "codemix", "translit"], "default": "transcribe"},
                "save_as_note": {"type": "boolean", "default": False},
                "chapter_id": {"type": "string", "default": ""},
                "tag": {"type": "string", "enum": ["Note", "Goal", "Mistake"], "default": "Note"},
            },
            "required": ["audio_path"],
        },
    },
    {
        "name": "sarvam_grade_recall",
        "description": "Grade a student's spoken or typed active-recall answer strictly against a chapter using Sarvam 105B (online), optionally saving missed points as a Mistake note.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chapter_id": {"type": "string"},
                "answer": {"type": "string"},
                "question": {"type": "string", "default": ""},
                "language": {"type": "string", "default": "en-IN"},
                "save_missed_as_note": {"type": "boolean", "default": False},
            },
            "required": ["chapter_id", "answer"],
        },
    },
    {
        "name": "sarvam_code_review",
        "description": "Review project files or an error traceback using Sarvam 105B Conversations (online, read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "files": {"type": "array", "items": {"type": "string"}, "default": []},
                "prompt": {"type": "string", "default": "Find real bugs, security issues, or edge cases and suggest minimal fixes."},
                "error_text": {"type": "string", "default": ""},
            },
        },
    },
    {
        "name": "sarvam_list_models",
        "description": "List available Sarvam Token Factory v2 models (live discovery with curated fallback).",
        "inputSchema": {
            "type": "object",
            "properties": {"refresh": {"type": "boolean", "default": False}},
        },
    },
    {
        "name": "sarvam_prism_triage",
        "description": "Instant System-1 chapter triage via Sarvam Prism: difficulty score, recommended study mode, and prerequisite probability.",
        "inputSchema": {
            "type": "object",
            "properties": {"chapter_id": {"type": "string"}},
            "required": ["chapter_id"],
        },
    },
    {
        "name": "sarvam_prism_classify_note",
        "description": "Classify a study note into Note, Goal, or Mistake with calibrated probabilities using Sarvam Prism.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "sarvam_dictate_note",
        "description": "Transcribe a dictated study voice note via Sarvam Dictate (removes fillers & self-corrections, applies chapter vocabulary).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "audio_path": {"type": "string"},
                "language": {"type": "string", "default": "unknown"},
                "preset": {"type": "string", "enum": ["none", "light", "clean"], "default": "clean"},
                "chapter_id": {"type": "string", "default": ""},
                "save_as_note": {"type": "boolean", "default": False},
            },
            "required": ["audio_path"],
        },
    },
    {
        "name": "sarvam_voice_tutor_turn",
        "description": "Run one grounded conversational turn of Recall's Voice Tutor Agent (Sarvam 105B Conversations / Token Factory + optional Bulbul TTS).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chapter_id": {"type": "string"},
                "user_text": {"type": "string"},
                "language": {"type": "string", "default": "en-IN"},
                "model": {"type": "string", "default": ""},
                "synthesize": {"type": "boolean", "default": False},
            },
            "required": ["chapter_id", "user_text"],
        },
    },
    {
        "name": "sarvam_studio_list_pronunciations",
        "description": "List pronunciation dictionaries saved in Sarvam for Bulbul TTS.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

PROMPTS: List[Dict[str, Any]] = [
    {
        "name": "refine_chapter",
        "description": "Audit and propose focused improvements to a Recall chapter.",
        "arguments": [
            {"name": "chapter_id", "description": "Chapter ID from list_chapters", "required": True},
            {"name": "goal", "description": "What to improve (clarity, examples, failure modes)", "required": False},
        ],
    },
    {
        "name": "add_recall_qa",
        "description": "Append active-recall Q&A cards via Pull Request.",
        "arguments": [
            {"name": "chapter_id", "description": "Target chapter ID", "required": True},
            {"name": "topic", "description": "Concept to test", "required": True},
        ],
    },
    {
        "name": "audit_chapter",
        "description": "Check a chapter for inaccuracies, missing edge cases, or unclear explanations.",
        "arguments": [{"name": "chapter_id", "description": "Chapter ID to audit", "required": True}],
    },
]


def _json_text_result(payload: Any) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}], "isError": False}


def _call_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    try:
        if name == "list_chapters":
            return _json_text_result({"sections": store.list_sections()})
        if name == "read_chapter":
            return _json_text_result(store.read_chapter(str(args.get("chapter_id", ""))))
        if name == "search_recall":
            return _json_text_result(store.search_recall(str(args.get("query", "")), limit=int(args.get("limit", 12))))
        if name == "get_study_context":
            return _json_text_result(store.get_study_context())
        if name == "list_proposals":
            return _json_text_result({"proposals": store.list_proposals(status=args.get("status"), chapter_id=args.get("chapter_id"))})
        if name == "get_proposal":
            return _json_text_result(store.get_proposal(str(args.get("proposal_id", ""))))
        if name == "propose_replace_snippet":
            return _json_text_result(store.propose_replace_snippet(
                chapter_id=str(args["chapter_id"]),
                find_text=str(args["find_text"]),
                replace_text=str(args["replace_text"]),
                summary=str(args["summary"]),
                rationale=str(args.get("rationale", "")),
                base_sha256=args.get("base_sha256"),
                source="mcp",
            ))
        if name == "propose_append_section":
            return _json_text_result(store.propose_append_section(
                chapter_id=str(args["chapter_id"]),
                markdown_block=str(args["markdown_block"]),
                summary=str(args["summary"]),
                rationale=str(args.get("rationale", "")),
                base_sha256=args.get("base_sha256"),
                source="mcp",
            ))
        if name == "propose_chapter_edit":
            return _json_text_result(store.propose_chapter_edit(
                chapter_id=str(args["chapter_id"]),
                proposed_content=str(args["proposed_content"]),
                summary=str(args["summary"]),
                rationale=str(args.get("rationale", "")),
                base_sha256=args.get("base_sha256"),
                source="mcp",
            ))
        if name == "propose_new_chapter":
            return _json_text_result(store.propose_new_chapter(
                title=str(args["title"]),
                content=str(args["content"]),
                section_id=str(args.get("section_id", "general")),
                section_title=args.get("section_title"),
                summary=args.get("summary"),
                rationale=str(args.get("rationale", "")),
                source="mcp",
            ))
        if name == "propose_new_section":
            return _json_text_result(store.propose_new_section(
                section_title=str(args["section_title"]),
                chapter_title=str(args["chapter_title"]),
                content=str(args["content"]),
                section_id=args.get("section_id"),
                rationale=str(args.get("rationale", "")),
                source="mcp",
            ))
        if name == "update_proposal":
            return _json_text_result(store.update_proposal_draft(
                proposal_id=str(args["proposal_id"]),
                proposed_content=str(args["proposed_content"]),
                summary=args.get("summary"),
            ))
        if name == "import_pdf_to_proposals":
            pdf_path = Path(str(args["pdf_path"])).expanduser().resolve()
            if not pdf_path.is_file():
                raise store.NotFoundError(f"PDF not found: {pdf_path}")
            drafts = extract_chapters_from_pdf(
                pdf_path.read_bytes(),
                filename=pdf_path.name,
                pages_per_chapter=int(args.get("pages_per_chapter", 3)),
            )
            created = [
                store.propose_new_chapter(
                    title=d.title,
                    content=d.content,
                    section_id=str(args.get("section_id", "pdf-imports")),
                    section_title=str(args.get("section_title", "PDF Imports")),
                    source_pages=d.source_pages,
                    rationale=f"Extracted from {pdf_path.name} ({d.source_pages}) via MCP.",
                    source="mcp-pdf",
                )
                for d in drafts
            ]
            return _json_text_result({"pdf": pdf_path.name, "queued_proposals": len(created), "proposals": created})
        if name == "sarvam_generate_quiz":
            ch = store.read_chapter(str(args["chapter_id"]))
            lang = str(args.get("language", "en-IN"))
            quiz_data = generate_quiz(ch["title"], ch["content"], num_questions=int(args.get("num_questions", 5)), language=lang)
            saved = store.save_quiz(quiz_data.get("title") or f"{ch['title']} Quiz", quiz_data["questions"], chapter_id=ch["id"], language=lang)
            return _json_text_result(saved)
        if name == "sarvam_translate_pr":
            ch = store.read_chapter(str(args["chapter_id"]))
            tr = translate_chapter(
                ch["title"],
                ch["content"],
                target_language=str(args.get("target_language", "hi-IN")),
                style=str(args.get("style", "formal")),
            )
            prop = store.propose_chapter_edit(
                chapter_id=ch["id"],
                proposed_content=tr["proposed_content"],
                summary=tr["summary"],
                rationale=tr["rationale"],
                base_sha256=ch["base_sha256"],
                source=tr["model"],
            )
            return _json_text_result(prop)
        if name == "sarvam_explain_chapter":
            ch = store.read_chapter(str(args["chapter_id"]))
            return _json_text_result(explain_chapter(ch["title"], ch["content"], language=str(args.get("language", "en-IN")), focus=str(args.get("focus", ""))))
        if name == "sarvam_detect_language":
            ch = store.read_chapter(str(args["chapter_id"]))
            detected = identify_text_language(ch["content"])
            label = f"{detected['language_label']} ({detected['script_code']})" if detected.get("script_code") else detected["language_label"]
            store.update_chapter(ch["id"], detected_language=label)
            return _json_text_result({**detected, "chapter_id": ch["id"]})
        if name == "sarvam_transliterate":
            return _json_text_result(transliterate_text(
                text=str(args["text"]),
                source_language=str(args.get("source_language", "auto")),
                target_language=str(args.get("target_language", "hi-IN")),
            ))
        if name == "sarvam_doc_ai_parse_pdf":
            pdf_path = Path(str(args["pdf_path"])).expanduser().resolve()
            if not pdf_path.is_file():
                raise store.NotFoundError(f"PDF not found: {pdf_path}")
            parsed = parse_pdf_with_doc_ai(
                pdf_path.read_bytes(),
                filename=pdf_path.name,
                language=str(args.get("language", "en-IN")),
                content_type=str(args.get("content_type", "printed")),
            )
            queued = [
                store.propose_new_chapter(
                    title=c["title"],
                    content=c["content"],
                    section_id=str(args.get("section_id", "doc-ai-imports")),
                    section_title=str(args.get("section_title", "Doc AI Imports")),
                    source_pages=f"Doc AI ({parsed['content_type']})",
                    rationale=f"Parsed from {pdf_path.name} via Sarvam Document AI (job {parsed['job_id']}).",
                    source="sarvam-doc-ai",
                )
                for c in parsed["chapters"]
            ]
            return _json_text_result({"job_id": parsed["job_id"], "queued_proposals": len(queued), "proposals": queued})
        if name == "sarvam_tts":
            audio = synthesize_speech(
                text=str(args["text"]),
                language=str(args.get("language", "hi-IN")),
                speaker=args.get("speaker"),
                pace=float(args.get("pace", 1.0)),
            )
            save_name = str(args.get("save_filename", "")).strip()
            saved_path = None
            if save_name:
                safe_file = Path(save_name).name
                if not safe_file.lower().endswith(".wav"):
                    safe_file += ".wav"
                AUDIO_OUT_DIR.mkdir(parents=True, exist_ok=True)
                target = (AUDIO_OUT_DIR / safe_file).resolve()
                if not target.is_relative_to(AUDIO_OUT_DIR.resolve()):
                    raise store.StoreError("Invalid audio output filename.")
                target.write_bytes(base64.b64decode(audio["audio_base64"]))
                saved_path = str(target.relative_to(store.ROOT_DIR.resolve()))
            return _json_text_result({
                "language_code": audio["language_code"],
                "speaker": audio["speaker"],
                "pace": audio["pace"],
                "truncated": audio["truncated"],
                "base64_length": len(audio["audio_base64"]),
                "saved_path": saved_path,
            })
        if name == "sarvam_stt_transcribe":
            audio_path = Path(str(args["audio_path"])).expanduser().resolve()
            if not audio_path.is_file():
                raise store.NotFoundError(f"Audio file not found: {audio_path}")
            result = transcribe_audio(
                audio_bytes=audio_path.read_bytes(),
                filename=audio_path.name,
                language=str(args.get("language", "unknown")),
                mode=str(args.get("mode", "transcribe")),
            )
            saved_note = None
            if bool(args.get("save_as_note", False)):
                cid = str(args.get("chapter_id", "")).strip()
                ctitle = store.read_chapter(cid)["title"] if cid else "General"
                saved_note = store.add_note(result["transcript"], tag=str(args.get("tag", "Note")), chapter_id=cid, chapter_title=ctitle)
            return _json_text_result({**result, "saved_note": saved_note})
        if name == "sarvam_grade_recall":
            ch = store.read_chapter(str(args["chapter_id"]))
            grade = grade_spoken_answer(
                chapter_title=ch["title"],
                chapter_content=ch["content"],
                question=str(args.get("question", "")),
                spoken_answer=str(args["answer"]),
                language=str(args.get("language", "en-IN")),
            )
            saved_note = None
            if bool(args.get("save_missed_as_note", False)) and grade.get("missed_points"):
                saved_note = store.add_note(
                    f"Missed ({grade['score']}/100): {'; '.join(grade['missed_points'])}",
                    tag="Mistake",
                    chapter_id=ch["id"],
                    chapter_title=ch["title"],
                )
            return _json_text_result({**grade, "saved_note": saved_note})
        if name == "sarvam_code_review":
            raw_files = args.get("files") or []
            if not isinstance(raw_files, list):
                raise store.StoreError("files must be an array of paths.")
            safe_files: List[str] = []
            for f in raw_files:
                candidate = (store.ROOT_DIR / str(f)).resolve() if not Path(str(f)).is_absolute() else Path(str(f)).resolve()
                if not candidate.is_relative_to(store.ROOT_DIR.resolve()) or not candidate.is_file():
                    raise store.StoreError(f"Review file must exist inside the project directory: {f}")
                if candidate.name == ".env":
                    raise store.StoreError("Refusing to send .env to an AI model.")
                safe_files.append(str(candidate))
            review_text = ask_sarvam(
                prompt=str(args.get("prompt", "Find real bugs, security issues, or edge cases and suggest minimal fixes.")),
                files=safe_files,
                error_text=str(args.get("error_text", "")),
            )
            return _json_text_result({"review": review_text, "files": [Path(p).name for p in safe_files]})
        if name == "sarvam_list_models":
            return _json_text_result(list_token_factory_models(refresh=bool(args.get("refresh", False))))
        if name == "sarvam_prism_triage":
            ch = store.read_chapter(str(args["chapter_id"]))
            return _json_text_result(prism_triage_chapter(ch["title"], ch["content"]))
        if name == "sarvam_prism_classify_note":
            return _json_text_result(prism_classify_note(str(args["text"])))
        if name == "sarvam_dictate_note":
            audio_path = Path(str(args["audio_path"])).expanduser().resolve()
            if not audio_path.is_file():
                raise store.NotFoundError(f"Audio file not found: {audio_path}")
            cid = str(args.get("chapter_id", "")).strip()
            ch = store.read_chapter(cid) if cid else None
            result = dictate_study_note(
                audio_bytes=audio_path.read_bytes(),
                filename=audio_path.name,
                language=str(args.get("language", "unknown")),
                style_preset=str(args.get("preset", "clean")),
                chapter_content=ch["content"] if ch else "",
                chapter_title=ch["title"] if ch else "",
            )
            saved_note = None
            if bool(args.get("save_as_note", False)):
                saved_note = store.add_note(result["text"], tag="Note", chapter_id=cid, chapter_title=ch["title"] if ch else "General")
            return _json_text_result({**result, "saved_note": saved_note})
        if name == "sarvam_voice_tutor_turn":
            ch = store.read_chapter(str(args["chapter_id"]))
            turn = voice_tutor_turn(
                chapter_title=ch["title"],
                chapter_content=ch["content"],
                user_text=str(args["user_text"]),
                language=str(args.get("language", "en-IN")),
                model=str(args.get("model", "") or "") or None,
                synthesize=bool(args.get("synthesize", False)),
            )
            if "audio_base64" in turn:
                turn["audio_base64_length"] = len(turn.pop("audio_base64"))
            return _json_text_result(turn)
        if name == "sarvam_studio_list_pronunciations":
            return _json_text_result(list_pronunciation_dicts())
        return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
    except Exception as exc:
        return {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}


def _list_resources() -> List[Dict[str, Any]]:
    resources: List[Dict[str, Any]] = [
        {"uri": "notes://recent", "name": "Recent Study Notes", "mimeType": "application/json"},
        {"uri": "pomodoro://summary", "name": "Pomodoro Focus Summary", "mimeType": "application/json"},
        {"uri": "quizzes://all", "name": "Saved Offline Quizzes", "mimeType": "application/json"},
    ]
    for ch in store.list_chapters():
        resources.append({"uri": f"recall://{ch['id']}", "name": ch["title"], "mimeType": "text/markdown"})
    return resources


def _read_resource(uri: str) -> Dict[str, Any]:
    if uri == "notes://recent":
        ctx = store.get_study_context()
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(ctx["recentNotes"], indent=2, ensure_ascii=False)}]}
    if uri == "pomodoro://summary":
        ctx = store.get_study_context()
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(ctx["pomodoro"], indent=2, ensure_ascii=False)}]}
    if uri == "quizzes://all":
        return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(store.load_quizzes(), indent=2, ensure_ascii=False)}]}
    if uri.startswith("recall://"):
        ch = store.read_chapter(uri[len("recall://"):])
        return {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": ch["content"]}]}
    raise store.NotFoundError(f"Unknown resource URI: {uri}")


def _get_prompt(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    cid = str(args.get("chapter_id", "")).strip()
    if name == "refine_chapter":
        goal = str(args.get("goal", "")).strip() or "clarity, examples, and edge cases"
        text = f"Call read_chapter('{cid}') first to capture base_sha256. Improve the chapter focusing on: {goal}. Submit minimal changes with propose_replace_snippet."
        return {"description": "Refine a chapter via PR", "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}
    if name == "add_recall_qa":
        topic = str(args.get("topic", "")).strip()
        text = f"Call read_chapter('{cid}') first, then append concise active-recall Q&A cards on '{topic}' using propose_append_section."
        return {"description": "Add recall Q&A via PR", "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}
    if name == "audit_chapter":
        text = f"Call read_chapter('{cid}'), check for factual gaps or unclear wording, report findings, and propose surgical fixes with propose_replace_snippet."
        return {"description": "Audit a chapter", "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}
    raise store.NotFoundError(f"Unknown prompt: {name}")


def handle_message(msg: Dict[str, Any]) -> Dict[str, Any] | None:
    msg_id = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if msg_id is None:
        return None
    try:
        if method == "initialize":
            client_proto = str(params.get("protocolVersion", ""))
            negotiated = client_proto if client_proto in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                        "prompts": {"listChanged": False},
                    },
                    "serverInfo": SERVER_INFO,
                    "instructions": (
                        "Recall MCP server: read chapters/study context, import PDFs, create Sarvam AI quizzes, "
                        "and submit proposal-only chapter edits, new chapters, new sections, and translations into reviews/. "
                        "Never claim a chapter edit is live until the user reviews the diff and clicks Approve & Merge in Recall."
                    ),
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            return {"jsonrpc": "2.0", "id": msg_id, "result": _call_tool(str(params.get("name", "")), params.get("arguments") or {})}
        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"resources": _list_resources()}}
        if method == "resources/read":
            return {"jsonrpc": "2.0", "id": msg_id, "result": _read_resource(str(params.get("uri", "")))}
        if method == "prompts/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": PROMPTS}}
        if method == "prompts/get":
            return {"jsonrpc": "2.0", "id": msg_id, "result": _get_prompt(str(params.get("name", "")), params.get("arguments") or {})}
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    except Exception as exc:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32000, "message": str(exc)}}


def main() -> None:
    store.ensure_layout()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        reply = handle_message(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
