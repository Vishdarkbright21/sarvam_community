# Recall — Read, Quiz, Remember

> **Track:** Learn a New Skill · Built with **Sarvam AI**  
> An **empty, ready-to-fill GitBook-style study OS** combining the full disk-backed architecture of `interviews` (`recall_store.py` + `mcp_server.py` + `reviews/` + `notes/`) with **5 Sarvam AI products** across **11 Indian languages**.

---

## Clean Empty Start
Recall ships with **zero preloaded chapters, notes, or quizzes**. Add your own material via:
1. **Upload PDF** in the browser (`pypdf` splits into `chapters/pdf-imports/`).
2. **+ New Chapter** manual Markdown editor.
3. **MCP (`mcp_server.py`)** from Antigravity, Cursor, or Claude Desktop — proposal-only writes into `reviews/proposals/` that wait for your approval!

---

## Disk Architecture (100% Shared Between Browser UI & MCP)

```text
chapters/<section>/<chapter>.md      ← Live approved Markdown chapters
reviews/sections.json                ← Declarative collapsible section overlay
reviews/proposals/<id>.json          ← Pending / approved / rejected / reverted PRs (with base_sha256)
reviews/backups/<id>.md              ← Pre-merge snapshot for one-click Revert Merge
notes/notes.json → NOTES_LOG.md      ← Tagged (Note/Goal/Mistake) & pinned notes, auto-synced
notes/pomodoro.json → POMODORO_LOG.md← Focus session history & chime settings, auto-synced
quizzes/quizzes.json                 ← Offline-playable MCQ quiz bank & attempt scores
cache/                               ← Gitignored derived caches (search.db, ai_cache.db, tts/*.wav)
```

Browser **IndexedDB** (`recall_db`: `meta`, `chapters`, `ai_cache` with binary TTS `Blob`s, and `outbox`) caches the workspace for offline reading, search, quizzes, notes, and queued edits (with one-time migration from legacy `localStorage`).

## Phase 1 Dependability & Efficiency
- **Auth (`auth.py`)**: Single-user `scrypt` password hashing (`python auth.py --hash-password`), HMAC-signed `HttpOnly; SameSite=Lax` cookies, `Bearer` / `X-API-Key` token auth, CSRF + `Origin` validation, 5/15m login lockout, and SQLite-persisted logout revocations. Off on `127.0.0.1` by default; strictly required when binding non-loopback `HOST` or `RECALL_REQUIRE_AUTH=1`.
- **Deployment safety (`server.py`)**: Security headers (`CSP`, `nosniff`, `DENY`, `Referrer-Policy`, `Permissions-Policy`, `HSTS` under HTTPS), strict CORS allowlist, per-route body caps, 30s socket timeout, rate limits (`429` + `Retry-After`), `ETag`/`304` on static assets, `SIGTERM` shutdown, `%PDF-` magic-byte checks, and HTTPS + 25 MB bounded download guard on Doc AI output.
- **Full-text search (`search_index.py`)**: SQLite FTS5 (`unicode61`, BM25) over chapters, notes, quiz questions/options/explanations, and PRs, with persistent connection reuse, incremental updates, token fallback, `POST /api/search/rebuild`, and offline IndexedDB search.
- **AI caching & idempotency (`ai_cache.py`)**: Content-addressed SQLite WAL cache + `cache/tts/*.wav` with TTL, LRU cap (`RECALL_CACHE_MAX_MB`), `X-Recall-Cache: HIT|MISS`, `force_refresh`, `GET /api/cache/stats`, `POST /api/cache/clear`, and `Idempotency-Key` replay on mutating create/log endpoints. Quizzes remain uncached by default (`cache: true` opts in).
- **Stronger Markdown & offline retry queue (`static/markdown.js`, `static/sync.js`)**: Placeholder-protected inline spans, URL allowlist, aligned GFM tables, task lists, nested lists, code fences with Copy button, and exponential-backoff outbox with `401` pause, `409` conflict, and `4xx` dead-letter handling.

---

## Sarvam AI Products Used (6 Products)

| # | Sarvam Product | Model / Method | Where It's Used |
| --- | --- | --- | --- |
| 1 | **Chat Completions** | `sarvam-105b` & `sarvam-105b-conversations` | Quizzes, PR edit proposals, explanations, Speak-to-Recall grading, and `sarvam_review.py` |
| 2 | **Text-to-Speech (TTS)** | `bulbul:v4-flash` | Full-chapter chunked Read Aloud with tutor voices & speed control (`0.8x`–`1.5x`) |
| 3 | **Text Translation** | `sarvam-translate:v1` & `mayura:v1` | Bilingual viewer (`Original` / `Translation` / `Split`) + Translate PR (`formal`, `colloquial`, `code-mixed` Hinglish) |
| 4 | **Speech-to-Text (STT)** | `saaras:v3` | Voice Note recording, audio upload & Speak-to-Recall spoken answers |
| 5 | **Language ID & Transliteration** | `identify_language`, `transliterate` | Auto-detect chapter language/script & convert Roman ↔ native script |
| 6 | **Document AI** | `doc_ai.parse` | **Smart PDF (Doc AI)** for printed, handwritten, scanned & table-heavy PDFs → structured Markdown PRs |

**Supported Languages (11 Indian languages + English + Hinglish):** `hi-IN`, `bn-IN`, `ta-IN`, `te-IN`, `mr-IN`, `gu-IN`, `kn-IN`, `ml-IN`, `pa-IN`, `od-IN`, `en-IN`, `hinglish`.

---

## MCP Server (`mcp_server.py` — 23 Tools, Pure Stdlib)

Connect any MCP client:
```json
{
  "mcpServers": {
    "recall": {
      "command": "python",
      "args": ["<path-to-repo>/mcp_server.py"]
    }
  }
}
```

- **Read & Context:** `list_chapters`, `read_chapter`, `search_recall`, `get_study_context`, `list_proposals`, `get_proposal`
- **Proposal-Only Writes:** `propose_replace_snippet`, `propose_append_section`, `propose_chapter_edit`, `propose_new_chapter`, `propose_new_section`, `update_proposal`, `import_pdf_to_proposals`
- **Sarvam-Powered Tools (online):** `sarvam_generate_quiz`, `sarvam_translate_pr` (`formal` / `colloquial` / `code-mixed` via `mayura:v1`), `sarvam_explain_chapter`, `sarvam_detect_language`, `sarvam_transliterate`, `sarvam_doc_ai_parse_pdf`, `sarvam_tts`, `sarvam_stt_transcribe`, `sarvam_grade_recall`, `sarvam_code_review`
- **Resources:** `recall://<chapter_id>`, `notes://recent`, `pomodoro://summary`, `quizzes://all`
- **Prompts:** `refine_chapter`, `add_recall_qa`, `audit_chapter`

---

## Offline vs. Online
- **Works Offline:** Reading cached chapters, Markdown editing (synced when online), Light/Sepia/Dark themes, `Ctrl+K` search, TOC, Markdown tables, saved quizzes & retakes, Notes Log, Pomodoro timer & Markdown exports.
- **Requires Internet:** All Sarvam AI features (Chat, TTS, Translate, STT, Language ID, Transliteration) — both in the browser UI and via Sarvam-powered MCP tools.

---

## Quick Start & Deploy
From Windows PowerShell, run:
```powershell
.\run.ps1
```
The script creates `.venv` when needed, installs the listed dependencies, and starts the app at `http://127.0.0.1:8000`. On macOS/Linux, use `python3 -m venv .venv`, then `.venv/bin/python -m pip install -r requirements.txt` and `.venv/bin/python server.py`. Add `SARVAM_API_KEY` to `.env` to enable Sarvam AI features. For deployment (Render/Railway/Fly), set `SARVAM_API_KEY`; the included `Procfile` binds to `0.0.0.0` and reads the platform's `PORT`.

## Verify
```bash
python -m unittest discover -s tests -v
node --check static/markdown.js
node --check static/db.js
node --check static/sync.js
node --check static/app.js
node --check static/sw.js
node --test tests/frontend.test.mjs
```
