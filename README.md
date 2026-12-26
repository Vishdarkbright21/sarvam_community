# Recall — Remember What You Need

> **Multi-user, BYOK (Bring Your Own Key) Study OS powered by Sarvam AI**  
> Built on **FastAPI + PostgreSQL (Neon)** with **AES-256-GCM encrypted per-user Sarvam API keys**, Pull-Request AI edits (`base_sha256` diff + one-click revert), offline-first browser caching (IndexedDB + sync queue), **12 Sarvam AI integrations**, and **per-user remote MCP (`POST /api/mcp`)** across **11 Indian languages + English + Hinglish**.

---

## Architecture

```mermaid
flowchart LR
  UI["Browser SPA (PWA + User-Scoped IndexedDB)"] -->|HTTPS + Cookie + CSRF| API["app_fastapi.py (FastAPI + Uvicorn)"]
  MCP["Remote MCP Clients (Cursor / Claude / Antigravity)"] -->|Bearer rcl_... token| RMCP["POST /api/mcp (16 Isolated Tools)"]
  RMCP --> API
  API --> VAULT["crypto_vault.py (AES-256-GCM, user_id AAD)"]
  API --> PG["pg_store.py (PostgreSQL / Neon, user_id scoped)"]
  API --> AI["sarvam_service.py & sarvam_extensions.py"]
  AI -->|Caller's decrypted key only| SARVAM["Sarvam AI Platform"]
```

- **Strict per-user isolation:** Every row (`chapters`, `proposals`, `notes`, `quizzes`, `pomodoro_sessions`, `sessions`, `idempotency_keys`, `ai_cache`) is scoped by `user_id NOT NULL` with `ON DELETE CASCADE`.
- **Encrypted BYOK:** Each user saves their own `SARVAM_API_KEY` in **Settings**. Keys are encrypted with AES-256-GCM using `user_id` as AAD, decrypted strictly in memory per request via `ContextVar`, never logged, and returned only masked (`••••F87P`). There is **no shared server-key fallback** in multi-user mode.
- **Browser isolation:** IndexedDB (`recall_db_<userId>`) and `localStorage` preferences (`recall_prefs_v2_<userId>`) are namespaced by user and wiped on logout / account deletion.
- **Legacy local mode:** `server.py` + `mcp_server.py` (29 stdio tools) remain available for single-user local disk workflows.

---

## Sarvam AI Stack (12 Real Integrations)

| # | Capability | Model / SDK Method | Where It's Used in Recall |
| --- | --- | --- | --- |
| 1 | **Sarvam 105B** | `client.chat.completions` (`sarvam-105b`, `sarvam-105b-conversations`) | Quizzes, PR edit proposals, explanations, Speak-to-Recall grading |
| 2 | **Token Factory** | `client.chat.completions_v2` + `list_models_v2` | Live model picker across Quiz, Explain, PR Edit, Grade Recall, Voice Tutor |
| 3 | **Sarvam Prism** | `client.decisions.create` (`sarvam-prism`) | Instant chapter triage (difficulty + study mode), note auto-tagging, PR merge-risk check |
| 4 | **Sarvam Dictate** | `client.dictate.transcribe` (`dictate-v1`) | Clean dictated study notes using active chapter vocabulary |
| 5 | **Saaras STT** | `client.speech_to_text.transcribe` (`saaras:v3`) | Voice notes, audio upload, Speak-to-Recall answers, Voice Tutor mic input |
| 6 | **Bulbul TTS** | `client.text_to_speech.convert` (`bulbul:v4-flash`) | Chunked full-chapter Read Aloud with tutor voices, speed control (`0.8x`–`1.5x`), and glossary support |
| 7 | **Translate & Mayura** | `sarvam-translate:v1` & `mayura:v1` | Bilingual reader (`Original` / `Translation` / `Split`) + Translate PR (`formal`, `colloquial`, `code-mixed` Hinglish) |
| 8 | **Language ID & Transliterate** | `identify_language`, `transliterate` | Auto-detect chapter language/script & convert Roman ↔ native script |
| 9 | **Document AI** | `client.doc_ai.parse` | Smart PDF import for printed, handwritten, scanned, and table-heavy PDFs into reviewable PRs |
| 10 | **Voice Tutor Agent** | Multi-turn `saaras:v3` + LLM + `bulbul:v4-flash` | Dedicated **Voice** tab for grounded conversational study sessions |
| 11 | **Pronunciation Dictionary** | `client.pronunciation_dictionary` | Technical acronym glossaries (`term=spoken`) passed as `dict_id` into `bulbul:v4-flash` |
| 12 | **MCP (Remote + Local)** | `remote_mcp.py` (**16** HTTP tools) & `mcp_server.py` (**29** stdio tools) | Proposal-only agent workflows for Cursor, Claude Desktop, Antigravity, and Cowork |

**Supported Languages:** `en-IN`, `hi-IN`, `hinglish`, `bn-IN`, `ta-IN`, `te-IN`, `mr-IN`, `gu-IN`, `kn-IN`, `ml-IN`, `pa-IN`, `od-IN`.

---

## Quick Start (Multi-User BYOK + PostgreSQL)

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Create `.env` from `.env.example` and set:
   ```env
   DATABASE_URL=postgresql://<user>:<pass>@<host>/<db>?sslmode=require
   RECALL_MASTER_KEY=<64-hex-char-random-key>
   RECALL_COOKIE_SECURE=0
   ```
   Generate `RECALL_MASTER_KEY` with:
   ```bash
   python -c "import secrets; print(secrets.token_hex(32))"
   ```
3. Start the server (schema initializes automatically from `db_schema.sql`):
   ```bash
   uvicorn app_fastapi:app --host 127.0.0.1 --port 8000
   ```
4. Open `http://127.0.0.1:8000`, click **Create Account**, and save your personal Sarvam API key in **Settings**.

---

## Remote MCP (`POST /api/mcp` — 16 Per-User Tools)

Each user creates a revocable Bearer token (`rcl_...`) in **Settings → MCP / API Tokens** and points their MCP client to:
- **Endpoint:** `https://<your-domain>/api/mcp`
- **Header:** `Authorization: Bearer <rcl_token>`
- **Protocol:** JSON-RPC 2.0 (`initialize`, `tools/list`, `tools/call`)
- **Tools:** `list_chapters`, `read_chapter`, `search_recall`, `get_study_context`, `list_proposals`, `get_proposal`, `propose_chapter_edit`, `propose_new_chapter`, `add_note`, `sarvam_generate_quiz`, `sarvam_translate_pr`, `sarvam_explain_chapter`, `sarvam_detect_language`, `sarvam_transliterate`, `sarvam_prism_triage`, `sarvam_prism_classify_note`

*(For local single-user disk usage, run `python mcp_server.py` over stdio — 29 tools.)*

---

## Security & Offline Guarantees
- **Auth & Sessions:** Open signup, `scrypt` password hashes, DB-backed revocable `HttpOnly` + `Secure` + `SameSite=Lax` sessions, CSRF validation on cookie mutations, and per-user rate limits.
- **No silent key leakage:** Global SQLite AI cache is disabled in multi-user BYOK mode; losing/changing `RECALL_MASTER_KEY` invalidates stored encrypted keys (users simply re-enter theirs).
- **Proposal-only AI safety:** AI and MCP edits wait in **Pull Requests** until approved in the diff viewer; `base_sha256` detects concurrent edits and supports one-click revert.
- **Offline (after sign-in):** Cached chapters, notes, saved quizzes, Pomodoro timer, themes, search, and offline sync queue (`sync.js`). Full PWA Service Worker (`sw.js`) requires `https://` or `localhost`.

---

## Deploy (Render / Railway / Fly / Cloud Run / EC2)

A ready-to-use `Dockerfile`, `Procfile`, and `render.yaml` are included.

Required environment variables in production:
```env
DATABASE_URL=postgresql://<user>:<pass>@<host>/<db>?sslmode=require
RECALL_MASTER_KEY=<permanent-64-hex-chars>
RECALL_COOKIE_SECURE=1
RECALL_AI_RATE_LIMIT_PER_MIN=30
```

Verify after deploy:
```bash
curl https://<your-domain>/api/health
# Expect: {"ok": true, "mode": "multi-user-byok", "auth_required": true, "db_ok": true, "vault_configured": true, ...}
```

---

## Verify Locally

```bash
python -m unittest discover -s tests -v
node --check static/app.js
node --check static/db.js
node --check static/extensions.js
node --check static/markdown.js
node --check static/sw.js
node --test tests/frontend.test.mjs
```
