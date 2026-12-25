import io
import re
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, List

from sarvamai import SarvamAI

from env_config import get_api_key
from pdf_service import MAX_PDF_BYTES
from sarvam_service import SUPPORTED_LANGUAGES

TERMINAL_STATUSES = {"completed", "partially_completed", "failed", "rejected"}
VALID_CONTENT_TYPES = {"printed", "handwritten", "mixed"}
SPLIT_HEADING_RE = re.compile(r"^#{1,2}\s+(.+)$", re.MULTILINE)
MAX_ZIP_EXTRACT_BYTES = 20 * 1024 * 1024


def split_markdown_into_chapters(markdown: str, filename: str = "document.pdf", max_chapters: int = 12) -> List[Dict[str, str]]:
    text = (markdown or "").replace("\r\n", "\n").strip()
    if not text:
        return []
    base = re.sub(r"\.pdf$", "", filename.strip(), flags=re.IGNORECASE) or "Document"

    matches = list(SPLIT_HEADING_RE.finditer(text))
    if len(matches) <= 1:
        title = matches[0].group(1).strip() if matches else base
        return [{"title": title, "content": text, "source_pages": "Sarvam Doc AI"}]

    chapters: List[Dict[str, str]] = []
    if matches[0].start() > 40:
        preamble = text[: matches[0].start()].strip()
        if preamble:
            chapters.append({"title": f"{base} — Overview", "content": preamble, "source_pages": "Sarvam Doc AI"})

    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[match.start(): end].strip()
        title = match.group(1).strip() or f"{base} — Section {idx + 1}"
        if body:
            chapters.append({"title": title, "content": body, "source_pages": "Sarvam Doc AI"})
        if len(chapters) >= max_chapters:
            break

    return chapters or [{"title": base, "content": text, "source_pages": "Sarvam Doc AI"}]


def parse_pdf_with_doc_ai(
    pdf_bytes: bytes,
    filename: str = "document.pdf",
    language: str = "en-IN",
    content_type: str = "printed",
    poll_interval: float = 2.0,
    timeout_sec: float = 120.0,
) -> Dict[str, Any]:
    if not pdf_bytes:
        raise ValueError("Uploaded PDF is empty.")
    if len(pdf_bytes) > MAX_PDF_BYTES:
        raise ValueError("PDF exceeds the 15 MB limit.")

    lang_info = SUPPORTED_LANGUAGES.get(language, SUPPORTED_LANGUAGES["en-IN"])
    lang_code = lang_info["tts_code"]
    safe_content_type = content_type if content_type in VALID_CONTENT_TYPES else "printed"

    safe_name = Path(filename or "document.pdf").name or "document.pdf"
    client = SarvamAI(api_subscription_key=get_api_key())
    job = client.doc_ai.parse(
        file=[(safe_name, pdf_bytes, "application/pdf")],
        language=lang_code,
        output_format="md",
        content_type=safe_content_type,
    )

    deadline = time.monotonic() + timeout_sec
    status_resp = None
    while time.monotonic() < deadline:
        status_resp = client.doc_ai.get_status(job_id=job.job_id)
        if status_resp.status in TERMINAL_STATUSES:
            break
        time.sleep(poll_interval)

    if status_resp is None or status_resp.status not in ("completed", "partially_completed"):
        state = status_resp.status if status_resp else "timeout"
        detail = str(getattr(status_resp, "error", None) or "")
        raise RuntimeError(f"Sarvam Doc AI job {state}" + (f": {detail}" if detail else "."))

    dl = client.doc_ai.get_download_url(job_id=job.job_id)
    req = urllib.request.Request(dl.url, headers=dl.headers or {})
    with urllib.request.urlopen(req, timeout=60) as resp:
        zip_data = resp.read()

    md_parts: List[str] = []
    total_extracted = 0
    with zipfile.ZipFile(io.BytesIO(zip_data)) as archive:
        md_names = sorted(name for name in archive.namelist() if name.lower().endswith(".md"))
        for name in md_names:
            info = archive.getinfo(name)
            total_extracted += info.file_size
            if total_extracted > MAX_ZIP_EXTRACT_BYTES:
                raise RuntimeError("Sarvam Doc AI archive exceeded maximum allowed text size.")
            part = archive.read(name).decode("utf-8", errors="replace").strip()
            if part:
                md_parts.append(part)

    full_markdown = "\n\n---\n\n".join(md_parts).strip()
    if not full_markdown:
        raise RuntimeError("Sarvam Doc AI returned no Markdown content.")

    chapters = split_markdown_into_chapters(full_markdown, filename=filename)
    return {
        "job_id": job.job_id,
        "status": status_resp.status,
        "language_code": lang_code,
        "content_type": safe_content_type,
        "markdown": full_markdown,
        "chapters": chapters,
        "chapter_count": len(chapters),
    }
