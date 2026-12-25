import hashlib
import json
import re
from typing import Any, Dict, List
from pydantic import BaseModel, Field, field_validator
from sarvamai import SarvamAI

from diff_utils import compute_line_diff
from env_config import get_api_key

MODEL_NAME = "sarvam-105b"
TTS_MODEL = "bulbul:v4-flash"
TRANSLATE_MODEL = "sarvam-translate:v1"
MAYURA_MODEL = "mayura:v1"
STT_MODEL = "saaras:v3"
MAX_CHAPTER_CHARS = 16000
MAX_TTS_CHARS = 950
MAX_TRANSLATE_CHUNKS = 10
MAX_AUDIO_BYTES = 10 * 1024 * 1024

TTS_VOICES: List[Dict[str, str]] = [
    {"id": "ritu_hi_edtech", "label": "Ritu — Hindi Tutor", "lang": "hi-IN"},
    {"id": "ishita_hi_edtech", "label": "Ishita — Hindi Tutor", "lang": "hi-IN"},
    {"id": "shruti_hi_edtech", "label": "Shruti — Hindi Tutor", "lang": "hi-IN"},
    {"id": "simran_hi_narration", "label": "Simran — Hindi Narration", "lang": "hi-IN"},
    {"id": "anand_hi_documentary", "label": "Anand — Hindi Documentary", "lang": "hi-IN"},
    {"id": "shubh_enhi_companion", "label": "Shubh — Hinglish Companion", "lang": "en-IN"},
    {"id": "simran_enhi_companion", "label": "Simran — Hinglish Companion", "lang": "en-IN"},
    {"id": "aparna_en_edtech", "label": "Aparna — English Tutor", "lang": "en-IN"},
    {"id": "kalpit_en_edtech", "label": "Kalpit — English Tutor", "lang": "en-IN"},
    {"id": "shubh_en_narration", "label": "Shubh — English Narration", "lang": "en-IN"},
    {"id": "roopa_bn_conversational", "label": "Roopa — Bengali", "lang": "bn-IN"},
    {"id": "gokul_ta_narration", "label": "Gokul — Tamil", "lang": "ta-IN"},
    {"id": "kavitha_te_narration", "label": "Kavitha — Telugu", "lang": "te-IN"},
    {"id": "ritu_mr_narration", "label": "Ritu — Marathi", "lang": "mr-IN"},
    {"id": "pooja_gu_conversational", "label": "Pooja — Gujarati", "lang": "gu-IN"},
    {"id": "chaitra_kn_narration", "label": "Chaitra — Kannada", "lang": "kn-IN"},
    {"id": "harpreet_pa_narration", "label": "Harpreet — Punjabi", "lang": "pa-IN"},
]
VALID_SPEAKERS = {v["id"] for v in TTS_VOICES}

TRANSLATE_STYLES: Dict[str, Dict[str, Any]] = {
    "formal": {"label": "Formal (Textbook)", "model": TRANSLATE_MODEL, "mode": "formal", "chunk_chars": 1800},
    "colloquial": {"label": "Spoken (Natural)", "model": MAYURA_MODEL, "mode": "modern-colloquial", "chunk_chars": 900},
    "code-mixed": {"label": "Code-Mixed (Hinglish)", "model": MAYURA_MODEL, "mode": "code-mixed", "chunk_chars": 900},
}

SUPPORTED_LANGUAGES: Dict[str, Dict[str, str]] = {
    "en-IN": {"label": "English", "prompt_name": "English (clear and student-friendly)", "tts_code": "en-IN"},
    "hi-IN": {"label": "Hindi (हिन्दी)", "prompt_name": "Hindi (Devanagari script, clear and natural)", "tts_code": "hi-IN"},
    "hinglish": {"label": "Hinglish", "prompt_name": "Hinglish (casual Hindi mixed with English in Roman script)", "tts_code": "en-IN"},
    "bn-IN": {"label": "Bengali (বাংলা)", "prompt_name": "Bengali", "tts_code": "bn-IN"},
    "ta-IN": {"label": "Tamil (தமிழ்)", "prompt_name": "Tamil", "tts_code": "ta-IN"},
    "te-IN": {"label": "Telugu (తెలుగు)", "prompt_name": "Telugu", "tts_code": "te-IN"},
    "mr-IN": {"label": "Marathi (मराठी)", "prompt_name": "Marathi", "tts_code": "mr-IN"},
    "gu-IN": {"label": "Gujarati (ગુજરાતી)", "prompt_name": "Gujarati", "tts_code": "gu-IN"},
    "kn-IN": {"label": "Kannada (ಕನ್ನಡ)", "prompt_name": "Kannada", "tts_code": "kn-IN"},
    "ml-IN": {"label": "Malayalam (മലയാളം)", "prompt_name": "Malayalam", "tts_code": "ml-IN"},
    "pa-IN": {"label": "Punjabi (ਪੰਜਾਬੀ)", "prompt_name": "Punjabi", "tts_code": "pa-IN"},
    "od-IN": {"label": "Odia (ଓଡ଼ିଆ)", "prompt_name": "Odia", "tts_code": "od-IN"},
}


class QuizQuestion(BaseModel):
    question: str = Field(min_length=4)
    options: List[str] = Field(min_length=4, max_length=4)
    answer_index: int = Field(ge=0, le=3)
    explanation: str = Field(min_length=2)

    @field_validator("options")
    @classmethod
    def check_options_nonempty(cls, value: List[str]) -> List[str]:
        cleaned = [opt.strip() for opt in value]
        if any(not opt for opt in cleaned):
            raise ValueError("Quiz options must not be empty.")
        return cleaned


class QuizPayload(BaseModel):
    title: str
    questions: List[QuizQuestion] = Field(min_length=1, max_length=12)


class EditProposalPayload(BaseModel):
    summary: str = Field(min_length=4)
    rationale: str = Field(min_length=4)
    proposed_content: str = Field(min_length=4)


class SpokenGradePayload(BaseModel):
    score: int = Field(ge=0, le=100)
    verdict: str = Field(min_length=2)
    strengths: List[str] = Field(default_factory=list)
    missed_points: List[str] = Field(default_factory=list)
    improved_answer: str = Field(min_length=2)


def extract_json_object(raw_text: str) -> Dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("Model response did not contain valid JSON.")
        parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("Expected a JSON object from the model.")
    return parsed


def _truncate_for_prompt(text: str, limit: int = MAX_CHAPTER_CHARS) -> str:
    content = text.strip()
    if len(content) <= limit:
        return content
    return content[:limit] + "\n\n[Truncated for context window]"


def chunk_text(text: str, limit: int = MAX_TTS_CHARS, *, strip_markdown: bool = False) -> List[str]:
    source = str(text or "")
    if strip_markdown:
        source = re.sub(r"[#*_`>]+", " ", source)
        source = re.sub(r"\|", " ", source)
        source = re.sub(r"-{3,}", " ", source)
        source = re.sub(r"\s+", " ", source).strip()
    else:
        source = source.strip()
    if not source:
        return []
    if len(source) <= limit:
        return [source]

    units = source.split("\n\n") if not strip_markdown else re.split(r"(?<=[.!?।])\s+", source)
    chunks: List[str] = []
    current = ""
    sep = "\n\n" if not strip_markdown else " "

    for unit in units:
        part = unit.strip()
        if not part:
            continue
        if len(part) > limit:
            if current:
                chunks.append(current)
                current = ""
            pos = 0
            while pos < len(part):
                window = part[pos: pos + limit]
                if pos + limit < len(part):
                    cut = max(window.rfind(". "), window.rfind("। "), window.rfind("\n"), window.rfind(" "))
                    if cut > limit // 2:
                        window = window[: cut + 1]
                chunks.append(window.strip())
                pos += max(1, len(window))
            continue
        candidate = f"{current}{sep}{part}" if current else part
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = part
    if current:
        chunks.append(current)
    return chunks


def truncate_for_tts(text: str, limit: int = MAX_TTS_CHARS) -> str:
    chunks = chunk_text(text, limit=limit, strip_markdown=True)
    return chunks[0] if chunks else ""


def _make_client() -> SarvamAI:
    return SarvamAI(api_subscription_key=get_api_key())


def _chat(system_prompt: str, user_prompt: str, *, json_mode: bool = False, temperature: float = 0.4, max_tokens: int = 2048, reasoning_effort: str = "low") -> str:
    client = _make_client()
    kwargs: Dict[str, Any] = {
        "model": MODEL_NAME,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "reasoning_effort": reasoning_effort,
    }
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    response = client.chat.completions(**kwargs)
    choice = response.choices[0]
    if not choice.message.content and choice.finish_reason == "length":
        fallback_kwargs = {
            "model": "sarvam-105b-conversations",
            "messages": kwargs["messages"],
            "temperature": temperature,
            "max_tokens": min(max_tokens, 4096),
        }
        if json_mode:
            fallback_kwargs["response_format"] = {"type": "json_object"}
        choice = client.chat.completions(**fallback_kwargs).choices[0]
    if not choice.message.content:
        if choice.finish_reason == "length":
            raise RuntimeError("Sarvam AI used all output tokens before replying. Try a shorter chapter.")
        raise RuntimeError("Sarvam AI returned an empty response.")
    return choice.message.content


def generate_quiz(title: str, content: str, num_questions: int = 5, language: str = "en-IN") -> Dict[str, Any]:
    count = max(1, min(int(num_questions), 10))
    lang = SUPPORTED_LANGUAGES.get(language, SUPPORTED_LANGUAGES["en-IN"])
    system_prompt = (
        "You are Recall, an accurate study quiz generator. "
        "Create multiple-choice questions strictly grounded in the provided chapter text. "
        "Do not invent facts not supported by the text. "
        "Return ONLY valid JSON matching this schema:\n"
        '{"title": "string", "questions": [{"question": "string", "options": ["A", "B", "C", "D"], "answer_index": 0, "explanation": "string"}]}'
    )
    user_prompt = (
        f"Language: {lang['prompt_name']}\n"
        f"Number of questions: {count}\n"
        f"Chapter title: {title}\n\n"
        f"Chapter content:\n{_truncate_for_prompt(content)}"
    )
    for attempt in range(2):
        raw = _chat(system_prompt, user_prompt, json_mode=True, temperature=0.3 if attempt == 0 else 0.1, max_tokens=5000, reasoning_effort="low")
        try:
            payload = QuizPayload.model_validate(extract_json_object(raw))
            return payload.model_dump()
        except Exception:
            if attempt == 1:
                raise


def propose_chapter_edit(title: str, content: str, instruction: str) -> Dict[str, Any]:
    clean_instruction = instruction.strip() or "Improve clarity, fix structure with clean Markdown headings, and add one concise memory takeaway at the end without removing core facts."
    system_prompt = (
        "You are Recall, a careful study-notes editor working in pull-request mode. "
        "Your suggested edit will NEVER be applied automatically; the student will review the diff first. "
        "Preserve all accurate facts from the original chapter and avoid inventing citations. "
        "Return ONLY valid JSON matching this schema:\n"
        '{"summary": "short PR title under 80 chars", "rationale": "why these changes help the learner", "proposed_content": "full updated Markdown chapter"}'
    )
    user_prompt = (
        f"Instruction: {clean_instruction}\n"
        f"Chapter title: {title}\n\n"
        f"Original chapter:\n{_truncate_for_prompt(content)}"
    )
    raw = _chat(system_prompt, user_prompt, json_mode=True, temperature=0.35, max_tokens=6500, reasoning_effort="low")
    payload = EditProposalPayload.model_validate(extract_json_object(raw))
    proposed = payload.proposed_content.strip()
    diff = compute_line_diff(content, proposed)
    return {
        "summary": payload.summary.strip(),
        "rationale": payload.rationale.strip(),
        "original_content": content,
        "proposed_content": proposed,
        "base_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "diff": diff,
    }


def explain_chapter(title: str, content: str, language: str = "en-IN", focus: str = "") -> Dict[str, Any]:
    lang = SUPPORTED_LANGUAGES.get(language, SUPPORTED_LANGUAGES["en-IN"])
    focus_clause = f"\nLearner focus question: {focus.strip()}" if focus.strip() else ""
    system_prompt = (
        "You are Recall, a patient tutor explaining study notes clearly in the learner's chosen language. "
        "Structure your response with: 1) Simple overview, 2) Key ideas as concise bullets, "
        "3) One relatable analogy or example, 4) One quick recall prompt for self-testing. "
        "Stay faithful to the provided chapter."
    )
    user_prompt = (
        f"Target language: {lang['prompt_name']}\n"
        f"Chapter title: {title}{focus_clause}\n\n"
        f"Chapter content:\n{_truncate_for_prompt(content)}"
    )
    explanation = _chat(system_prompt, user_prompt, json_mode=False, temperature=0.5, max_tokens=4500, reasoning_effort="low")
    return {
        "language": language,
        "language_label": lang["label"],
        "explanation": explanation.strip(),
    }


def synthesize_speech(text: str, language: str = "en-IN", speaker: str | None = None, pace: float = 1.0) -> Dict[str, Any]:
    lang = SUPPORTED_LANGUAGES.get(language, SUPPORTED_LANGUAGES["en-IN"])
    spoken_text = truncate_for_tts(text)
    if not spoken_text:
        raise ValueError("No text available to read aloud.")
    safe_pace = max(0.5, min(float(pace or 1.0), 2.0))
    kwargs: Dict[str, Any] = {
        "text": spoken_text,
        "language_code": lang["tts_code"],
        "model": TTS_MODEL,
        "output_audio_codec": "wav",
        "pace": safe_pace,
        "enable_preprocessing": True,
    }
    if speaker and speaker in VALID_SPEAKERS:
        kwargs["speaker"] = speaker
    client = _make_client()
    response = client.text_to_speech.convert(**kwargs)
    if not response.audios:
        raise RuntimeError("Sarvam TTS returned no audio.")
    return {
        "audio_base64": response.audios[0],
        "mime_type": "audio/wav",
        "language_code": lang["tts_code"],
        "speaker": speaker if speaker in VALID_SPEAKERS else "default",
        "pace": safe_pace,
        "truncated": len(re.sub(r"\s+", " ", text.strip())) > len(spoken_text),
    }


def _resolve_indian_code(language: str) -> str:
    lang = SUPPORTED_LANGUAGES.get(language, SUPPORTED_LANGUAGES["en-IN"])
    return lang["tts_code"]


def translate_chapter(
    title: str,
    content: str,
    target_language: str = "hi-IN",
    source_language: str = "auto",
    style: str = "formal",
) -> Dict[str, Any]:
    if target_language == "hinglish":
        target_code = "hi-IN"
        style = "code-mixed"
    else:
        target_code = _resolve_indian_code(target_language)
    if source_language in ("", "auto", "hinglish"):
        detected = identify_text_language(content[:400])
        detected_code = detected["language_code"]
        source_code = detected_code if detected_code in ("en-IN", "bn-IN", "gu-IN", "hi-IN", "kn-IN", "ml-IN", "mr-IN", "od-IN", "pa-IN", "ta-IN", "te-IN") else "en-IN"
    else:
        source_code = _resolve_indian_code(source_language)
    if source_code == target_code:
        source_code = "en-IN" if target_code != "en-IN" else "hi-IN"

    raw = content.strip()
    if not raw:
        raise ValueError("Chapter content is required.")

    style_key = style if style in TRANSLATE_STYLES else "formal"
    cfg = TRANSLATE_STYLES[style_key]
    model_used = cfg["model"]
    mode_used = cfg["mode"]
    # mayura:v1 only supports hi-IN, bn-IN, gu-IN, kn-IN, ml-IN, mr-IN, od-IN, pa-IN, ta-IN, te-IN, en-IN
    chunks = chunk_text(raw, limit=cfg["chunk_chars"], strip_markdown=False)
    truncated = len(chunks) > MAX_TRANSLATE_CHUNKS
    chunks = chunks[:MAX_TRANSLATE_CHUNKS]

    client = _make_client()
    translated_parts: List[str] = []
    actual_source = source_code
    for part in chunks:
        response = client.text.translate(
            input=part,
            source_language_code=source_code,
            target_language_code=target_code,
            model=model_used,
            mode=mode_used,
        )
        translated_parts.append((response.translated_text or "").strip())
        if response.source_language_code:
            actual_source = response.source_language_code

    translated = "\n\n".join(p for p in translated_parts if p).strip()
    if not translated:
        raise RuntimeError("Sarvam Translate returned an empty translation.")
    if truncated:
        translated += f"\n\n[Translated first {MAX_TRANSLATE_CHUNKS} sections]"

    target_label = SUPPORTED_LANGUAGES.get(target_language, SUPPORTED_LANGUAGES.get(target_code, SUPPORTED_LANGUAGES["hi-IN"]))["label"]
    diff = compute_line_diff(content, translated)
    return {
        "summary": f"Translate '{title[:36]}' → {target_label} ({cfg['label']})",
        "rationale": f"Translated via {model_used} ({mode_used}) into {target_label}.",
        "source_language_code": actual_source,
        "target_language_code": target_code,
        "language_label": target_label,
        "style": style_key,
        "style_label": cfg["label"],
        "model": model_used,
        "original_content": content,
        "proposed_content": translated,
        "base_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "truncated": truncated,
        "chunks_translated": len(chunks),
        "diff": diff,
    }


def grade_spoken_answer(
    chapter_title: str,
    chapter_content: str,
    question: str,
    spoken_answer: str,
    language: str = "en-IN",
) -> Dict[str, Any]:
    clean_answer = (spoken_answer or "").strip()
    if not clean_answer:
        raise ValueError("Spoken or typed answer is required.")
    clean_question = (question or "").strip() or f"Explain the key concepts of '{chapter_title}' in your own words."
    lang = SUPPORTED_LANGUAGES.get(language, SUPPORTED_LANGUAGES["en-IN"])
    system_prompt = (
        "You are Recall, a fair and encouraging tutor grading a student's active-recall answer strictly against the chapter text. "
        "Accept answers written or spoken in Hindi, Hinglish, English, or any Indian language. "
        "Evaluate accurately — give high scores (80-100) for accurate answers even if phrasing differs, and list concrete missed details only if genuinely missing. "
        "Return ONLY a JSON object with keys: "
        "score (integer 0 to 100), "
        "verdict (one short sentence summarizing performance), "
        "strengths (array of strings listing what the student got right), "
        "missed_points (array of strings listing key details missing or wrong), "
        "improved_answer (concise ideal answer in the requested feedback language)."
    )
    user_prompt = (
        f"Feedback language: {lang['prompt_name']}\n"
        f"Chapter: {chapter_title}\n"
        f"Question: {clean_question}\n"
        f"Student answer: {clean_answer}\n\n"
        f"Chapter reference:\n{_truncate_for_prompt(chapter_content)}"
    )
    raw = _chat(system_prompt, user_prompt, json_mode=True, temperature=0.2, max_tokens=4000, reasoning_effort="low")
    payload = SpokenGradePayload.model_validate(extract_json_object(raw))
    return {
        **payload.model_dump(),
        "question": clean_question,
        "student_answer": clean_answer,
        "language_label": lang["label"],
    }


def identify_text_language(text: str) -> Dict[str, Any]:
    sample = text.strip()[:600]
    if not sample:
        raise ValueError("Text is required for language detection.")
    client = _make_client()
    response = client.text.identify_language(input=sample)
    code = response.language_code or "en-IN"
    label = SUPPORTED_LANGUAGES.get(code, {}).get("label", code)
    return {
        "language_code": code,
        "language_label": label,
        "script_code": response.script_code or "",
    }


def transliterate_text(text: str, source_language: str = "hi-IN", target_language: str = "en-IN") -> Dict[str, Any]:
    sample = text.strip()[:1000]
    if not sample:
        raise ValueError("Text is required for transliteration.")
    src_code = "auto" if source_language == "auto" else _resolve_indian_code(source_language)
    tgt_code = _resolve_indian_code(target_language)
    client = _make_client()
    response = client.text.transliterate(
        input=sample,
        source_language_code=src_code,
        target_language_code=tgt_code,
    )
    return {
        "transliterated_text": response.transliterated_text,
        "source_language_code": response.source_language_code,
        "target_language_code": tgt_code,
    }


def transcribe_audio(audio_bytes: bytes, filename: str = "note.webm", language: str = "unknown", mode: str = "transcribe") -> Dict[str, Any]:
    if not audio_bytes:
        raise ValueError("Audio file is empty.")
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        raise ValueError("Audio exceeds the 10 MB limit.")
    lang_code = "unknown" if language in ("", "unknown", "auto", "hinglish") else _resolve_indian_code(language)
    safe_mode = mode if mode in ("transcribe", "translate", "codemix", "translit") else "transcribe"
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "webm"
    mime_map = {
        "wav": "audio/wav",
        "mp3": "audio/mpeg",
        "ogg": "audio/ogg",
        "opus": "audio/opus",
        "m4a": "audio/mp4",
        "mp4": "audio/mp4",
        "webm": "audio/webm",
        "flac": "audio/flac",
    }
    mime = mime_map.get(ext, "audio/webm")
    client = _make_client()
    response = client.speech_to_text.transcribe(
        file=(filename or "note.webm", audio_bytes, mime),
        model=STT_MODEL,
        mode=safe_mode,
        language_code=lang_code,
    )
    transcript = (response.transcript or "").strip()
    if not transcript:
        raise RuntimeError("No speech detected in the recording.")
    return {
        "transcript": transcript,
        "language_code": response.language_code,
        "language_probability": response.language_probability,
        "model": STT_MODEL,
    }
