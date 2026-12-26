# Recall — Remember What You Need

> **Track:** Learn a New Skill · Built with **Sarvam AI**  
> A disk-backed, GitBook-style study OS combining local-first offline reading, Pull-Request AI edits (`base_sha256` + diff + one-click revert), a **29-tool MCP server**, and **12 Sarvam AI integrations** across **11 Indian languages + Hinglish**.

---

## Architecture

```mermaid
flowchart LR
  UI["Browser SPA (PWA + IndexedDB)"] -->|HTTP + CSRF| SRV["server.py (ThreadingHTTPServer)"]
  MCP["MCP Clients (Cowork / Cursor / Claude / Antigravity)"] -->|stdio JSON-RPC| MS["mcp_server.py (29 Tools)"]
  SRV --> STORE["recall_store.py (Atomic Disk Store)"]
  MS --> STORE
  STORE --> CH["chapters/ (Markdown)"]
  STORE --> PR["reviews/proposals/ & backups/"]
  STORE --> NT["notes/ & quizzes/ & cache/"]
  SRV --> AI["sarvam_service.py & sarvam_extensions.py"]
  MS --> AI
  AI --> SARVAM["Sarvam AI Platform"]
```

---

## Sarvam AI Stack (12 Real Integrations)

| # | Sarvam Capability | Model / SDK Method | Where It's Used in Recall |
| --- | --- | --- | --- |
| 1 | **Sarvam 105B** | `client.chat.completions` (`sarvam-105b`, `sarvam-105b-conversations`) | Quizzes, PR edit proposals, explanations, Speak-to-Recall grading, code review |
| 2 | **Token Factory** | `client.chat.completions_v2` + `list_models_v2` (`gemma4`, `glm5.3`, `glm5.3-flash`, `deepseekv4.1-flash-1017`, `deepseekv4-pro`, `qwen38-27b`, `kimi-k3.1-pro`) | Live model selector across Quiz, Explain, PR Edit, Grade Recall, and Voice Tutor |
| 3 | **Sarvam Prism** | `client.decisions.create` (`sarvam-prism`) | Instant System-1 chapter triage (difficulty + study mode), note auto-tagging (`Note`/`Goal`/`Mistake`), and PR merge-risk check |
| 4 | **Sarvam Dictate** | `client.dictate.transcribe` (`dictate-v1`) | Clean dictated study notes that strip fillers/self-corrections and inject active chapter vocabulary |
| 5 | **Saaras STT** | `client.speech_to_text.transcribe` (`saaras:v3`) | Voice Note recording, audio upload, Speak-to-Recall spoken answers, and Voice Tutor mic input |
| 6 | **Bulbul TTS** | `client.text_to_speech.convert` (`bulbul:v4-flash`) | Chunked full-chapter Read Aloud with tutor voices, speed control (`0.8x`–`1.5x`), and Pronunciation Dictionary support |
| 7 | **Translate & Mayura** | `sarvam-translate:v1` & `mayura:v1` | Bilingual reader (`Original` / `Translation` / `Split`) + Translate PR (`formal`, `colloquial`, `code-mixed` Hinglish) |
| 8 | **Language ID & Transliterate** | `identify_language`, `transliterate` | Auto-detect chapter language/script & convert Roman ↔ native script |
| 9 | **Document AI** | `client.doc_ai.parse` | Smart PDF import for printed, handwritten, scanned, and table-heavy PDFs into reviewable PRs |
| 10 | **Voice Tutor Agent** | Multi-turn `saaras:v3` + `sarvam-105b-conversations` / Token Factory + `bulbul:v4-flash` | Dedicated **Voice** tab for grounded conversational study sessions with spoken replies |
| 11 | **Pronunciation Dictionary** | `client.pronunciation_dictionary` | Technical acronym glossaries (`term=spoken`) passed directly as `dict_id` into `bulbul:v4-flash` |
| 12 | **MCP Server (Cowork-ready)** | Pure stdlib JSON-RPC (`mcp_server.py`, **29 tools**) | Proposal-only agent workflows for Cowork, Antigravity, Cursor, and Claude Desktop |

> Note on Voice Tutor & Cowork: The Voice Tutor orchestrates Sarvam's live STT, Conversations/Token Factory LLM, and Bulbul TTS APIs in-app (not the separate hosted telephony dashboard). MCP exposes Recall to agent workspaces like Antigravity, Cursor, Claude Desktop, and MCP-compatible Cowork flows.

**Supported Languages (11 Indian languages + English + Hinglish):** `hi-IN`, `bn-IN`, `ta-IN`, `te-IN`, `mr-IN`, `gu-IN`, `kn-IN`, `ml-IN`, `pa-IN`, `od-IN`, `en-IN`, `hinglish`.

---

## Clean Disk Layout (Shared Between Browser UI & MCP)

```text
chapters/<section>/<chapter>.md      ← Live approved Markdown chapters
reviews/sections.json                ← Declarative collapsible section overlay
reviews/proposals/<id>.json          ← Pending / approved / rejected / reverted PRs (base_sha256)
reviews/backups/<id>.md              ← Pre-merge snapshot for one-click Revert Merge
notes/notes.json → NOTES_LOG.md      ← Tagged (Note/Goal/Mistake) & pinned notes, auto-synced
notes/pomodoro.json → POMODORO_LOG.md← Focus session history & chime settings, auto-synced
quizzes/quizzes.json                 ← Offline-playable MCQ quiz bank & attempt scores
cache/                               ← Persistent SQLite FTS5 search index + LRU AI/TTS response cache
```

---

## MCP Server (`mcp_server.py` — 29 Tools, Pure Stdlib)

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
- **Sarvam-Powered Tools:** `sarvam_generate_quiz`, `sarvam_translate_pr`, `sarvam_explain_chapter`, `sarvam_detect_language`, `sarvam_transliterate`, `sarvam_doc_ai_parse_pdf`, `sarvam_tts`, `sarvam_stt_transcribe`, `sarvam_grade_recall`, `sarvam_code_review`, `sarvam_list_models`, `sarvam_prism_triage`, `sarvam_prism_classify_note`, `sarvam_dictate_note`, `sarvam_voice_tutor_turn`, `sarvam_studio_list_pronunciations`

---

## Security & Offline Guarantees
- **Auth auto-required on non-loopback hosts** (`HOST=0.0.0.0`): scrypt password hashes (`python auth.py --hash-password`), signed session cookies, CSRF tokens, CORS origin allowlist, rate limiting, CSP headers, and idempotency keys.
- **Proposal-only AI safety:** AI and MCP chapter edits never overwrite live Markdown until approved in the diff viewer; `base_sha256` catches concurrent edits.
- **Offline:** Cached reading, editing queue (`sync.js`), Light/Sepia/Dark themes, search, saved quizzes, Notes Log, Pomodoro timer, and cached TTS audio playback.
- **Online:** Live Sarvam AI calls (105B, Token Factory, Prism, Dictate, Saaras, Bulbul, Translate/Mayura, Language ID/Transliterate, Document AI, Pronunciation Dictionary).

---

## Quick Start

```bash
pip install -r requirements.txt
# Copy .env.example to .env and set SARVAM_API_KEY
python server.py
```
Open `http://127.0.0.1:8000`.

## Deploy Live Link (Render / Railway / Fly)
A ready-to-use `render.yaml` Blueprint and `Procfile` are included:
1. Push this repo to GitHub and connect it to [Render](https://render.com) → **New Blueprint**.
2. Generate a password hash locally: `python auth.py --hash-password`
3. Set `SARVAM_API_KEY` and `RECALL_PASSWORD_HASH` in Render's environment variables.
4. Deploy — Render starts `HOST=0.0.0.0 python server.py` and probes `/api/health`.

## Verify

```bash
python -m unittest discover -s tests -v
node --check static/app.js
node --check static/extensions.js
node --check static/sw.js
node --test tests/frontend.test.mjs
```
