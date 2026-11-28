"""Owner-scoped durable history for meeting text and graphs.

Stores no raw audio, tokens, or cookies. Files are private to this service.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from pathlib import Path

_lock = threading.Lock()
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
MAX_PER_OWNER = 50
MAX_TRANSCRIPT = 200
MAX_TURNS = 40
MAX_ANSWER_CARDS = 50


def data_dir() -> Path:
    return Path(os.environ.get("HISTORY_DIR", "/opt/live-assist/data/history"))


def _owner_dir(owner: str) -> Path:
    digest = re.sub(r"[^A-Za-z0-9_-]", "", owner)[:80]
    if not digest:
        raise ValueError("invalid owner")
    path = data_dir() / digest
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(data_dir(), 0o700)
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _path(owner: str, sid: str) -> Path:
    if not _SAFE_ID.match(sid):
        raise ValueError("invalid id")
    return _owner_dir(owner) / f"{sid}.json"


def _sanitize(record: dict) -> dict:
    transcript = []
    for item in record.get("transcript") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "")[:2000]
        if not text:
            continue
        transcript.append({
            "id": str(item.get("id") or "")[:64],
            "speaker": str(item.get("speaker") or "")[:32],
            "kind": "interim" if item.get("kind") == "interim" else "final",
            "text": text,
            "at": item.get("at"),
            "uncertain": bool(item.get("uncertain")),
        })
        if len(transcript) >= MAX_TRANSCRIPT:
            break
    roles = {}
    raw_roles = record.get("speaker_roles") or {}
    if isinstance(raw_roles, dict):
        for key, val in list(raw_roles.items())[:16]:
            roles[str(key)[:32]] = str(val)[:16]
    payload = record.get("payload")
    if payload is not None and not isinstance(payload, dict):
        payload = None
    # Restore-capable fields: previously dropped here, which erased context,
    # asked-question state and answer history when reopening a saved meeting.
    asked = []
    for q in record.get("asked_questions") or []:
        text = str(q).strip()[:120]
        if text and text not in asked:
            asked.append(text)
    turns = []
    for t in record.get("turns") or []:
        if not isinstance(t, dict):
            continue
        text = str(t.get("text") or "")[:2000]
        if not text:
            continue
        turns.append({
            "speaker": str(t.get("speaker") or "customer")[:16],
            "text": text,
            "at": t.get("at"),
        })
        if len(turns) >= MAX_TURNS:
            break
    cards = []
    for c in record.get("answer_cards") or []:
        if not isinstance(c, dict):
            continue
        if not str(c.get("answer") or "").strip():
            continue
        cards.append({
            "id": str(c.get("id") or "")[:40],
            "created_at": c.get("created_at"),
            "utterance_id": str(c.get("utterance_id") or "")[:64],
            "topic": str(c.get("topic") or "")[:40],
            "question": str(c.get("question") or "")[:300],
            "question_raw": str(c.get("question_raw") or "")[:300],
            "answer": str(c.get("answer") or "")[:1200],
            "alternatives": [str(x)[:400] for x in (c.get("alternatives") or []) if str(x)][:2],
            "topic_points": [str(x)[:160] for x in (c.get("topic_points") or []) if str(x)][:4],
            "needs_lookup": bool(c.get("needs_lookup")),
            "lookup_reason": str(c.get("lookup_reason") or "")[:40],
            "lookup_query": str(c.get("lookup_query") or "")[:80],
            "verified_note": str(c.get("verified_note") or "")[:600],
            "sources": c.get("sources") if isinstance(c.get("sources"), list) else [],
            "kb_refs": [
                {
                    "source_type": str(r.get("source_type") or "kb")[:20],
                    "category": str(r.get("category") or "")[:40],
                    "title": str(r.get("title") or "")[:120],
                    "snippet": str(r.get("snippet") or "")[:400],
                }
                for r in (c.get("kb_refs") or [])[:6]
                if isinstance(r, dict)
            ],
            "search_status": str(c.get("search_status") or "idle")[:20],
            "pinned": bool(c.get("pinned")),
        })
        if len(cards) >= MAX_ANSWER_CARDS:
            break
    title = str(record.get("title") or "").strip()[:80]
    industry = str(record.get("industry") or "").strip()[:80]
    customer = str(record.get("customer") or "").strip()[:80]
    if not title:
        title = industry or customer or "未命名会议"
    return {
        "id": str(record.get("id") or ""),
        "title": title,
        "industry": industry,
        "customer": customer,
        "role": str(record.get("role") or "")[:80],
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
        "stopped": bool(record.get("stopped")),
        "speaker_roles": roles,
        "asked_questions": asked[:MAX_ANSWER_CARDS],
        "turns": turns,
        "answer_cards": cards,
        "brief_goal": str(record.get("brief_goal") or "")[:400],
        "rolling_summary": str(record.get("rolling_summary") or "")[:4000],
        "summarized_turns": int(record.get("summarized_turns") or 0),
        "recap": record.get("recap") if isinstance(record.get("recap"), dict) else None,
        "transcript": transcript,
        "payload": payload,
        "turn_count": int(record.get("turn_count") or len(transcript)),
    }


def save(owner: str, record: dict) -> dict:
    rec = _sanitize(record)
    if not _SAFE_ID.match(rec["id"]):
        raise ValueError("invalid id")
    path = _path(owner, rec["id"])
    payload = json.dumps(rec, ensure_ascii=False).encode()
    with _lock:
        fd, tmp = tempfile.mkstemp(prefix="hist.", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        _prune(owner)
    return rec


def load(owner: str, sid: str) -> dict | None:
    if not _SAFE_ID.match(sid):
        return None
    path = _path(owner, sid)
    with _lock:
        if not path.exists():
            return None
        try:
            return _sanitize(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError, ValueError):
            return None


def _calc_duration_sec(rec: dict) -> int:
    """Estimate actual meeting duration in seconds from utterance timestamps (or created/updated span)."""
    ts_list: list[float] = []
    for src in (rec.get("transcript") or [], rec.get("turns") or []):
        for item in src:
            if not isinstance(item, dict):
                continue
            v = item.get("at")
            if isinstance(v, (int, float)) and v > 1_000_000_000:
                ts_list.append(float(v) / 1000.0 if v > 1e11 else float(v))
    if len(ts_list) >= 2:
        span = max(ts_list) - min(ts_list)
        if 0 < span < 8 * 3600:
            return int(round(span))
    created = float(rec.get("created_at") or 0)
    updated = float(rec.get("updated_at") or 0)
    if created > 0 and updated > created:
        span = updated - created
        if span < 6 * 3600:
            return int(round(span))
    return 0


def list_summaries(owner: str) -> list[dict]:
    folder = _owner_dir(owner)
    items = []
    with _lock:
        for path in folder.glob("*.json"):
            try:
                rec = _sanitize(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            items.append({
                "id": rec["id"],
                "title": rec["title"],
                "industry": rec["industry"],
                "customer": rec["customer"],
                "created_at": rec["created_at"],
                "updated_at": rec["updated_at"],
                "duration_sec": _calc_duration_sec(rec),
                "turn_count": rec["turn_count"],
                "has_graph": bool((rec.get("payload") or {}).get("nodes")),
            })
    items.sort(key=lambda x: float(x.get("created_at") or x.get("updated_at") or 0), reverse=True)
    return items[:MAX_PER_OWNER]


def _prune(owner: str) -> None:
    folder = _owner_dir(owner)
    files = sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in files[MAX_PER_OWNER:]:
        try:
            path.unlink()
        except OSError:
            pass


def delete(owner: str, sid: str) -> bool:
    try:
        path = _path(owner, sid)
    except ValueError:
        return False
    with _lock:
        try:
            if path.exists():
                path.unlink()
                return True
        except OSError:
            return False
    return False
