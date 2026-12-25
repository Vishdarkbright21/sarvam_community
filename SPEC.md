# Recall — Full `interviews` Architecture + Sarvam AI Spec

## Goal
Implement the full disk-backed **Recall** architecture from `C:\Users\Vishwajeet Maurya\Desktop\interviews` (`recall_store.py` + `mcp_server.py` + `server.py` + GitBook SPA) combined with **all 5 Sarvam AI products** (`sarvam-105b` / `sarvam-105b-conversations`, `bulbul:v4-flash`, `sarvam-translate:v1`, `saaras:v3`, `identify_language` / `transliterate`).

Starts **completely empty** (zero preloaded chapters, notes, or quizzes) so the user can populate everything via **MCP**, **PDF upload**, or manual creation.

## Disk Layout (Single Source of Truth)
- `chapters/` — Markdown chapter files organized under section folders (`<section-slug>/<chapter-slug>.md`).
- `reviews/sections.json` — declarative overlay listing section titles and ordered chapter entries.
- `reviews/proposals/<id>.json` — open/merged/rejected/reverted PR proposals with `base_sha256`, unified diff, and rationale.
- `reviews/backups/<id>.md` — exact pre-merge snapshot used for one-click **Revert Merge**.
- `notes/notes.json` → auto-synced `notes/NOTES_LOG.md`.
- `notes/pomodoro.json` → auto-synced `notes/POMODORO_LOG.md`.
- `quizzes/quizzes.json` — shared offline MCQ quiz bank with attempt history and scores.
- Browser `localStorage` caches the latest `/api/book` snapshot so reading, notes viewing, saved quizzes, and Pomodoro keep working offline.

## MCP Server (`mcp_server.py` — Pure Stdlib JSON-RPC over stdio)
- Read & Context: `list_chapters`, `read_chapter`, `search_recall`, `get_study_context`, `list_proposals`, `get_proposal`
- Proposal-Only Writes: `propose_replace_snippet`, `propose_append_section`, `propose_chapter_edit`, `propose_new_chapter`, `propose_new_section`, `update_proposal`, `import_pdf_to_proposals`
- Sarvam-Powered Tools: `sarvam_generate_quiz`, `sarvam_translate_pr`, `sarvam_explain_chapter`, `sarvam_detect_language`, `sarvam_transliterate`
- Resources: `recall://<chapter_id>`, `notes://recent`, `pomodoro://summary`, `quizzes://all`
- Prompts: `refine_chapter`, `add_recall_qa`, `audit_chapter`

## Safety Invariants
1. MCP write tools **never** mutate live chapters directly; every chapter edit/addition goes through `reviews/proposals/` and waits for user approval.
2. Atomic temp-file writes (`os.replace`) for JSON and Markdown files.
3. Path traversal blocked on all chapter/section IDs via `Path.resolve().is_relative_to(...)`.
4. `base_sha256` checked on merge to detect concurrent edits; `merged_sha256` checked before revert.
5. `SARVAM_API_KEY` stays strictly server-side in `.env`.
6. Online vs offline remains honest: Sarvam AI APIs require internet; local reading, notes, Pomodoro, search, themes, and saved quizzes work offline.
