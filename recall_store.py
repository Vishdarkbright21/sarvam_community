import hashlib
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import search_index
from diff_utils import compute_line_diff

ROOT_DIR = Path(__file__).resolve().parent
CHAPTERS_DIR = ROOT_DIR / "chapters"
REVIEWS_DIR = ROOT_DIR / "reviews"
PROPOSALS_DIR = REVIEWS_DIR / "proposals"
BACKUPS_DIR = REVIEWS_DIR / "backups"
SECTIONS_JSON = REVIEWS_DIR / "sections.json"
NOTES_DIR = ROOT_DIR / "notes"
NOTES_JSON = NOTES_DIR / "notes.json"
NOTES_MD = NOTES_DIR / "NOTES_LOG.md"
POMODORO_JSON = NOTES_DIR / "pomodoro.json"
POMODORO_MD = NOTES_DIR / "POMODORO_LOG.md"
QUIZZES_DIR = ROOT_DIR / "quizzes"
QUIZZES_JSON = QUIZZES_DIR / "quizzes.json"

DEFAULT_POMODORO_SETTINGS: Dict[str, Any] = {
    "focusMin": 25,
    "shortBreakMin": 5,
    "longBreakMin": 15,
    "soundEnabled": True,
}

_LOCK = threading.RLock()


class StoreError(ValueError):
    pass


class NotFoundError(LookupError):
    pass


class ConflictError(RuntimeError):
    pass


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _slugify(raw: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    return cleaned[:64] or fallback


def _uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data: Any) -> None:
    _atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _safe_chapter_path(rel_path: str) -> Path:
    norm = (rel_path or "").replace("\\", "/").lstrip("/")
    if not norm or ".." in Path(norm).parts or not norm.endswith(".md"):
        raise StoreError(f"Invalid chapter path: {rel_path}")
    target = (CHAPTERS_DIR / norm).resolve()
    if not target.is_relative_to(CHAPTERS_DIR.resolve()):
        raise StoreError("Chapter path escapes chapters directory.")
    return target


def ensure_layout() -> None:
    with _LOCK:
        for directory in (CHAPTERS_DIR, PROPOSALS_DIR, BACKUPS_DIR, NOTES_DIR, QUIZZES_DIR):
            directory.mkdir(parents=True, exist_ok=True)
        if not SECTIONS_JSON.exists():
            _write_json(SECTIONS_JSON, {"sections": []})
        if not NOTES_JSON.exists():
            _write_json(NOTES_JSON, [])
            _atomic_write(NOTES_MD, _render_notes_markdown([]))
        if not POMODORO_JSON.exists():
            default_pomo = {"settings": dict(DEFAULT_POMODORO_SETTINGS), "sessions": []}
            _write_json(POMODORO_JSON, default_pomo)
            _atomic_write(POMODORO_MD, _render_pomodoro_markdown(default_pomo))
        if not QUIZZES_JSON.exists():
            _write_json(QUIZZES_JSON, [])


def _load_sections_raw() -> Dict[str, Any]:
    ensure_layout()
    data = _read_json(SECTIONS_JSON, {"sections": []})
    if not isinstance(data, dict) or not isinstance(data.get("sections"), list):
        return {"sections": []}
    return data


def _save_sections_raw(data: Dict[str, Any]) -> None:
    _write_json(SECTIONS_JSON, data)


def _extract_title_from_md(content: str, fallback: str) -> str:
    for line in content.splitlines():
        m = re.match(r"^#\s+(.+)$", line.strip())
        if m:
            return m.group(1).strip()
    return fallback


def _count_words(text: str) -> int:
    return len(re.findall(r"\S+", text or ""))


def _load_all_proposals_unlocked() -> List[Dict[str, Any]]:
    proposals: List[Dict[str, Any]] = []
    for path in sorted(PROPOSALS_DIR.glob("*.json")):
        item = _read_json(path, None)
        if isinstance(item, dict) and item.get("id"):
            proposals.append(item)
    proposals.sort(key=lambda p: p.get("createdAt", ""), reverse=True)
    return proposals


def _pending_counts_by_chapter(proposals: Optional[List[Dict[str, Any]]] = None) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    items = proposals if proposals is not None else _load_all_proposals_unlocked()
    for prop in items:
        if prop.get("status") == "pending":
            cid = prop.get("chapterId", "")
            counts[cid] = counts.get(cid, 0) + 1
    return counts


def _ensure_section_exists(data: Dict[str, Any], section_id: str, title: Optional[str] = None) -> Dict[str, Any]:
    slug = _slugify(section_id, "general")
    for sec in data["sections"]:
        if sec.get("id") == slug:
            if title:
                sec["title"] = title.strip()
            return sec
    new_sec = {"id": slug, "title": (title or section_id.replace("-", " ").title()).strip() or "General", "chapters": []}
    data["sections"].append(new_sec)
    return new_sec


def list_sections(proposals: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    with _LOCK:
        data = _load_sections_raw()
        pending = _pending_counts_by_chapter(proposals)
        sections_out: List[Dict[str, Any]] = []
        for sec in data["sections"]:
            items: List[Dict[str, Any]] = []
            for entry in sec.get("chapters", []):
                rel = entry.get("id", "")
                path = _safe_chapter_path(rel)
                if not path.is_file():
                    continue
                content = path.read_text(encoding="utf-8")
                words = _count_words(content)
                items.append({
                    "id": rel,
                    "title": entry.get("title") or _extract_title_from_md(content, path.stem),
                    "sectionId": sec["id"],
                    "sectionTitle": sec["title"],
                    "sourcePages": entry.get("sourcePages", "Markdown"),
                    "detectedLanguage": entry.get("detectedLanguage"),
                    "updatedAt": entry.get("updatedAt") or _now_iso(),
                    "wordCount": words,
                    "readMinutes": max(1, round(words / 210)),
                    "pendingPrCount": pending.get(rel, 0),
                })
            sections_out.append({"id": sec["id"], "title": sec["title"], "chapters": items})
        return sections_out


def list_chapters() -> List[Dict[str, Any]]:
    chapters: List[Dict[str, Any]] = []
    for sec in list_sections():
        chapters.extend(sec["chapters"])
    return chapters


def read_chapter(chapter_id: str) -> Dict[str, Any]:
    with _LOCK:
        path = _safe_chapter_path(chapter_id)
        if not path.is_file():
            raise NotFoundError(f"Chapter not found: {chapter_id}")
        content = path.read_text(encoding="utf-8")
        meta: Dict[str, Any] = {}
        section_id = ""
        section_title = ""
        for sec in _load_sections_raw()["sections"]:
            for entry in sec.get("chapters", []):
                if entry.get("id") == chapter_id.replace("\\", "/").lstrip("/"):
                    meta = entry
                    section_id = sec["id"]
                    section_title = sec["title"]
                    break
        words = _count_words(content)
        return {
            "id": chapter_id.replace("\\", "/").lstrip("/"),
            "title": meta.get("title") or _extract_title_from_md(content, path.stem),
            "sectionId": section_id,
            "sectionTitle": section_title,
            "sourcePages": meta.get("sourcePages", "Markdown"),
            "detectedLanguage": meta.get("detectedLanguage"),
            "updatedAt": meta.get("updatedAt") or _now_iso(),
            "wordCount": words,
            "readMinutes": max(1, round(words / 210)),
            "base_sha256": _sha256(content),
            "content": content,
        }


def _sync_search_db() -> None:
    search_index.SEARCH_DB = ROOT_DIR / "cache" / "search.db"


def _quiz_body(quiz: Dict[str, Any]) -> str:
    parts: List[str] = []
    for q in quiz.get("questions") or []:
        if not isinstance(q, dict):
            continue
        parts.append(str(q.get("question", "")))
        for opt in q.get("options") or []:
            parts.append(str(opt))
        parts.append(str(q.get("explanation", "")))
    return "\n".join(p for p in parts if p)


def _index_chapter(ch: Dict[str, Any]) -> None:
    try:
        _sync_search_db()
        search_index.upsert_document(
            "chapter",
            ch["id"],
            ch.get("title", ""),
            ch.get("sectionTitle", ""),
            ch.get("content", ""),
        )
    except Exception:
        pass


def _index_note(note: Dict[str, Any]) -> None:
    try:
        _sync_search_db()
        search_index.upsert_document(
            "note",
            note["id"],
            f"[{note.get('tag', 'Note')}] {note.get('chapterTitle') or 'General'}",
            note.get("tag", "Note"),
            note.get("text", ""),
        )
    except Exception:
        pass


def _index_quiz(quiz: Dict[str, Any]) -> None:
    try:
        _sync_search_db()
        search_index.upsert_document(
            "quiz",
            quiz["id"],
            quiz.get("title", ""),
            quiz.get("language", ""),
            _quiz_body(quiz),
        )
    except Exception:
        pass


def _index_proposal(prop: Dict[str, Any]) -> None:
    try:
        _sync_search_db()
        search_index.upsert_document(
            "proposal",
            prop["id"],
            prop.get("summary", ""),
            f"{prop.get('status', 'pending')} · {prop.get('chapterTitle') or prop.get('source', '')}",
            prop.get("rationale", ""),
        )
    except Exception:
        pass


def _index_delete(doc_type: str, item_id: str) -> None:
    try:
        _sync_search_db()
        search_index.delete_document(doc_type, item_id)
    except Exception:
        pass


def rebuild_search_index() -> int:
    with _LOCK:
        ensure_layout()
        _sync_search_db()
        docs: List[Dict[str, str]] = []
        for ch in list_chapters():
            try:
                full = read_chapter(ch["id"])
                docs.append({
                    "doc_type": "chapter",
                    "item_id": full["id"],
                    "title": full.get("title", ""),
                    "subtitle": full.get("sectionTitle", ""),
                    "body": full.get("content", ""),
                })
            except Exception:
                continue
        for note in load_notes():
            docs.append({
                "doc_type": "note",
                "item_id": note["id"],
                "title": f"[{note.get('tag', 'Note')}] {note.get('chapterTitle') or 'General'}",
                "subtitle": note.get("tag", "Note"),
                "body": note.get("text", ""),
            })
        for quiz in load_quizzes():
            docs.append({
                "doc_type": "quiz",
                "item_id": quiz["id"],
                "title": quiz.get("title", ""),
                "subtitle": quiz.get("language", ""),
                "body": _quiz_body(quiz),
            })
        for prop in _load_all_proposals_unlocked():
            docs.append({
                "doc_type": "proposal",
                "item_id": prop["id"],
                "title": prop.get("summary", ""),
                "subtitle": f"{prop.get('status', 'pending')} · {prop.get('chapterTitle') or prop.get('source', '')}",
                "body": prop.get("rationale", ""),
            })
        search_index.rebuild_index(docs)
        return len(docs)


def create_chapter(
    title: str,
    content: str,
    section_id: str = "general",
    section_title: Optional[str] = None,
    source_pages: str = "Manual Notes",
    detected_language: Optional[str] = None,
    slug: Optional[str] = None,
) -> Dict[str, Any]:
    clean_title = (title or "").strip() or "Untitled Chapter"
    with _LOCK:
        data = _load_sections_raw()
        sec = _ensure_section_exists(data, section_id, section_title)
        sec_slug = sec["id"]
        base_slug = _slugify(slug or clean_title, "chapter")
        rel = f"{sec_slug}/{base_slug}.md"
        counter = 2
        while _safe_chapter_path(rel).exists():
            rel = f"{sec_slug}/{base_slug}-{counter}.md"
            counter += 1
        path = _safe_chapter_path(rel)
        _atomic_write(path, content)
        sec["chapters"].append({
            "id": rel,
            "title": clean_title,
            "sourcePages": source_pages,
            "detectedLanguage": detected_language,
            "updatedAt": _now_iso(),
        })
        _save_sections_raw(data)
        created = read_chapter(rel)
        _index_chapter(created)
        return created


def update_chapter(
    chapter_id: str,
    *,
    title: Optional[str] = None,
    content: Optional[str] = None,
    detected_language: Optional[str] = None,
    base_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    norm_id = chapter_id.replace("\\", "/").lstrip("/")
    with _LOCK:
        path = _safe_chapter_path(norm_id)
        if not path.is_file():
            raise NotFoundError(f"Chapter not found: {norm_id}")
        if base_sha256:
            current_sha = _sha256(path.read_text(encoding="utf-8"))
            if base_sha256 != current_sha:
                raise ConflictError("Chapter changed on disk since you started editing. Reload and merge your changes.")
        if content is not None:
            _atomic_write(path, content)
        data = _load_sections_raw()
        updated = False
        for sec in data["sections"]:
            for entry in sec.get("chapters", []):
                if entry.get("id") == norm_id:
                    if title is not None:
                        entry["title"] = title.strip() or entry.get("title") or "Untitled Chapter"
                    if detected_language is not None:
                        entry["detectedLanguage"] = detected_language
                    entry["updatedAt"] = _now_iso()
                    updated = True
                    break
        if updated:
            _save_sections_raw(data)
        ch = read_chapter(norm_id)
        _index_chapter(ch)
        return ch


def delete_chapter(chapter_id: str) -> Dict[str, Any]:
    norm_id = chapter_id.replace("\\", "/").lstrip("/")
    with _LOCK:
        path = _safe_chapter_path(norm_id)
        if path.exists():
            path.unlink()
        data = _load_sections_raw()
        for sec in data["sections"]:
            sec["chapters"] = [e for e in sec.get("chapters", []) if e.get("id") != norm_id]
        data["sections"] = [s for s in data["sections"] if s.get("chapters")]
        _save_sections_raw(data)

        for prop in _load_all_proposals_unlocked():
            if prop.get("chapterId") == norm_id:
                pfile = PROPOSALS_DIR / f"{prop['id']}.json"
                if pfile.exists():
                    pfile.unlink()
                bfile = BACKUPS_DIR / f"{prop['id']}.md"
                if bfile.exists():
                    bfile.unlink()
                _index_delete("proposal", prop["id"])
        notes = [n for n in load_notes() if n.get("chapterId") != norm_id]
        save_notes(notes)
        _index_delete("chapter", norm_id)
        return {"deleted": norm_id}


def _save_proposal(proposal: Dict[str, Any]) -> Dict[str, Any]:
    _write_json(PROPOSALS_DIR / f"{proposal['id']}.json", proposal)
    _index_proposal(proposal)
    return proposal


def list_proposals(status: Optional[str] = None, chapter_id: Optional[str] = None) -> List[Dict[str, Any]]:
    with _LOCK:
        ensure_layout()
        items = _load_all_proposals_unlocked()
        if status and status != "all":
            items = [p for p in items if p.get("status") == status]
        if chapter_id:
            norm = chapter_id.replace("\\", "/").lstrip("/")
            items = [p for p in items if p.get("chapterId") == norm]
        return items


def get_proposal(proposal_id: str) -> Dict[str, Any]:
    with _LOCK:
        ensure_layout()
        if not re.match(r"^[a-zA-Z0-9_-]+$", proposal_id or ""):
            raise StoreError("Invalid proposal ID.")
        path = PROPOSALS_DIR / f"{proposal_id}.json"
        item = _read_json(path, None)
        if not isinstance(item, dict):
            raise NotFoundError(f"Proposal not found: {proposal_id}")
        item = dict(item)
        if item.get("kind") != "new_chapter" and item.get("kind") != "new_section":
            target = _safe_chapter_path(item.get("chapterId", ""))
            if target.is_file():
                current = target.read_text(encoding="utf-8")
                item["hasConflict"] = item.get("status") == "pending" and _sha256(current) != item.get("baseSha256")
                item["canRevert"] = item.get("status") == "approved" and _sha256(current) == item.get("mergedSha256")
            else:
                item["hasConflict"] = True
                item["canRevert"] = False
        else:
            item["hasConflict"] = False
            item["canRevert"] = False
        return item


def propose_chapter_edit(
    chapter_id: str,
    proposed_content: str,
    summary: str,
    rationale: str = "",
    base_sha256: Optional[str] = None,
    source: str = "sarvam-105b",
) -> Dict[str, Any]:
    with _LOCK:
        chapter = read_chapter(chapter_id)
        if base_sha256 and base_sha256 != chapter["base_sha256"]:
            raise ConflictError("Chapter changed since you read it. Call read_chapter again for the latest base_sha256.")
        original = chapter["content"]
        proposed = proposed_content.strip()
        diff = compute_line_diff(original, proposed)
        proposal = {
            "id": _uid("pr"),
            "kind": "edit_chapter",
            "status": "pending",
            "chapterId": chapter["id"],
            "chapterTitle": chapter["title"],
            "sectionId": chapter["sectionId"],
            "summary": summary.strip() or f"Edit {chapter['title']}",
            "rationale": rationale.strip() or "Proposed update waiting for review.",
            "source": source,
            "originalContent": original,
            "proposedContent": proposed,
            "baseSha256": chapter["base_sha256"],
            "mergedSha256": None,
            "diff": diff,
            "createdAt": _now_iso(),
            "resolvedAt": None,
        }
        return _save_proposal(proposal)


def propose_replace_snippet(
    chapter_id: str,
    find_text: str,
    replace_text: str,
    summary: str,
    rationale: str = "",
    base_sha256: Optional[str] = None,
    source: str = "mcp",
) -> Dict[str, Any]:
    if not find_text:
        raise StoreError("find_text must not be empty.")
    with _LOCK:
        chapter = read_chapter(chapter_id)
        if find_text not in chapter["content"]:
            raise StoreError("find_text was not found verbatim in the chapter.")
        updated = chapter["content"].replace(find_text, replace_text, 1)
        return propose_chapter_edit(
            chapter["id"],
            updated,
            summary=summary,
            rationale=rationale,
            base_sha256=base_sha256,
            source=source,
        )


def propose_append_section(
    chapter_id: str,
    markdown_block: str,
    summary: str,
    rationale: str = "",
    base_sha256: Optional[str] = None,
    source: str = "mcp",
) -> Dict[str, Any]:
    block = (markdown_block or "").strip()
    if not block:
        raise StoreError("markdown_block must not be empty.")
    with _LOCK:
        chapter = read_chapter(chapter_id)
        updated = chapter["content"].rstrip() + "\n\n" + block
        return propose_chapter_edit(
            chapter["id"],
            updated,
            summary=summary,
            rationale=rationale,
            base_sha256=base_sha256,
            source=source,
        )


def propose_new_chapter(
    title: str,
    content: str,
    section_id: str = "general",
    section_title: Optional[str] = None,
    summary: Optional[str] = None,
    rationale: str = "",
    source_pages: str = "MCP Proposal",
    source: str = "mcp",
) -> Dict[str, Any]:
    clean_title = (title or "").strip()
    if not clean_title:
        raise StoreError("Chapter title is required.")
    if not (content or "").strip():
        raise StoreError("Chapter content is required.")
    sec_slug = _slugify(section_id, "general")
    chap_slug = _slugify(clean_title, "chapter")
    proposed_id = f"{sec_slug}/{chap_slug}.md"
    diff = compute_line_diff("", content.strip())
    with _LOCK:
        ensure_layout()
        proposal = {
            "id": _uid("pr"),
            "kind": "new_chapter",
            "status": "pending",
            "chapterId": proposed_id,
            "chapterTitle": clean_title,
            "sectionId": sec_slug,
            "sectionTitle": (section_title or sec_slug.replace("-", " ").title()).strip(),
            "sourcePages": source_pages,
            "summary": (summary or f"Add chapter: {clean_title}").strip(),
            "rationale": rationale.strip() or "New chapter queued via proposal pipeline.",
            "source": source,
            "originalContent": "",
            "proposedContent": content.strip(),
            "baseSha256": None,
            "mergedSha256": None,
            "diff": diff,
            "createdAt": _now_iso(),
            "resolvedAt": None,
        }
        return _save_proposal(proposal)


def propose_new_section(
    section_title: str,
    chapter_title: str,
    content: str,
    section_id: Optional[str] = None,
    rationale: str = "",
    source: str = "mcp",
) -> Dict[str, Any]:
    clean_sec = (section_title or "").strip()
    if not clean_sec:
        raise StoreError("section_title is required.")
    slug = _slugify(section_id or clean_sec, "section")
    prop = propose_new_chapter(
        title=chapter_title,
        content=content,
        section_id=slug,
        section_title=clean_sec,
        summary=f"Add section '{clean_sec}' + '{chapter_title}'",
        rationale=rationale or "New section and starter chapter waiting for approval.",
        source_pages="MCP Section Proposal",
        source=source,
    )
    prop["kind"] = "new_section"
    with _LOCK:
        return _save_proposal(prop)


def update_proposal_draft(proposal_id: str, proposed_content: str, summary: Optional[str] = None) -> Dict[str, Any]:
    with _LOCK:
        prop = get_proposal(proposal_id)
        if prop.get("status") != "pending":
            raise StoreError("Only pending proposals can be edited.")
        new_content = proposed_content.strip()
        prop["proposedContent"] = new_content
        if summary is not None and summary.strip():
            prop["summary"] = summary.strip()
        prop["diff"] = compute_line_diff(prop.get("originalContent", ""), new_content)
        prop.pop("hasConflict", None)
        prop.pop("canRevert", None)
        return _save_proposal(prop)


def merge_proposal(proposal_id: str, force: bool = False) -> Dict[str, Any]:
    with _LOCK:
        prop = get_proposal(proposal_id)
        if prop.get("status") != "pending":
            raise StoreError(f"Proposal is already {prop.get('status')}.")

        if prop.get("kind") in ("new_chapter", "new_section"):
            created = create_chapter(
                title=prop["chapterTitle"],
                content=prop["proposedContent"],
                section_id=prop["sectionId"],
                section_title=prop.get("sectionTitle"),
                source_pages=prop.get("sourcePages", "Approved PR"),
            )
            prop["chapterId"] = created["id"]
            prop["mergedSha256"] = created["base_sha256"]
        else:
            chapter = read_chapter(prop["chapterId"])
            if not force and prop.get("baseSha256") and chapter["base_sha256"] != prop["baseSha256"]:
                raise ConflictError("Chapter changed after this proposal was created. Confirm force merge or refresh.")
            backup_path = BACKUPS_DIR / f"{prop['id']}.md"
            _atomic_write(backup_path, chapter["content"])
            updated = update_chapter(prop["chapterId"], content=prop["proposedContent"])
            prop["mergedSha256"] = updated["base_sha256"]

        prop["status"] = "approved"
        prop["resolvedAt"] = _now_iso()
        prop.pop("hasConflict", None)
        prop.pop("canRevert", None)
        return _save_proposal(prop)


def reject_proposal(proposal_id: str) -> Dict[str, Any]:
    with _LOCK:
        prop = get_proposal(proposal_id)
        if prop.get("status") != "pending":
            raise StoreError(f"Proposal is already {prop.get('status')}.")
        prop["status"] = "rejected"
        prop["resolvedAt"] = _now_iso()
        prop.pop("hasConflict", None)
        prop.pop("canRevert", None)
        return _save_proposal(prop)


def revert_proposal(proposal_id: str) -> Dict[str, Any]:
    with _LOCK:
        prop = get_proposal(proposal_id)
        if prop.get("status") != "approved":
            raise StoreError("Only approved proposals can be reverted.")
        if prop.get("kind") in ("new_chapter", "new_section"):
            chapter = read_chapter(prop["chapterId"])
            if chapter["base_sha256"] != prop.get("mergedSha256"):
                raise ConflictError("Chapter was modified after merge; cannot auto-revert safely.")
            delete_chapter(prop["chapterId"])
            prop["status"] = "reverted"
            prop["revertedAt"] = _now_iso()
            prop.pop("hasConflict", None)
            prop.pop("canRevert", None)
            return _save_proposal(prop)
        else:
            chapter = read_chapter(prop["chapterId"])
            if chapter["base_sha256"] != prop.get("mergedSha256"):
                raise ConflictError("Chapter was modified after merge; cannot auto-revert safely.")
            backup_path = BACKUPS_DIR / f"{prop['id']}.md"
            restore_text = backup_path.read_text(encoding="utf-8") if backup_path.is_file() else prop.get("originalContent", "")
            update_chapter(prop["chapterId"], content=restore_text)
            if backup_path.exists():
                backup_path.unlink()
        prop["status"] = "reverted"
        prop["revertedAt"] = _now_iso()
        prop.pop("hasConflict", None)
        prop.pop("canRevert", None)
        return _save_proposal(prop)


def _render_notes_markdown(notes: List[Dict[str, Any]]) -> str:
    lines = ["# Recall Notes Log", "", "> Auto-synced from `notes/notes.json`.", ""]
    if not notes:
        lines.append("_No notes yet._")
        return "\n".join(lines) + "\n"
    ordered = sorted(notes, key=lambda n: (not bool(n.get("pinned")), n.get("createdAt", "")), reverse=False)
    for n in ordered:
        pin = "📌 " if n.get("pinned") else ""
        tag = n.get("tag", "Note")
        ch_title = n.get("chapterTitle") or n.get("chapterId") or "General"
        lines.append(f"- {pin}**[{tag}]** ({ch_title} · {n.get('createdAt', '')[:16]}): {n.get('text', '')}")
    return "\n".join(lines) + "\n"


def load_notes() -> List[Dict[str, Any]]:
    with _LOCK:
        ensure_layout()
        data = _read_json(NOTES_JSON, [])
        return data if isinstance(data, list) else []


def save_notes(notes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    with _LOCK:
        ensure_layout()
        _write_json(NOTES_JSON, notes)
        _atomic_write(NOTES_MD, _render_notes_markdown(notes))
        return notes


def add_note(text: str, tag: str = "Note", chapter_id: str = "", chapter_title: str = "", pinned: bool = False) -> Dict[str, Any]:
    clean = (text or "").strip()
    if not clean:
        raise StoreError("Note text is required.")
    safe_tag = tag if tag in ("Note", "Goal", "Mistake") else "Note"
    with _LOCK:
        notes = load_notes()
        note = {
            "id": _uid("note"),
            "chapterId": chapter_id,
            "chapterTitle": chapter_title,
            "tag": safe_tag,
            "pinned": bool(pinned),
            "text": clean,
            "createdAt": _now_iso(),
        }
        notes.append(note)
        save_notes(notes)
        _index_note(note)
        return note


def toggle_note_pin(note_id: str) -> Dict[str, Any]:
    with _LOCK:
        notes = load_notes()
        for n in notes:
            if n.get("id") == note_id:
                n["pinned"] = not bool(n.get("pinned"))
                save_notes(notes)
                _index_note(n)
                return n
        raise NotFoundError(f"Note not found: {note_id}")


def delete_note(note_id: str) -> Dict[str, Any]:
    with _LOCK:
        notes = load_notes()
        kept = [n for n in notes if n.get("id") != note_id]
        if len(kept) == len(notes):
            raise NotFoundError(f"Note not found: {note_id}")
        save_notes(kept)
        _index_delete("note", note_id)
        return {"deleted": note_id}


def _render_pomodoro_markdown(data: Dict[str, Any]) -> str:
    sessions = data.get("sessions", [])
    total_min = sum(int(s.get("minutes", 0)) for s in sessions)
    lines = [
        "# Recall Pomodoro Focus Log",
        "",
        "> Auto-synced from `notes/pomodoro.json`.",
        f"> Completed sessions: **{len(sessions)}** · Total focus: **{total_min} min**",
        "",
    ]
    if not sessions:
        lines.append("_No completed focus sessions yet._")
        return "\n".join(lines) + "\n"
    for s in reversed(sessions):
        lines.append(f"- **{s.get('minutes', 25)}m** on *{s.get('chapterTitle') or 'Study Session'}* ({s.get('completedAt', '')[:16]})")
    return "\n".join(lines) + "\n"


def load_pomodoro() -> Dict[str, Any]:
    with _LOCK:
        ensure_layout()
        raw = _read_json(POMODORO_JSON, {"settings": dict(DEFAULT_POMODORO_SETTINGS), "sessions": []})
        if not isinstance(raw, dict):
            raw = {"settings": dict(DEFAULT_POMODORO_SETTINGS), "sessions": []}
        settings = {**DEFAULT_POMODORO_SETTINGS, **(raw.get("settings") or {})}
        sessions = raw.get("sessions") if isinstance(raw.get("sessions"), list) else []
        return {"settings": settings, "sessions": sessions}


def save_pomodoro(data: Dict[str, Any]) -> Dict[str, Any]:
    with _LOCK:
        ensure_layout()
        clean = {
            "settings": {**DEFAULT_POMODORO_SETTINGS, **(data.get("settings") or {})},
            "sessions": data.get("sessions") if isinstance(data.get("sessions"), list) else [],
        }
        _write_json(POMODORO_JSON, clean)
        _atomic_write(POMODORO_MD, _render_pomodoro_markdown(clean))
        return clean


def log_pomodoro_session(chapter_title: str, minutes: int = 25, chapter_id: str = "") -> Dict[str, Any]:
    with _LOCK:
        pomo = load_pomodoro()
        entry = {
            "id": _uid("pomo"),
            "chapterId": chapter_id,
            "chapterTitle": (chapter_title or "Study Session").strip(),
            "minutes": max(1, min(int(minutes), 180)),
            "completedAt": _now_iso(),
        }
        pomo["sessions"].append(entry)
        return save_pomodoro(pomo)


def load_quizzes() -> List[Dict[str, Any]]:
    with _LOCK:
        ensure_layout()
        raw = _read_json(QUIZZES_JSON, [])
        return raw if isinstance(raw, list) else []


def save_quiz(title: str, questions: List[Dict[str, Any]], chapter_id: str = "", language: str = "en-IN") -> Dict[str, Any]:
    with _LOCK:
        quizzes = load_quizzes()
        quiz = {
            "id": _uid("quiz"),
            "chapterId": chapter_id,
            "title": (title or "Study Quiz").strip(),
            "language": language,
            "questions": questions,
            "createdAt": _now_iso(),
            "lastScore": None,
            "lastAttemptAt": None,
        }
        quizzes.append(quiz)
        _write_json(QUIZZES_JSON, quizzes)
        _index_quiz(quiz)
        return quiz


def record_quiz_score(quiz_id: str, score: int, total: int) -> Dict[str, Any]:
    with _LOCK:
        quizzes = load_quizzes()
        for q in quizzes:
            if q.get("id") == quiz_id:
                q["lastScore"] = f"{score}/{total}"
                q["lastAttemptAt"] = _now_iso()
                _write_json(QUIZZES_JSON, quizzes)
                return q
        raise NotFoundError(f"Quiz not found: {quiz_id}")


def delete_quiz(quiz_id: str) -> Dict[str, Any]:
    with _LOCK:
        quizzes = load_quizzes()
        kept = [q for q in quizzes if q.get("id") != quiz_id]
        if len(kept) == len(quizzes):
            raise NotFoundError(f"Quiz not found: {quiz_id}")
        _write_json(QUIZZES_JSON, kept)
        _index_delete("quiz", quiz_id)
        return {"deleted": quiz_id}


def search_recall(
    query: str,
    limit: int = 12,
    types: Optional[List[str]] = None,
    use_fts: bool = True,
) -> Dict[str, Any]:
    clean_q = (query or "").strip()
    if not clean_q:
        return {"chapters": [], "notes": [], "quizzes": [], "proposals": [], "results": [], "engine": "fts5" if search_index.FTS5_AVAILABLE else "token"}
    _sync_search_db()
    if not search_index.is_initialized():
        rebuild_search_index()

    hits = search_index.search(clean_q, types=types, limit=max(limit * 2, 24), use_fts=use_fts)
    notes_by_id = {n.get("id"): n for n in load_notes()}
    quizzes_by_id = {qz.get("id"): qz for qz in load_quizzes()}
    props_by_id = {p.get("id"): p for p in list_proposals()}

    chap_hits: List[Dict[str, Any]] = []
    note_hits: List[Dict[str, Any]] = []
    quiz_hits: List[Dict[str, Any]] = []
    prop_hits: List[Dict[str, Any]] = []
    for h in hits:
        ht = h["type"]
        if ht == "chapter" and len(chap_hits) < limit:
            chap_hits.append({
                "id": h["id"],
                "title": h["title"],
                "sectionTitle": h["subtitle"],
                "snippet": h["snippet"],
                "highlights": h["highlights"],
                "score": h["score"],
            })
        elif ht == "note" and len(note_hits) < limit:
            full_note = notes_by_id.get(h["id"])
            if full_note:
                note_hits.append({**full_note, "snippet": h["snippet"], "highlights": h["highlights"], "score": h["score"]})
        elif ht == "quiz" and len(quiz_hits) < limit:
            full_quiz = quizzes_by_id.get(h["id"])
            if full_quiz:
                quiz_hits.append({**full_quiz, "snippet": h["snippet"], "highlights": h["highlights"], "score": h["score"]})
        elif ht == "proposal" and len(prop_hits) < limit:
            full_prop = props_by_id.get(h["id"])
            if full_prop:
                prop_hits.append({
                    "id": full_prop["id"],
                    "summary": full_prop.get("summary", ""),
                    "status": full_prop.get("status", "pending"),
                    "chapterId": full_prop.get("chapterId", ""),
                    "snippet": h["snippet"],
                    "highlights": h["highlights"],
                    "score": h["score"],
                })
    return {
        "chapters": chap_hits,
        "notes": note_hits,
        "quizzes": quiz_hits,
        "proposals": prop_hits,
        "results": hits[:limit],
        "engine": "fts5" if (use_fts and search_index.FTS5_AVAILABLE) else "token",
    }


def get_study_context() -> Dict[str, Any]:
    notes = load_notes()
    pomo = load_pomodoro()
    quizzes = load_quizzes()
    proposals = list_proposals(status="pending")
    return {
        "chapterCount": len(list_chapters()),
        "pendingProposalCount": len(proposals),
        "recentNotes": list(reversed(notes[-10:])),
        "pinnedGoals": [n for n in notes if n.get("pinned") or n.get("tag") == "Goal"][-5:],
        "recentMistakes": [n for n in notes if n.get("tag") == "Mistake"][-5:],
        "pomodoro": {
            "sessionCount": len(pomo["sessions"]),
            "totalMinutes": sum(int(s.get("minutes", 0)) for s in pomo["sessions"]),
            "recentSessions": list(reversed(pomo["sessions"][-5:])),
        },
        "quizzes": [
            {"id": q["id"], "title": q["title"], "chapterId": q.get("chapterId"), "lastScore": q.get("lastScore")}
            for q in quizzes[-10:]
        ],
    }


def get_book_snapshot() -> Dict[str, Any]:
    with _LOCK:
        ensure_layout()
        proposals = _load_all_proposals_unlocked()
        return {
            "sections": list_sections(proposals=proposals),
            "proposals": proposals,
            "notes": load_notes(),
            "pomodoro": load_pomodoro(),
            "quizzes": load_quizzes(),
        }
