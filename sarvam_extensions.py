import json
import re
import time
from typing import Any, Dict, List, Optional, Sequence

import ai_cache
from sarvam_service import (
    CONVERSATIONS_MODEL,
    DICTATE_MODEL,
    MAX_AUDIO_BYTES,
    PRISM_MODEL,
    SUPPORTED_LANGUAGES,
    _make_client,
    _resolve_indian_code,
    _truncate_for_prompt,
    resolve_chat_model,
    synthesize_speech,
)

VALID_DICTATE_PRESETS = {"none", "light", "clean"}
MIME_MAP = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "ogg": "audio/ogg",
    "opus": "audio/opus",
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "webm": "audio/webm",
    "flac": "audio/flac",
}
DIFFICULTY_LABELS = ["Introductory", "Foundational", "Intermediate", "Advanced", "Deep Specialist"]
RISK_LABELS = ["Minimal", "Low", "Moderate", "High", "Critical"]
MAX_HISTORY_TURNS = 10


def _answer_to_dict(answer: Any) -> Dict[str, Any]:
    if hasattr(answer, "model_dump"):
        return answer.model_dump()
    if isinstance(answer, dict):
        return answer
    return {"value": str(answer)}


def prism_classify_note(text: str) -> Dict[str, Any]:
    sample = (text or "").strip()
    if not sample:
        raise ValueError("Note text is required for Prism classification.")
    started = time.perf_counter()
    client = _make_client()
    resp = client.decisions.create(
        model=PRISM_MODEL,
        state=sample[:4000],
        questions={
            "tag": {
                "type": "choice",
                "instructions": "Classify this study note into the single best Recall tag.",
                "criteria": {
                    "Note": "A factual summary, concept definition, formula, or reference point.",
                    "Goal": "A future study plan, target, task, or reminder to learn something.",
                    "Mistake": "A misconception, error, confusion, forgotten detail, or wrong answer.",
                },
            },
            "needs_review": {
                "type": "noul",
                "instructions": "Should the learner revisit this item during spaced active recall?",
            },
        },
    )
    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    tag_ans = _answer_to_dict(resp.answers["tag"])
    review_ans = _answer_to_dict(resp.answers["needs_review"])
    probs = {k: round(float(v), 4) for k, v in (tag_ans.get("probabilities") or {}).items()}
    return {
        "model": resp.model or PRISM_MODEL,
        "tag": str(tag_ans.get("choice", "Note")),
        "confidence": round(float(tag_ans.get("confidence", 0.0)), 4),
        "probabilities": probs,
        "needs_review_prob": round(float(review_ans.get("noul", 0.0)), 4),
        "latency_ms": latency_ms,
    }


def prism_triage_chapter(title: str, content: str) -> Dict[str, Any]:
    clean_content = (content or "").strip()
    if not clean_content:
        raise ValueError("Chapter content is required for Prism triage.")
    state = f"Chapter title: {title.strip() or 'Untitled'}\n\n{clean_content[:8000]}"
    started = time.perf_counter()
    client = _make_client()
    resp = client.decisions.create(
        model=PRISM_MODEL,
        state=state,
        questions={
            "difficulty": {
                "type": "score",
                "instructions": "Rate the conceptual difficulty of this study chapter for a learner.",
                "criteria": DIFFICULTY_LABELS,
            },
            "study_mode": {
                "type": "choice",
                "instructions": "Select the most effective primary study technique for this chapter.",
                "criteria": {
                    "active-recall": "Concept-heavy notes best learned by self-quizzing and speaking back explanations.",
                    "worked-examples": "Procedural, math, coding, or problem-solving content needing step-by-step practice.",
                    "flashcards": "Definitions, terms, dates, or formulas best memorized via short pairs.",
                    "deep-read": "Dense narrative or foundational architecture needing slow first-pass comprehension.",
                },
            },
            "needs_prerequisites": {
                "type": "noul",
                "instructions": "Does this chapter assume significant prior domain knowledge?",
            },
        },
    )
    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    diff_ans = _answer_to_dict(resp.answers["difficulty"])
    mode_ans = _answer_to_dict(resp.answers["study_mode"])
    prereq_ans = _answer_to_dict(resp.answers["needs_prerequisites"])
    raw_score = float(diff_ans.get("score", 2.0))
    idx = max(0, min(int(round(raw_score)), len(DIFFICULTY_LABELS) - 1))
    return {
        "model": resp.model or PRISM_MODEL,
        "difficulty_score": round(raw_score, 2),
        "difficulty_label": DIFFICULTY_LABELS[idx],
        "difficulty_confidence": round(float(diff_ans.get("confidence", 0.0)), 4),
        "study_mode": str(mode_ans.get("choice", "active-recall")),
        "study_mode_confidence": round(float(mode_ans.get("confidence", 0.0)), 4),
        "study_mode_probabilities": {k: round(float(v), 4) for k, v in (mode_ans.get("probabilities") or {}).items()},
        "needs_prerequisites_prob": round(float(prereq_ans.get("noul", 0.0)), 4),
        "latency_ms": latency_ms,
    }


def prism_review_proposal(summary: str, rationale: str, diff_lines: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    preview_lines: List[str] = []
    for row in list(diff_lines)[:160]:
        kind = str(row.get("type", "context"))
        if kind == "context" and len(preview_lines) > 80:
            continue
        prefix = "+" if kind == "add" else ("-" if kind == "del" else " ")
        text = str(row.get("right") if kind != "del" else row.get("left") or "")
        preview_lines.append(f"{prefix} {text}")
    state = (
        f"PR Summary: {summary.strip()}\n"
        f"Rationale: {rationale.strip()}\n\n"
        "Unified diff excerpt:\n" + "\n".join(preview_lines)[:6000]
    )
    started = time.perf_counter()
    client = _make_client()
    resp = client.decisions.create(
        model=PRISM_MODEL,
        state=state,
        questions={
            "risk": {
                "type": "score",
                "instructions": "Rate the risk that merging this proposed edit loses factual information or breaks structure.",
                "criteria": RISK_LABELS,
            },
            "scope": {
                "type": "choice",
                "instructions": "Classify the scope of this proposed chapter edit.",
                "criteria": {
                    "typo-polish": "Minor wording, formatting, or typo cleanup.",
                    "enhancement": "Adds examples, summaries, structure, or clarifications.",
                    "translation": "Translates content into another language or script.",
                    "rewrite": "Substantially rewrites or removes existing chapter content.",
                },
            },
            "safe_to_merge": {
                "type": "noul",
                "instructions": "Does this edit look focused and safe to approve after a quick skim?",
            },
        },
    )
    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    risk_ans = _answer_to_dict(resp.answers["risk"])
    scope_ans = _answer_to_dict(resp.answers["scope"])
    safe_ans = _answer_to_dict(resp.answers["safe_to_merge"])
    raw_risk = float(risk_ans.get("score", 1.0))
    idx = max(0, min(int(round(raw_risk)), len(RISK_LABELS) - 1))
    return {
        "model": resp.model or PRISM_MODEL,
        "risk_score": round(raw_risk, 2),
        "risk_label": RISK_LABELS[idx],
        "scope": str(scope_ans.get("choice", "enhancement")),
        "scope_confidence": round(float(scope_ans.get("confidence", 0.0)), 4),
        "safe_to_merge_prob": round(float(safe_ans.get("noul", 0.5)), 4),
        "latency_ms": latency_ms,
    }


def extract_chapter_vocabulary(content: str, limit: int = 40) -> List[str]:
    text = str(content or "")
    if not text.strip():
        return []
    seen = set()
    terms: List[str] = []

    def add(raw: str) -> None:
        cleaned = raw.strip("`'\".,;:()[]{}<>").strip()
        if len(cleaned) < 2 or len(cleaned) > 64:
            return
        key = cleaned.lower()
        if key in seen or key.isdigit():
            return
        seen.add(key)
        terms.append(cleaned)

    for match in re.findall(r"`([A-Za-z0-9_.:/\-]{2,48})`", text):
        add(match)
    for match in re.findall(r"\b[a-z]+_[a-z0-9_]+\b", text):
        add(match)
    for match in re.findall(r"\b[A-Z][a-z]+[A-Z][A-Za-z0-9]*\b", text):
        add(match)
    for match in re.findall(r"\b[A-Z]{2,8}\b", text):
        add(match)
    return terms[: max(1, min(int(limit), 100))]


def dictate_study_note(
    audio_bytes: bytes,
    filename: str = "dictation.webm",
    language: str = "unknown",
    style_preset: str = "clean",
    chapter_content: str = "",
    chapter_title: str = "",
    *,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    if not audio_bytes:
        raise ValueError("Audio file is empty.")
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        raise ValueError("Audio exceeds the 10 MB limit.")
    preset = style_preset if style_preset in VALID_DICTATE_PRESETS else "clean"
    vocab_terms = extract_chapter_vocabulary(chapter_content)
    lang_code = None if language in ("", "unknown", "auto", "hinglish") else _resolve_indian_code(language)
    dictate_mode = "codemix" if language == "hinglish" else "transcribe"
    cache_key = ai_cache.make_cache_key(
        "dictate",
        DICTATE_MODEL,
        ai_cache.sha256_bytes(audio_bytes),
        {"language": lang_code or "auto", "mode": dictate_mode, "preset": preset, "vocab": vocab_terms[:20]},
    )
    if not force_refresh:
        cached = ai_cache.get_json(cache_key)
        if cached:
            return {**cached, "cached": True, "cache_key": cache_key[:12]}

    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "webm"
    mime = MIME_MAP.get(ext, "audio/webm")
    kwargs: Dict[str, Any] = {
        "file": (filename or "dictation.webm", audio_bytes, mime),
        "mode": dictate_mode,
        "style": {"preset": preset},
    }
    if lang_code:
        kwargs["language_code"] = lang_code
    if vocab_terms:
        kwargs["vocabulary"] = [{"word": term} for term in vocab_terms]
    if chapter_title.strip():
        kwargs["context"] = {"text": f"Study note dictated while reading chapter: {chapter_title.strip()[:200]}"}

    client = _make_client()
    resp = client.dictate.transcribe(**kwargs)
    cleaned_text = (resp.text or resp.transcript or "").strip()
    if not cleaned_text:
        raise RuntimeError("No speech detected in the dictation recording.")
    corrections = [
        {"heard": c.heard, "wrote": c.wrote, "source": getattr(c, "source", "vocabulary")}
        for c in (resp.corrections or [])
    ]
    result = {
        "text": cleaned_text,
        "transcript": (resp.transcript or "").strip(),
        "language_code": resp.language_code or lang_code or "unknown",
        "model": resp.model or DICTATE_MODEL,
        "preset": preset,
        "vocabulary_count": len(vocab_terms),
        "corrections": corrections,
    }
    ai_cache.set_json(cache_key, "dictate", DICTATE_MODEL, result, ttl_sec=7 * 24 * 3600)
    return {**result, "cached": False, "cache_key": cache_key[:12]}


def voice_tutor_turn(
    chapter_title: str,
    chapter_content: str,
    user_text: str,
    history: Optional[Sequence[Dict[str, str]]] = None,
    language: str = "en-IN",
    speaker: Optional[str] = None,
    pace: float = 1.0,
    model: Optional[str] = None,
    synthesize: bool = True,
    dict_id: Optional[str] = None,
) -> Dict[str, Any]:
    clean_user = (user_text or "").strip()
    if not clean_user:
        raise ValueError("Speak or type a message for the Voice Tutor.")
    lang = SUPPORTED_LANGUAGES.get(language, SUPPORTED_LANGUAGES["en-IN"])
    chosen_model = resolve_chat_model(model or CONVERSATIONS_MODEL)
    system_prompt = (
        "You are Recall Voice Tutor, a warm, concise conversational tutor speaking aloud to a student. "
        f"Respond in {lang['prompt_name']}. "
        "Keep answers to 2-4 crisp spoken sentences without Markdown tables, code fences, or bullet symbols. "
        "Ground every fact strictly in the chapter below, then end with one short follow-up check-in question.\n\n"
        f"Chapter title: {chapter_title}\n"
        f"Chapter reference:\n{_truncate_for_prompt(chapter_content, limit=9000)}"
    )
    sanitized_history: List[Dict[str, str]] = []
    for item in list(history or [])[-MAX_HISTORY_TURNS:]:
        role = item.get("role")
        content = str(item.get("content", "")).strip()
        if role in ("user", "assistant") and content:
            sanitized_history.append({"role": role, "content": content[:1500]})

    messages: List[Dict[str, str]] = [
        {"role": "system", "content": system_prompt},
        *sanitized_history,
        {"role": "user", "content": clean_user[:2000]},
    ]
    client = _make_client()
    use_v2 = chosen_model not in ("sarvam-105b", CONVERSATIONS_MODEL)
    kwargs: Dict[str, Any] = {
        "model": chosen_model,
        "messages": messages,
        "temperature": 0.45,
        "max_tokens": 600,
    }
    resp = client.chat.completions_v2(**kwargs) if use_v2 else client.chat.completions(**kwargs)
    reply = (resp.choices[0].message.content or "").strip()
    if not reply:
        raise RuntimeError("Voice Tutor returned an empty response.")

    audio_payload: Dict[str, Any] = {}
    if synthesize:
        audio = synthesize_speech(reply, language=language, speaker=speaker, pace=pace, dict_id=dict_id)
        audio_payload = {
            "audio_base64": audio["audio_base64"],
            "mime_type": audio["mime_type"],
            "speaker": audio["speaker"],
            "pace": audio["pace"],
        }

    updated_history = [*sanitized_history, {"role": "user", "content": clean_user}, {"role": "assistant", "content": reply}][-MAX_HISTORY_TURNS:]
    return {
        "reply": reply,
        "history": updated_history,
        "model": chosen_model,
        "language": language,
        "language_label": lang["label"],
        **audio_payload,
    }


def list_pronunciation_dicts() -> Dict[str, Any]:
    client = _make_client()
    resp = client.pronunciation_dictionary.list()
    raw_dicts = getattr(resp, "dictionaries", None) or []
    items = []
    for d in raw_dicts:
        if isinstance(d, dict):
            items.append(d)
        elif hasattr(d, "model_dump"):
            items.append(d.model_dump())
        else:
            items.append({"dictionary_id": str(d)})
    return {
        "dictionary_count": int(getattr(resp, "dictionary_count", len(items)) or len(items)),
        "dictionaries": items,
    }


def create_pronunciation_dict(language_code: str, pronunciations: Dict[str, str]) -> Dict[str, Any]:
    code = _resolve_indian_code(language_code)
    cleaned: Dict[str, str] = {}
    for term, spoken in (pronunciations or {}).items():
        t = str(term).strip()
        s = str(spoken).strip()
        if t and s and len(t) <= 80 and len(s) <= 160:
            cleaned[t] = s
    if not cleaned:
        raise ValueError("Provide at least one term → pronunciation mapping.")
    if len(cleaned) > 100:
        raise ValueError("Maximum 100 words per pronunciation dictionary.")
    payload = json.dumps({"pronunciations": {code: cleaned}}, ensure_ascii=False).encode("utf-8")
    client = _make_client()
    resp = client.pronunciation_dictionary.create(
        file=("recall_glossary.json", payload, "application/json"),
    )
    return {
        "dictionary_id": getattr(resp, "dictionary_id", ""),
        "language_code": code,
        "word_count": len(cleaned),
        "entries": cleaned,
    }


def delete_pronunciation_dict(dict_id: str) -> Dict[str, Any]:
    clean_id = (dict_id or "").strip()
    if not clean_id:
        raise ValueError("dict_id is required.")
    client = _make_client()
    client.pronunciation_dictionary.delete(dict_id=clean_id)
    return {"deleted": True, "dictionary_id": clean_id}
