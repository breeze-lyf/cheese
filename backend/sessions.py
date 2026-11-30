import re
import secrets
import threading
import time

import history

_lock = threading.Lock()
_sessions: dict[str, dict] = {}


def create(brief: dict, *, owner: str) -> dict:
    sid = secrets.token_urlsafe(12)
    now = time.time()
    session = {
        "id": sid,
        "owner": owner,
        "customer": brief.get("customer") or "",
        "industry": brief.get("industry") or "",
        "role": brief.get("role") or "",
        "demo_script_id": brief.get("demo_script_id") or "",
        "title": (brief.get("title") or brief.get("industry") or brief.get("customer") or "").strip() or "未命名会议",
        "created_at": now,
        "updated_at": now,
        "stopped": False,
        "turns": [],
        "transcript": [],
        "speaker_roles": {},
        "asked_questions": [],
        "answer_cards": [],
        "brief_goal": (brief.get("goal") or "").strip()[:400],
        "rolling_summary": "",
        "summarized_turns": 0,
        "recap": None,
        "last_payload": None,
        "routing_stats": {"filtered": 0, "archived": 0, "answered": 0},
    }
    with _lock:
        _sessions[sid] = session
    return session


def get(sid: str, *, owner: str | None = None) -> dict | None:
    with _lock:
        session = _sessions.get(sid)
        if not session:
            return None
        if owner and session.get("owner") != owner:
            return None
        return session


def append_turn(sid: str, speaker: str, text: str, payload: dict | None) -> dict | None:
    with _lock:
        session = _sessions.get(sid)
        if not session or session["stopped"]:
            return None
        session["turns"].append({"speaker": speaker, "text": text, "at": time.time()})
        # Long meetings must stay in model context until the rolling summary lands.
        session["turns"] = session["turns"][-100:]
        if payload is not None:
            session["last_payload"] = payload
        session["updated_at"] = time.time()
        _refresh_title(session)
        return session


def add_answer_card(sid: str, card: dict) -> dict | None:
    """Append a Q&A card; newest at the end, capped so history stays bounded."""
    with _lock:
        session = _sessions.get(sid)
        if not session:
            return None
        card = dict(card)
        if not card.get("id"):
            card["id"] = "ans_" + secrets.token_urlsafe(6)
        if not str(card.get("created_at") or "").strip():
            card["created_at"] = time.time()
        cards = session.setdefault("answer_cards", [])
        cards.append(card)
        session["answer_cards"] = cards[-50:]
        session["updated_at"] = time.time()
        return card


_CARD_FIELDS = {
    "question", "question_raw", "answer", "alternatives", "topic", "topic_points",
    "verified_note", "sources", "kb_refs", "search_status", "needs_lookup",
    "lookup_reason", "lookup_query", "utterance_id",
}


def bump_routing_stat(sid: str, decision: str) -> dict:
    """Track how many utterances were filtered vs archived vs answered."""
    with _lock:
        session = _sessions.get(sid)
        if not session:
            return {"filtered": 0, "archived": 0, "answered": 0}
        st = session.setdefault("routing_stats", {"filtered": 0, "archived": 0, "answered": 0})
        key = (decision or "").lower()
        if key == "ignore":
            st["filtered"] = int(st.get("filtered") or 0) + 1
        elif key == "archive_only":
            st["archived"] = int(st.get("archived") or 0) + 1
        elif key == "answer_and_update":
            st["answered"] = int(st.get("answered") or 0) + 1
        return dict(st)


def routing_stats(session: dict | None) -> dict:
    if not session:
        return {"filtered": 0, "archived": 0, "answered": 0}
    st = session.get("routing_stats") or {}
    return {
        "filtered": int(st.get("filtered") or 0),
        "archived": int(st.get("archived") or 0),
        "answered": int(st.get("answered") or 0),
    }


def patch_card(sid: str, card_id: str, **fields) -> dict | None:
    """Patch an existing card (workspace results, verified supplements)."""
    with _lock:
        session = _sessions.get(sid)
        if not session:
            return None
        for card in session.get("answer_cards") or []:
            if card.get("id") != card_id:
                continue
            for key, value in fields.items():
                if key in _CARD_FIELDS and value is not None:
                    card[key] = value
            session["updated_at"] = time.time()
            return card
        return None


def toggle_pin_card(sid: str, card_id: str) -> dict | None:
    with _lock:
        session = _sessions.get(sid)
        if not session:
            return None
        for card in session.get("answer_cards") or []:
            if card.get("id") == card_id:
                card["pinned"] = not card.get("pinned")
                session["updated_at"] = time.time()
                return card
        return None


def regenerate_card(sid: str, card_id: str, answer: str, alternatives=None) -> dict | None:
    """Replace the spoken answer of an existing card (e.g. 更简短/更专业 regen)."""
    with _lock:
        session = _sessions.get(sid)
        if not session:
            return None
        for card in session.get("answer_cards") or []:
            if card.get("id") == card_id:
                if answer:
                    card["answer"] = str(answer)[:1200]
                if isinstance(alternatives, list):
                    card["alternatives"] = [str(x)[:400] for x in alternatives if str(x)][:2]
                session["updated_at"] = time.time()
                return card
        return None


def latest_answer_fields(session: dict) -> dict | None:
    """The answer currently on screen: pinned card wins, else the newest."""
    cards = session.get("answer_cards") or []
    if not cards:
        return None
    for card in reversed(cards):
        if card.get("pinned"):
            return card
    return cards[-1]


def set_brief(sid: str, *, customer=None, industry=None, role=None, goal=None, title=None) -> dict | None:
    """Mid-meeting brief editing: every field is optional."""
    with _lock:
        session = _sessions.get(sid)
        if not session:
            return None
        if customer is not None:
            session["customer"] = str(customer).strip()[:80]
        if industry is not None:
            session["industry"] = str(industry).strip()[:80]
        if role is not None:
            session["role"] = str(role).strip()[:80]
        if goal is not None:
            session["brief_goal"] = str(goal).strip()[:400]
        if title is not None and str(title).strip():
            session["title"] = str(title).strip()[:80]
        session["updated_at"] = time.time()
        _refresh_title(session)
        return session


def set_rolling_summary(sid: str, summary: str) -> dict | None:
    with _lock:
        session = _sessions.get(sid)
        if not session:
            return None
        session["rolling_summary"] = str(summary or "").strip()[:4000]
        session["updated_at"] = time.time()
        return session


def mark_summarized(sid: str, count: int) -> dict | None:
    with _lock:
        session = _sessions.get(sid)
        if not session:
            return None
        session["summarized_turns"] = int(count)
        return session


def set_recap(sid: str, recap: dict) -> dict | None:
    with _lock:
        session = _sessions.get(sid)
        if not session:
            return None
        session["recap"] = recap if isinstance(recap, dict) else None
        session["updated_at"] = time.time()
        return session


def set_payload(sid: str, payload: dict) -> dict | None:
    with _lock:
        session = _sessions.get(sid)
        if not session:
            return None
        session["last_payload"] = payload
        session["updated_at"] = time.time()
        _refresh_title(session)
        return session


def apply_snapshot(sid: str, *, transcript=None, speaker_roles=None, title=None, title_manual=None, asked_questions=None) -> dict | None:
    with _lock:
        session = _sessions.get(sid)
        if not session:
            return None
        if isinstance(transcript, list):
            # Guard: never wipe an existing non-empty transcript with an empty snapshot
            if transcript or not session.get("transcript"):
                session["transcript"] = transcript[-200:]
        if isinstance(speaker_roles, dict):
            session["speaker_roles"] = {str(k)[:32]: str(v)[:16] for k, v in list(speaker_roles.items())[:16]}
        if isinstance(asked_questions, list):
            cleaned = []
            for q in asked_questions:
                text = str(q).strip()[:80]
                if text and text not in cleaned:
                    cleaned.append(text)
            session["asked_questions"] = cleaned[-30:]
        if title_manual is True and title:
            clean_t = str(title).strip()[:80]
            if clean_t:
                session["title"] = clean_t
                session["title_manual"] = True
        elif title and not session.get("title_manual") and _is_placeholder_title(session.get("title") or ""):
            clean_t = str(title).strip()[:80]
            if clean_t and not _is_placeholder_title(clean_t):
                session["title"] = clean_t
        session["updated_at"] = time.time()
        _refresh_title(session)
        return session


def set_auto_title(sid: str, title: str) -> str | None:
    """Update meeting title from periodic LLM summarization unless user manually edited it."""
    clean_t = _clean_title(title)
    if not clean_t:
        return None
    with _lock:
        session = _sessions.get(sid)
        if not session or session.get("title_manual"):
            return None
        session["title"] = clean_t
        session["auto_title_turns"] = len(session.get("transcript") or session.get("turns") or [])
        session["auto_title_at"] = time.time()
        session["updated_at"] = time.time()
        return clean_t


def stop(sid: str) -> dict | None:
    with _lock:
        session = _sessions.get(sid)
        if not session:
            return None
        session["stopped"] = True
        session["updated_at"] = time.time()
        return session


def resume(sid: str) -> dict | None:
    with _lock:
        session = _sessions.get(sid)
        if not session:
            return None
        session["stopped"] = False
        session["updated_at"] = time.time()
        return session


def clear(sid: str) -> dict | None:
    """Detach the finished session from active memory without wiping its saved history."""
    with _lock:
        return _sessions.pop(sid, None)


def load_from_history(owner: str, sid: str) -> dict | None:
    rec = history.load(owner, sid)
    if not rec:
        return None
    session = {
        "id": rec["id"],
        "owner": owner,
        "customer": rec.get("customer") or "",
        "industry": rec.get("industry") or "",
        "role": rec.get("role") or "",
        "demo_script_id": "",
        "title": rec.get("title") or "未命名会议",
        "title_manual": bool(rec.get("title_manual")),
        "created_at": rec.get("created_at") or time.time(),
        "updated_at": rec.get("updated_at") or time.time(),
        "stopped": True,
        "turns": rec.get("turns") or [],
        "transcript": rec.get("transcript") or [],
        "speaker_roles": rec.get("speaker_roles") or {},
        "asked_questions": rec.get("asked_questions") or [],
        "answer_cards": rec.get("answer_cards") or [],
        "brief_goal": rec.get("brief_goal") or "",
        "rolling_summary": rec.get("rolling_summary") or "",
        "summarized_turns": int(rec.get("summarized_turns") or 0),
        "recap": rec.get("recap") if isinstance(rec.get("recap"), dict) else None,
        "last_payload": rec.get("payload"),
        "routing_stats": rec.get("routing_stats") if isinstance(rec.get("routing_stats"), dict) else {"filtered": 0, "archived": 0, "answered": 0},
    }
    with _lock:
        _sessions[sid] = session
    return session


def persist(session: dict) -> None:
    owner = session.get("owner")
    if not owner:
        return
    # Ironclad guard: never let an empty in-memory state wipe an existing non-empty history file
    has_mem = bool(session.get("transcript") or session.get("turns") or session.get("answer_cards"))
    if not has_mem:
        existing = history.load(owner, session["id"])
        if existing and (existing.get("transcript") or existing.get("turns") or existing.get("answer_cards")):
            return
    history.save(owner, {
        "id": session["id"],
        "title": session.get("title") or "",
        "title_manual": bool(session.get("title_manual")),
        "industry": session.get("industry") or "",
        "customer": session.get("customer") or "",
        "role": session.get("role") or "",
        "created_at": session.get("created_at"),
        "updated_at": session.get("updated_at"),
        "stopped": session.get("stopped"),
        "speaker_roles": session.get("speaker_roles") or {},
        "asked_questions": session.get("asked_questions") or [],
        "answer_cards": session.get("answer_cards") or [],
        "brief_goal": session.get("brief_goal") or "",
        "rolling_summary": session.get("rolling_summary") or "",
        "summarized_turns": int(session.get("summarized_turns") or 0),
        "recap": session.get("recap") if isinstance(session.get("recap"), dict) else None,
        "turns": session.get("turns") or [],
        "transcript": session.get("transcript") or [],
        "payload": session.get("last_payload"),
        "routing_stats": routing_stats(session),
        "turn_count": len(session.get("transcript") or session.get("turns") or []),
    })


def public_view(session: dict) -> dict:
    return {
        "id": session["id"],
        "title": session.get("title") or "未命名会议",
        "title_manual": bool(session.get("title_manual")),
        "customer": session["customer"],
        "industry": session["industry"],
        "role": session["role"],
        "demo_script_id": session["demo_script_id"],
        "stopped": session["stopped"],
        "created_at": session.get("created_at"),
        "updated_at": session.get("updated_at"),
        "turn_count": len(session.get("transcript") or session["turns"]),
        "payload": session.get("last_payload"),
        "speaker_roles": session.get("speaker_roles") or {},
        "asked_questions": session.get("asked_questions") or [],
        "answer_cards": session.get("answer_cards") or [],
        "brief_goal": session.get("brief_goal") or "",
        "recap": session.get("recap") if isinstance(session.get("recap"), dict) else None,
        "transcript": session.get("transcript") or [],
        "routing_stats": routing_stats(session),
    }


_BAD_TITLE_SUBS = ("待确认", "待明确", "未明确", "未提供", "未知", "未命名", "暂无", "新会议")
_DATE_TITLE_RE = re.compile(r"^\d{1,2}月\d{1,2}日\s+\d{1,2}:\d{2}\s*会议$")


def _is_placeholder_title(s: str) -> bool:
    t = (s or "").strip()
    if not t:
        return True
    if _DATE_TITLE_RE.match(t):
        return True
    return any(bad in t for bad in _BAD_TITLE_SUBS)


def _clean_title(s: str) -> str:
    t = (s or "").strip().strip("「」\"'《》【】")
    if _is_placeholder_title(t):
        return ""
    return t[:48]


def _default_date_title(ts: float | None = None) -> str:
    lt = time.localtime(ts or time.time())
    return f"{lt.tm_mon}月{lt.tm_mday}日 {lt.tm_hour:02d}:{lt.tm_min:02d} 会议"


def _derive_auto_title(session: dict) -> str:
    payload = session.get("last_payload") or {}
    # 1. Explicit LLM-summarized meeting title (highest quality)
    llm_title = _clean_title(payload.get("meeting_title") or "")
    if llm_title:
        return llm_title

    customer = _clean_title(session.get("customer") or "")
    industry = _clean_title(session.get("industry") or "")
    ans = payload.get("answer") if isinstance(payload.get("answer"), dict) else {}
    topic = _clean_title(ans.get("topic") or "")
    nodes = payload.get("nodes") or []
    ai_node = next((_clean_title(n.get("label") or "") for n in nodes if n.get("kind") == "ai_entry" and _clean_title(n.get("label") or "")), "")
    pain_node = next((_clean_title(n.get("label") or "") for n in nodes if n.get("kind") == "pain" and _clean_title(n.get("label") or "")), "")

    # 2. Check recent answer cards' topics if current payload has none
    if not topic:
        cards = session.get("answer_cards") or []
        topics = []
        for c in reversed(cards):
            t = _clean_title(c.get("topic") or "")
            if t and t not in topics:
                topics.append(t)
            if len(topics) >= 2:
                break
        if topics:
            topic = "与".join(topics) + "讨论" if len(topics) == 2 else topics[0]

    # 3. Compose natural human meeting title
    if customer and topic:
        return f"{customer} · {topic}"[:48]
    if topic and ai_node and ai_node != topic and topic not in ai_node:
        return f"{topic} · {ai_node}"[:48]
    if ai_node:
        return f"{ai_node}方案讨论"[:48] if len(ai_node) <= 10 else ai_node
    if pain_node:
        return pain_node
    if topic:
        return f"{topic}交流"[:48] if len(topic) <= 8 else topic
    if customer:
        return customer
    if industry:
        return f"{industry}项目交流"[:48]
    return ""


def _refresh_title(session: dict) -> None:
    if session.get("title_manual"):
        return
    # Once whole-conversation auto-title has run, do not let a single-turn payload overwrite it
    if session.get("auto_title_at") and _clean_title(session.get("title") or ""):
        return
    auto = _derive_auto_title(session)
    if auto:
        session["title"] = auto
        return
    current = _clean_title(session.get("title") or "")
    if current:
        session["title"] = current
        return
    session["title"] = _default_date_title(session.get("created_at"))
