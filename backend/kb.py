"""Zero-dependency private knowledge base: sqlite3 + FTS5 (Chinese 2-gram).

Stores owner-scoped sales knowledge: company profile, product plans, cases,
pricing rules and objection scripts. Answers rank this ABOVE generic hedges.
"""
from __future__ import annotations

import os
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path

_lock = threading.Lock()
_DB = os.environ.get("KB_DB", "/opt/live-assist/data/kb.db")
CATEGORIES = ("company", "product", "case", "pricing", "objection")
CAT_LABELS = {
    "company": "公司简介",
    "product": "产品方案",
    "case": "成功案例",
    "pricing": "报价口径",
    "objection": "异议话术",
}
MAX_DOCS = 200
MAX_CONTENT = 200_000

_CJK = re.compile(r"[\u4e00-\u9fff]")


def _connect() -> sqlite3.Connection:
    Path(_DB).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_DB, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _fts_available(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(text)")
        conn.execute("SELECT 1 FROM kb_fts LIMIT 1")
        return True
    except sqlite3.OperationalError:
        return False


_HAS_FTS = False


def init() -> None:
    global _HAS_FTS
    with _lock:
        conn = _connect()
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS kb_docs(
              id TEXT PRIMARY KEY,
              owner TEXT NOT NULL,
              category TEXT NOT NULL,
              title TEXT NOT NULL,
              enabled INTEGER NOT NULL DEFAULT 1,
              created_at REAL,
              updated_at REAL
            );
            CREATE TABLE IF NOT EXISTS kb_chunks(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              doc_id TEXT NOT NULL,
              owner TEXT NOT NULL,
              category TEXT NOT NULL,
              title TEXT NOT NULL,
              chunk_text TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_chunks_doc ON kb_chunks(doc_id);
            """
        )
        _HAS_FTS = _fts_available(conn)
        conn.commit()
        conn.close()


def tokenize(text: str) -> str:
    """Chinese 2-gram + latin/digit word tokens, space separated for FTS5."""
    out: list[str] = []
    for run in re.findall(r"[\u4e00-\u9fff]+|[a-zA-Z0-9]+", text or ""):
        if run.isascii():
            out.append(run.lower())
        elif len(run) == 1:
            out.append(run)
        else:
            out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return " ".join(out)


def _split_chunks(text: str) -> list[str]:
    """Split by markdown headings / blank lines; pack to ~400 chars."""
    text = (text or "").strip()[:MAX_CONTENT]
    if not text:
        return []
    heading = ""
    blocks: list[str] = []
    for raw in re.split(r"\n\s*\n", text):
        block = raw.strip()
        if not block:
            continue
        m = re.match(r"^#{1,6}\s*(.+)$", block.splitlines()[0])
        if m:
            heading = m.group(1).strip()[:40]
        blocks.append((heading + "：" if heading else "") + block)
    chunks: list[str] = []
    buf = ""
    for block in blocks:
        if len(block) > 500:
            if buf:
                chunks.append(buf)
                buf = ""
            for i in range(0, len(block), 440):
                chunks.append(block[i:i + 500])
            continue
        if len(buf) + len(block) + 1 <= 450:
            buf = (buf + "\n" + block).strip()
        else:
            if buf:
                chunks.append(buf)
            buf = block
    if buf:
        chunks.append(buf)
    return chunks[:80]


def add_doc(owner: str, *, category: str, title: str, content: str, enabled: bool = True,
            doc_id: str | None = None) -> dict:
    if category not in CATEGORIES:
        category = "product"
    title = (title or "未命名").strip()[:80]
    chunks = _split_chunks(content)
    now = time.time()
    doc_id = doc_id or ("kb_" + secrets.token_urlsafe(6))
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO kb_docs(id, owner, category, title, enabled, created_at, updated_at) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET category=excluded.category, title=excluded.title, "
                "enabled=excluded.enabled, updated_at=excluded.updated_at",
                (doc_id, owner, category, title, 1 if enabled else 0, now, now),
            )
            conn.execute("DELETE FROM kb_chunks WHERE doc_id=?", (doc_id,))
            if _HAS_FTS:
                conn.execute(
                    "DELETE FROM kb_fts WHERE rowid NOT IN (SELECT id FROM kb_chunks)"
                )
            for chunk in chunks:
                cur = conn.execute(
                    "INSERT INTO kb_chunks(doc_id, owner, category, title, chunk_text) VALUES(?,?,?,?,?)",
                    (doc_id, owner, category, title, chunk[:600]),
                )
                if _HAS_FTS:
                    conn.execute(
                        "INSERT INTO kb_fts(rowid, text) VALUES(?, ?)",
                        (cur.lastrowid, tokenize(chunk)),
                    )
            conn.commit()
        finally:
            conn.close()
    return {"id": doc_id, "chunks": len(chunks)}


def delete_doc(owner: str, doc_id: str) -> bool:
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute("DELETE FROM kb_docs WHERE id=? AND owner=?", (doc_id, owner))
            conn.execute("DELETE FROM kb_chunks WHERE doc_id=?", (doc_id,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


def set_enabled(owner: str, doc_id: str, enabled: bool) -> bool:
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "UPDATE kb_docs SET enabled=?, updated_at=? WHERE id=? AND owner=?",
                (1 if enabled else 0, time.time(), doc_id, owner),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()


def list_docs(owner: str) -> list[dict]:
    with _lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT d.id, d.category, d.title, d.enabled, d.updated_at, "
                "COUNT(c.id) AS n_chunks, SUM(LENGTH(c.chunk_text)) AS n_chars "
                "FROM kb_docs d LEFT JOIN kb_chunks c ON c.doc_id = d.id "
                "WHERE d.owner=? GROUP BY d.id ORDER BY d.updated_at DESC LIMIT ?",
                (owner, MAX_DOCS),
            ).fetchall()
        finally:
            conn.close()
    return [
        {
            "id": r[0], "category": r[1], "category_label": CAT_LABELS.get(r[1], r[1]),
            "title": r[2], "enabled": bool(r[3]), "updated_at": r[4],
            "chunks": r[5] or 0, "chars": r[6] or 0,
        }
        for r in rows
    ]


def search_chunks(owner: str, query: str, top_k: int = 3) -> list[dict]:
    # FTS5 treats space-separated terms as AND; any-overlap (OR) suits recall.
    q = " OR ".join(tokenize(query).split())
    if not q:
        return []
    with _lock:
        conn = _connect()
        try:
            try:
                rows = conn.execute(
                    "SELECT c.chunk_text, c.title, c.category FROM kb_fts f "
                    "JOIN kb_chunks c ON c.rowid = f.rowid "
                    "JOIN kb_docs d ON d.id = c.doc_id "
                    "WHERE kb_fts MATCH ? AND d.owner=? AND d.enabled=1 "
                    "ORDER BY bm25(kb_fts) LIMIT ?",
                    (q, owner, max(1, top_k) * 3),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            if not rows:
                # LIKE fallback (works without FTS5 or when tokenization misses)
                like = "%" + query.strip()[:40] + "%"
                rows = conn.execute(
                    "SELECT c.chunk_text, c.title, c.category FROM kb_chunks c "
                    "JOIN kb_docs d ON d.id = c.doc_id "
                    "WHERE d.owner=? AND d.enabled=1 AND c.chunk_text LIKE ? "
                    "LIMIT ?",
                    (owner, like, max(1, top_k) * 3),
                ).fetchall()
        finally:
            conn.close()
    hits = []
    for r in rows:
        hits.append({"title": r[1], "category": CAT_LABELS.get(r[2], r[2]), "chunk_text": r[0]})
        if len(hits) >= top_k:
            break
    return hits


def stats(owner: str) -> dict:
    docs = list_docs(owner)
    return {"docs": len(docs), "enabled": sum(1 for d in docs if d["enabled"])}


init()
