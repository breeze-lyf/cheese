import json
import os
import urllib.request

SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
SEARCH_TIMEOUT_S = float(os.environ.get("SEARCH_TIMEOUT_S", "12"))
# rerank_score >= 1.5 is DeepSeek's own "high quality" bar; we accept a little
# below it so niche industrial topics still surface, but never pure noise.
MIN_RESULT_SCORE = 1.2


def provider() -> str | None:
    if os.environ.get("DEEPSEEK_API_KEY"):
        return "deepseek"
    if os.environ.get("TAVILY_API_KEY"):
        return "tavily"
    if os.environ.get("BOCHA_API_KEY"):
        return "bocha"
    if os.environ.get("SEARCH_PROVIDER") and os.environ.get("SEARCH_API_KEY"):
        return os.environ["SEARCH_PROVIDER"].strip().lower()
    return None


def configured() -> bool:
    return provider() is not None


def status() -> str:
    return "idle" if configured() else "not_configured"


def lookup(query: str) -> tuple[list, str]:
    """Search the web via DeepSeek Search API. Returns (case_cards, status).

    Only results with a real http(s) source URL survive; anything without a
    link is dropped rather than shown as a fact.
    """
    query = (query or "").strip()[:128]
    if not query or not configured():
        return [], "not_configured"
    req = urllib.request.Request(
        SEARCH_URL,
        data=json.dumps({"query": query, "count": 6, "need_content": False}).encode(),
        method="POST",
        headers={
            "Authorization": "Bearer " + os.environ["DEEPSEEK_API_KEY"],
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 live-assist/0.1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=SEARCH_TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return [], "error"
    cards = []
    for r in data.get("results") or []:
        if not isinstance(r, dict):
            continue
        url = str(r.get("url") or "")
        if not url.startswith("http://") and not url.startswith("https://"):
            continue
        try:
            score = float(r.get("rerank_score") or 0)
        except (TypeError, ValueError):
            score = 0.0
        if score < MIN_RESULT_SCORE:
            continue
        cards.append({
            "title": str(r.get("title") or "")[:80],
            "action": str(r.get("summary") or r.get("snippet") or "")[:120],
            "result": "",
            "source_url": url[:500],
            "source_title": str(r.get("site_name") or r.get("title") or "")[:80],
            "verified": False,
        })
        if len(cards) >= 3:
            break
    if not cards:
        return [], "empty"
    return cards, "ready"
