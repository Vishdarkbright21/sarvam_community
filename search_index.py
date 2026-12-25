import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent
CACHE_DIR = ROOT_DIR / "cache"
SEARCH_DB = CACHE_DIR / "search.db"
SCHEMA_VERSION = "1"

_LOCK = threading.RLock()
_CONN: Optional[sqlite3.Connection] = None
_CONN_PATH: Optional[str] = None
_INITIALIZED_PATH: Optional[str] = None
_TOKEN_RE = re.compile(r"[^\s\"'()*^:]+", re.UNICODE)


def _has_fts5() -> bool:
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE _t USING fts5(x)")
        conn.close()
        return True
    except sqlite3.Error:
        return False


FTS5_AVAILABLE = _has_fts5()


def _db_path() -> Path:
    return SEARCH_DB


def close_connection() -> None:
    global _CONN, _CONN_PATH, _INITIALIZED_PATH
    with _LOCK:
        if _CONN is not None:
            try:
                _CONN.close()
            except sqlite3.Error:
                pass
            _CONN = None
            _CONN_PATH = None
            _INITIALIZED_PATH = None


def _connect() -> sqlite3.Connection:
    global _CONN, _CONN_PATH, _INITIALIZED_PATH
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    target = str(path.resolve())
    if _CONN is not None and _CONN_PATH == target and path.exists():
        return _CONN
    if _CONN is not None:
        try:
            _CONN.close()
        except sqlite3.Error:
            pass
    conn = sqlite3.connect(target, timeout=10.0, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    _CONN = conn
    _CONN_PATH = target
    _INITIALIZED_PATH = None
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    global _INITIALIZED_PATH
    if _INITIALIZED_PATH == _CONN_PATH:
        return
    conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    row = conn.execute("SELECT v FROM meta WHERE k = 'schema_version'").fetchone()
    if row and row[0] == SCHEMA_VERSION:
        _INITIALIZED_PATH = _CONN_PATH
        return
    conn.execute("DROP TABLE IF EXISTS docs")
    conn.execute("DROP TABLE IF EXISTS docs_fts")
    conn.execute(
        """
        CREATE TABLE docs (
            doc_key TEXT PRIMARY KEY,
            doc_type TEXT NOT NULL,
            item_id TEXT NOT NULL,
            title TEXT NOT NULL,
            subtitle TEXT NOT NULL,
            body TEXT NOT NULL
        )
        """
    )
    if FTS5_AVAILABLE:
        conn.execute(
            """
            CREATE VIRTUAL TABLE docs_fts USING fts5(
                doc_key UNINDEXED,
                doc_type UNINDEXED,
                item_id UNINDEXED,
                title,
                subtitle,
                body,
                tokenize='unicode61'
            )
            """
        )
    conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
    conn.commit()
    _INITIALIZED_PATH = _CONN_PATH


def _doc_key(doc_type: str, item_id: str) -> str:
    return f"{doc_type}:{item_id}"


def _build_fts_query(raw_query: str) -> str:
    q = (raw_query or "").strip()
    if not q:
        return ""
    if q.startswith('"') and q.endswith('"') and len(q) > 2:
        inner = q[1:-1].replace('"', " ").strip()
        return f'"{inner}"' if inner else ""
    tokens = _TOKEN_RE.findall(q)
    if not tokens:
        return ""
    cleaned: List[str] = []
    for tok in tokens[:10]:
        safe = tok.replace('"', "").strip()
        if not safe:
            continue
        cleaned.append(f'"{safe}"*' if len(safe) >= 2 else f'"{safe}"')
    return " ".join(cleaned)


def _extract_snippet_and_ranges(body: str, query_tokens: List[str], max_len: int = 180) -> Tuple[str, List[List[int]]]:
    clean_body = re.sub(r"\s+", " ", (body or "")).strip()
    if not clean_body:
        return "", []
    lower_body = clean_body.lower()
    first_pos = -1
    for tok in query_tokens:
        idx = lower_body.find(tok)
        if idx >= 0 and (first_pos == -1 or idx < first_pos):
            first_pos = idx
    start = max(0, first_pos - 55) if first_pos >= 0 else 0
    end = min(len(clean_body), start + max_len)
    if start > 0:
        space = clean_body.find(" ", start)
        if 0 < space < start + 18:
            start = space + 1
    snippet = clean_body[start:end]
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean_body) else ""
    full = f"{prefix}{snippet}{suffix}"
    offset = len(prefix)

    ranges: List[List[int]] = []
    lower_snip = snippet.lower()
    for tok in sorted(set(query_tokens), key=len, reverse=True):
        if not tok:
            continue
        pos = 0
        while True:
            found = lower_snip.find(tok, pos)
            if found == -1:
                break
            r_start = found + offset
            r_end = r_start + len(tok)
            if not any(not (r_end <= s or r_start >= e) for s, e in ranges):
                ranges.append([r_start, r_end])
            pos = found + max(1, len(tok))
    ranges.sort(key=lambda r: r[0])
    return full, ranges


def upsert_document(doc_type: str, item_id: str, title: str, subtitle: str, body: str) -> None:
    if not item_id:
        return
    key = _doc_key(doc_type, item_id)
    with _LOCK:
        conn = _connect()
        _init_schema(conn)
        conn.execute(
            "INSERT OR REPLACE INTO docs (doc_key, doc_type, item_id, title, subtitle, body) VALUES (?, ?, ?, ?, ?, ?)",
            (key, doc_type, item_id, title or "", subtitle or "", body or ""),
        )
        if FTS5_AVAILABLE:
            conn.execute("DELETE FROM docs_fts WHERE doc_key = ?", (key,))
            conn.execute(
                "INSERT INTO docs_fts (doc_key, doc_type, item_id, title, subtitle, body) VALUES (?, ?, ?, ?, ?, ?)",
                (key, doc_type, item_id, title or "", subtitle or "", body or ""),
            )
        conn.commit()


def delete_document(doc_type: str, item_id: str) -> None:
    key = _doc_key(doc_type, item_id)
    with _LOCK:
        conn = _connect()
        _init_schema(conn)
        conn.execute("DELETE FROM docs WHERE doc_key = ?", (key,))
        if FTS5_AVAILABLE:
            conn.execute("DELETE FROM docs_fts WHERE doc_key = ?", (key,))
        conn.commit()


def rebuild_index(documents: List[Dict[str, str]]) -> None:
    with _LOCK:
        conn = _connect()
        _init_schema(conn)
        conn.execute("DELETE FROM docs")
        if FTS5_AVAILABLE:
            conn.execute("DELETE FROM docs_fts")
        doc_rows = [
            (
                _doc_key(d["doc_type"], d["item_id"]),
                d["doc_type"],
                d["item_id"],
                d.get("title", ""),
                d.get("subtitle", ""),
                d.get("body", ""),
            )
            for d in documents
        ]
        conn.executemany(
            "INSERT OR REPLACE INTO docs (doc_key, doc_type, item_id, title, subtitle, body) VALUES (?, ?, ?, ?, ?, ?)",
            doc_rows,
        )
        if FTS5_AVAILABLE:
            conn.executemany(
                "INSERT INTO docs_fts (doc_key, doc_type, item_id, title, subtitle, body) VALUES (?, ?, ?, ?, ?, ?)",
                doc_rows,
            )
        conn.commit()


def is_initialized() -> bool:
    path = _db_path()
    if not path.exists():
        return False
    with _LOCK:
        try:
            conn = _connect()
            _init_schema(conn)
            return True
        except sqlite3.Error:
            return False


def _fallback_search(
    conn: sqlite3.Connection,
    raw_query: str,
    types: Optional[List[str]],
    limit: int,
) -> List[Dict[str, Any]]:
    tokens = [t.lower() for t in _TOKEN_RE.findall(raw_query) if t.strip()]
    if not tokens:
        return []
    rows = conn.execute("SELECT doc_type, item_id, title, subtitle, body FROM docs").fetchall()
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for doc_type, item_id, title, subtitle, body in rows:
        if types and doc_type not in types:
            continue
        t_low = title.lower()
        s_low = subtitle.lower()
        b_low = body.lower()
        score = 0.0
        matched_all = True
        for tok in tokens:
            hit = False
            if tok in t_low:
                score += 8.0
                hit = True
            if tok in s_low:
                score += 3.0
                hit = True
            cnt = b_low.count(tok)
            if cnt > 0:
                score += min(5.0, float(cnt))
                hit = True
            if not hit:
                matched_all = False
                break
        if matched_all and score > 0:
            snippet, ranges = _extract_snippet_and_ranges(body, tokens)
            scored.append(
                (
                    score,
                    {
                        "type": doc_type,
                        "id": item_id,
                        "title": title,
                        "subtitle": subtitle,
                        "snippet": snippet,
                        "highlights": ranges,
                        "score": round(score, 3),
                    },
                )
            )
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in scored[:limit]]


def search(
    query: str,
    *,
    types: Optional[List[str]] = None,
    limit: int = 20,
    use_fts: bool = True,
) -> List[Dict[str, Any]]:
    clean_q = (query or "").strip()
    if not clean_q:
        return []
    tokens = [t.lower().strip('"') for t in _TOKEN_RE.findall(clean_q) if t.strip('"')]
    safe_limit = max(1, min(int(limit), 100))

    with _LOCK:
        conn = _connect()
        _init_schema(conn)
        if use_fts and FTS5_AVAILABLE:
            fts_q = _build_fts_query(clean_q)
            if not fts_q:
                return []
            try:
                params: List[Any] = [fts_q]
                where = "docs_fts MATCH ?"
                if types:
                    placeholders = ",".join("?" for _ in types)
                    where += f" AND doc_type IN ({placeholders})"
                    params.extend(types)
                params.append(safe_limit)
                rows = conn.execute(
                    f"""
                    SELECT doc_type, item_id, title, subtitle, body,
                           bm25(docs_fts, 0.0, 0.0, 0.0, 10.0, 4.0, 1.0) AS rank
                    FROM docs_fts
                    WHERE {where}
                    ORDER BY rank ASC
                    LIMIT ?
                    """,
                    params,
                ).fetchall()
                out: List[Dict[str, Any]] = []
                for doc_type, item_id, title, subtitle, body, rank in rows:
                    snippet, ranges = _extract_snippet_and_ranges(body, tokens)
                    out.append(
                        {
                            "type": doc_type,
                            "id": item_id,
                            "title": title,
                            "subtitle": subtitle,
                            "snippet": snippet,
                            "highlights": ranges,
                            "score": round(-float(rank), 3),
                        }
                    )
                return out
            except sqlite3.OperationalError:
                return _fallback_search(conn, clean_q, types, safe_limit)
        return _fallback_search(conn, clean_q, types, safe_limit)
