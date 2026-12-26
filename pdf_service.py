from io import BytesIO
import re
from typing import List
from pydantic import BaseModel
from pypdf import PdfReader

MAX_PDF_BYTES = 15 * 1024 * 1024
MAX_PAGES = 120
HEADING_RE = re.compile(
    r"^(?:chapter\s+\d+[\s:.\-]*.*|\d+\.\d+(?:\.\d+)*\s+[A-Z].{2,70}|section\s+\d+[\s:.\-]*.*)$",
    re.IGNORECASE,
)
NUMBERED_HEADING_RE = re.compile(r"^\d+[.)]\s+[A-Z][^.?!,;]{2,65}$")
TRAILING_CONTINUATION_RE = re.compile(r"(?:,|\band|\bor|\bthe|\bof|\bto|\ba|\ban|\bin|\bwith|\bfor|\bis|\bare)$", re.IGNORECASE)
LIST_ITEM_RE = re.compile(r"^(?:[-*+•]|\d+[.)])\s+")


class ChapterDraft(BaseModel):
    title: str
    content: str
    source_pages: str


def _reflow_lines(text: str) -> str:
    lines = text.splitlines()
    out: List[str] = []
    for raw in lines:
        line = raw.strip()
        if not line:
            if out and out[-1] != "":
                out.append("")
            continue
        if (
            out
            and out[-1] != ""
            and not LIST_ITEM_RE.match(line)
            and not LIST_ITEM_RE.match(out[-1])
            and not HEADING_RE.match(line)
            and not HEADING_RE.match(out[-1])
            and not out[-1].endswith((".", "!", "?", ":", ";"))
            and (line[0].islower() or TRAILING_CONTINUATION_RE.search(out[-1]))
        ):
            out[-1] = f"{out[-1]} {line}"
        else:
            out.append(line)
    return "\n".join(out)


def _clean_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return _reflow_lines(text).strip()


def _detect_heading(page_text: str) -> str | None:
    for line in page_text.splitlines()[:8]:
        candidate = line.strip()
        if not candidate or len(candidate) > 85:
            continue
        if HEADING_RE.match(candidate):
            return candidate
        if NUMBERED_HEADING_RE.match(candidate) and not TRAILING_CONTINUATION_RE.search(candidate) and "(" not in candidate:
            return candidate
        if candidate.isupper() and 4 <= len(candidate) <= 60 and any(c.isalpha() for c in candidate):
            return candidate.title()
    return None


def _page_range_label(start: int, end: int) -> str:
    return f"p. {start}" if start == end else f"pp. {start}–{end}"


def extract_chapters_from_pdf(data: bytes, filename: str = "document.pdf", pages_per_chapter: int = 3) -> List[ChapterDraft]:
    if not data:
        raise ValueError("Uploaded PDF is empty.")
    if len(data) > MAX_PDF_BYTES:
        raise ValueError("PDF exceeds the 15 MB limit.")
    if not data[:1024].lstrip().startswith(b"%PDF-"):
        raise ValueError("Uploaded file is not a valid PDF (missing %PDF- header).")
    if pages_per_chapter < 1:
        pages_per_chapter = 3

    try:
        reader = PdfReader(BytesIO(data))
    except Exception as exc:
        raise ValueError(f"Could not read PDF: {exc}") from exc

    if reader.is_encrypted:
        raise ValueError("Encrypted PDFs are not supported. Remove password protection and retry.")

    total_pages = min(len(reader.pages), MAX_PAGES)
    pages: list[tuple[int, str]] = []
    for idx in range(total_pages):
        raw = reader.pages[idx].extract_text() or ""
        cleaned = _clean_text(raw)
        if cleaned:
            pages.append((idx + 1, cleaned))

    if not pages:
        raise ValueError("No selectable text found in this PDF. Scanned image-only PDFs require OCR.")

    base_name = re.sub(r"\.pdf$", "", filename.strip(), flags=re.IGNORECASE) or "Imported Notes"
    chapters: List[ChapterDraft] = []
    bucket_pages: list[tuple[int, str]] = []
    bucket_title: str | None = None

    def flush_bucket() -> None:
        nonlocal bucket_pages, bucket_title
        if not bucket_pages:
            return
        start_p = bucket_pages[0][0]
        end_p = bucket_pages[-1][0]
        title = bucket_title or (
            base_name if len(chapters) == 0 and len(pages) <= pages_per_chapter
            else f"{base_name} — Part {len(chapters) + 1}"
        )
        body = "\n\n".join(text for _, text in bucket_pages)
        chapters.append(
            ChapterDraft(
                title=title,
                content=body,
                source_pages=_page_range_label(start_p, end_p),
            )
        )
        bucket_pages = []
        bucket_title = None

    for page_num, page_text in pages:
        heading = _detect_heading(page_text)
        if heading and bucket_pages:
            flush_bucket()
        elif len(bucket_pages) >= pages_per_chapter:
            flush_bucket()
        if not bucket_pages and heading:
            bucket_title = heading
        bucket_pages.append((page_num, page_text))

    flush_bucket()
    return chapters
