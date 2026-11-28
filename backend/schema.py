import json
from typing import Any

KEYWORD_KINDS = {"industry", "entity", "pain", "action"}
NODE_KINDS = {"pain", "cause", "ai_entry", "input", "process", "outcome"}
SEARCH_STATUSES = {"idle", "running", "ready", "not_configured", "error"}
MODEL_STATUSES = {"ok", "error", "timeout"}


def _as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def empty_answer() -> dict:
    return {"detected_question": "", "answer": "", "alternatives": [], "topic": "", "needs_lookup": False, "lookup_reason": "", "lookup_query": ""}


def empty_payload(*, search_status: str = "not_configured", model_status: str = "ok", error=None) -> dict:
    return {
        "keywords": [],
        "nodes": [],
        "edges": [],
        "case_cards": [],
        "next_questions": [],
        "answer": empty_answer(),
        "topic_points": [],
        "objections": [],
        "commitments": [],
        "signals": [],
        "search_status": search_status if search_status in SEARCH_STATUSES else "error",
        "model_status": model_status if model_status in MODEL_STATUSES else "error",
        "error": error,
    }


def validate_payload(raw: Any, *, search_status: str, model_status: str, error=None) -> dict:
    data = raw if isinstance(raw, dict) else {}
    keywords = []
    for item in data.get("keywords") or []:
        if not isinstance(item, dict):
            continue
        text = _as_str(item.get("text"))
        if not text:
            continue
        kind = _as_str(item.get("kind"), "entity")
        if kind not in KEYWORD_KINDS:
            kind = "entity"
        try:
            weight = float(item.get("weight", 1))
        except (TypeError, ValueError):
            weight = 1.0
        keywords.append({"text": text[:40], "weight": weight, "kind": kind})

    nodes = []
    seen = set()
    for item in data.get("nodes") or []:
        if not isinstance(item, dict):
            continue
        nid = _as_str(item.get("id"))
        label = _as_str(item.get("label"))
        kind = _as_str(item.get("kind"), "entity")
        if not nid or not label or nid in seen:
            continue
        if kind not in NODE_KINDS:
            kind = "cause"
        seen.add(nid)
        nodes.append({"id": nid[:32], "label": label[:32], "kind": kind})

    node_ids = {n["id"] for n in nodes}
    edges = []
    for item in data.get("edges") or []:
        if not isinstance(item, dict):
            continue
        src = _as_str(item.get("from") or item.get("source"))
        dst = _as_str(item.get("to") or item.get("target"))
        if src not in node_ids or dst not in node_ids or src == dst:
            continue
        edges.append({"from": src, "to": dst, "label": _as_str(item.get("label"))[:20]})

    cards = []
    for item in data.get("case_cards") or []:
        if not isinstance(item, dict):
            continue
        url = _as_str(item.get("source_url"))
        title = _as_str(item.get("title"))
        if not title:
            continue
        if not url.startswith("http://") and not url.startswith("https://"):
            # Unsourced claims are omitted rather than shown as facts.
            continue
        cards.append({
            "title": title[:80],
            "action": _as_str(item.get("action"))[:120],
            "result": _as_str(item.get("result"))[:120],
            "source_url": url[:500],
            "source_title": _as_str(item.get("source_title") or title)[:80],
            "verified": False,
        })

    questions = []
    for item in data.get("next_questions") or []:
        text = _as_str(item)
        if text:
            questions.append(text[:40])
    questions = questions[:1]

    # Live answer card: detect the customer's question and produce a sayable reply.
    ans_raw = data.get("answer")
    if isinstance(ans_raw, dict):
        answer = {
            "detected_question": _as_str(ans_raw.get("detected_question"))[:200],
            "answer": _as_str(ans_raw.get("answer"))[:800],
            "alternatives": [_as_str(x)[:400] for x in (ans_raw.get("alternatives") or []) if _as_str(x)][:2],
            "topic": _as_str(ans_raw.get("topic"))[:20],
            "needs_lookup": bool(ans_raw.get("needs_lookup")),
            "lookup_reason": _as_str(ans_raw.get("lookup_reason"))[:40],
            "lookup_query": _as_str(ans_raw.get("lookup_query"))[:60],
        }
    else:
        # Tolerate models that reply with a bare string or top-level fields.
        answer = {
            "detected_question": _as_str(data.get("detected_question"))[:200],
            "answer": _as_str(ans_raw)[:800],
            "alternatives": [_as_str(x)[:400] for x in (data.get("alternatives") or []) if _as_str(x)][:2],
            "topic": _as_str(data.get("topic"))[:20],
            "needs_lookup": bool(data.get("needs_lookup")),
            "lookup_reason": _as_str(data.get("lookup_reason"))[:40],
            "lookup_query": _as_str(data.get("lookup_query"))[:60],
        }
    topic_points = [_as_str(x)[:120] for x in (data.get("topic_points") or []) if _as_str(x)][:4]

    objections = []
    for item in data.get("objections") or []:
        if isinstance(item, str):
            text = _as_str(item)
            if text:
                objections.append({"text": text[:100], "status": "open", "severity": "medium"})
            continue
        if not isinstance(item, dict):
            continue
        text = _as_str(item.get("text"))
        if not text:
            continue
        st_obj = _as_str(item.get("status"), "open").lower()
        if st_obj not in {"open", "addressed"}:
            st_obj = "open"
        sev = _as_str(item.get("severity"), "medium").lower()
        if sev not in {"high", "medium"}:
            sev = "medium"
        objections.append({"text": text[:100], "status": st_obj, "severity": sev})

    commitments = []
    for item in data.get("commitments") or []:
        if isinstance(item, str):
            text = _as_str(item)
            if text:
                commitments.append({"text": text[:120], "owner": "我方", "due_hint": ""})
            continue
        if not isinstance(item, dict):
            continue
        text = _as_str(item.get("text"))
        if not text:
            continue
        commitments.append({
            "text": text[:120],
            "owner": _as_str(item.get("owner"), "我方")[:16],
            "due_hint": _as_str(item.get("due_hint"))[:32],
        })

    signals = []
    for item in data.get("signals") or []:
        if isinstance(item, str):
            lbl = _as_str(item)
            if lbl:
                signals.append({"label": lbl[:16], "tone": "neutral"})
            continue
        if not isinstance(item, dict):
            continue
        lbl = _as_str(item.get("label"))
        if not lbl:
            continue
        tone = _as_str(item.get("tone"), "neutral").lower()
        if tone not in {"positive", "caution", "neutral"}:
            tone = "neutral"
        signals.append({"label": lbl[:16], "tone": tone})

    err = error
    if err is not None and not isinstance(err, dict):
        err = {"code": "error", "message": _as_str(err)}
    if isinstance(err, dict):
        err = {"code": _as_str(err.get("code"), "error")[:40], "message": _as_str(err.get("message"))[:200]}
        if not err["message"]:
            err = None

    status_search = search_status if search_status in SEARCH_STATUSES else "error"
    if status_search == "not_configured":
        cards = []

    return {
        "meeting_title": _as_str(data.get("meeting_title"))[:40],
        "keywords": keywords[:12],
        "nodes": nodes[:16],
        "edges": edges[:24],
        "case_cards": cards[:5],
        "next_questions": questions,
        "answer": answer,
        "topic_points": topic_points,
        "objections": objections[:6],
        "commitments": commitments[:6],
        "signals": signals[:4],
        "search_status": status_search,
        "model_status": model_status if model_status in MODEL_STATUSES else "error",
        "error": err,
    }


def parse_model_json(text: str) -> dict:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.startswith("json"):
            raw = raw[4:]
        raw = raw.strip()
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        try:
            data = json.loads(raw[start:end + 1])
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            return {}
    return {}
