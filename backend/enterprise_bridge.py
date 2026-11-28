"""Read-only enterprise knowledge & memory bridge for 芝士 (Cheese).

Optional integration with:
1. Local SQLite enterprise memory store (via ENTERPRISE_MEMORY_DB)
2. Synced AI-table / CRM ledger JSON packs (via ENTERPRISE_LEDGER_DIR)

Strictly read-only, zero lock risk, sub-second latency.
"""
from __future__ import annotations

import glob
import json
import os
import re
import sqlite3
import time
from pathlib import Path

MEMORY_DB = os.environ.get("ENTERPRISE_MEMORY_DB", "")
MEMORY_ACCOUNT = os.environ.get("ENTERPRISE_MEMORY_ACCOUNT", "")
LEDGER_DIR = os.environ.get("ENTERPRISE_LEDGER_DIR", "")

_STOP_WORDS = {
    "我们", "你们", "他们", "这个", "那个", "什么", "怎么", "怎么样", "多少", "哪些",
    "为什么", "能不能", "可不可以", "一下", "请问", "帮我", "给我", "客户", "公司",
    "目前", "现在", "最近", "情况", "问题", "方面", "的话", "就是", "还是", "或者",
    "应该", "需要", "已经", "没有", "有没有", "是否", "可以", "关于", "针对", "回应",
    "话术", "介绍", "一下", "查下", "看看", "知道", "了解", "确认",
}

_ledger_cache: dict = {"loaded_at": 0.0, "docs": [], "stats": {"ledger_rows": 0, "packs": 0}}
_memory_stats_cache: dict = {"loaded_at": 0.0, "memories": 0, "documents": 0, "ok": False}


def extract_terms(query: str, customer: str = "", max_terms: int = 4) -> list[str]:
    """Extract high-signal Chinese/Latin search terms from a natural spoken question."""
    terms: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        t = tok.strip()
        if not t or len(t) < 2 or t in _STOP_WORDS or t.lower() in seen:
            return
        seen.add(t.lower())
        terms.append(t)

    # 1. Explicit customer name from brief is highest-signal entity
    if customer:
        c = re.sub(r"(有限公司|集团|股份|科技|新材料|新材|智能)$", "", customer.strip())
        if len(c) >= 2:
            _add(c)
        elif len(customer.strip()) >= 2:
            _add(customer.strip())

    # 2. Explicit space/punctuation separated tokens
    q = (query or "").strip()
    for part in re.split(r"[\s，,。.!！?？、；;：:「」\"'“”()（）]+", q):
        if not part:
            continue
        # Extract ASCII acronyms/words (ERP, POC, AI, 268...)
        for w in re.findall(r"[A-Za-z][A-Za-z0-9_-]{1,15}", part):
            _add(w)
        # Extract CJK segments and split long sentences into meaningful chunks
        for run in re.findall(r"[\u4e00-\u9fff]{2,}", part):
            if len(run) <= 6:
                _add(run)
            else:
                # Pull known domain keywords + 2-4 char chunks
                for kw in (
                    "报价", "价格", "预算", "合同", "回款", "签约", "场景", "交付", "周期",
                    "停线", "私有化", "数据安全", "风险", "阻塞", "行动项", "进展", "质检",
                    "采购", "排产", "ERP", "MES", "POC", "听记", "台账", "方案", "案例",
                ):
                    if kw in run:
                        _add(kw)
                if len(terms) < 2:
                    # Fallback: take first & last 2-char phrases
                    _add(run[:2])
                    if len(run) >= 4:
                        _add(run[-2:])

    return terms[:max_terms]


def _extract_cell_text(cells: dict) -> tuple[str, str]:
    """Flatten a DingTalk AI-table row cells dict into (title, readable_text)."""
    parts: list[str] = []
    title = ""
    for _k, v in (cells or {}).items():
        if v is None or v == "":
            continue
        if isinstance(v, str):
            s = v.strip()
        elif isinstance(v, (int, float)):
            s = str(v)
        elif isinstance(v, dict):
            s = str(v.get("name") or v.get("text") or v.get("value") or "").strip()
        elif isinstance(v, list):
            items = []
            for x in v:
                if isinstance(x, dict):
                    items.append(str(x.get("name") or x.get("text") or "").strip())
                elif x:
                    items.append(str(x).strip())
            s = "、".join(i for i in items if i)
        else:
            s = ""
        if not s:
            continue
        if not title and 2 <= len(s) <= 40 and "\n" not in s and not s.startswith("http"):
            title = s
        parts.append(s)
    text = " | ".join(parts)
    text = re.sub(r"\s+", " ", text).strip()
    return (title or text[:28]), text[:500]


def _load_ledger() -> dict:
    now = time.time()
    if now - _ledger_cache["loaded_at"] < 60 and _ledger_cache["docs"]:
        return _ledger_cache
    base = Path(LEDGER_DIR)
    docs: list[dict] = []
    ledger_rows = 0
    packs = 0

    if base.exists():
        # 1. AI 表格台账快照 (项目 / 风险 / 任务 / 更新日志)
        table_files = [
            ("项目台账", base / "sync_state" / "项目.json"),
            ("风险与阻塞", base / "sync_state" / "风险.json"),
            ("行动项", base / "sync_state" / "任务.json"),
            ("更新日志", base / "sync_state" / "更新日志.json"),
        ]
        for label, fp in table_files:
            if not fp.exists():
                continue
            try:
                rows = json.loads(fp.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(rows, list):
                continue
            for row in rows[:600]:
                cells = row.get("cells") if isinstance(row, dict) else None
                if not isinstance(cells, dict):
                    continue
                title, text = _extract_cell_text(cells)
                if len(text) < 8:
                    continue
                docs.append({
                    "source_type": "ledger",
                    "category": f"AI台账·{label}",
                    "title": title[:48],
                    "text": text,
                })
                ledger_rows += 1

        # 2. 编译后的客户记忆包 (*_pack.json)
        for fp in sorted(glob.glob(str(base / "memory_packs" / "*_pack.json"))):
            try:
                pack = json.loads(Path(fp).read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(pack, dict):
                continue
            packs += 1
            cname = str(pack.get("customer") or Path(fp).stem.replace("_pack", "")).strip()
            for sec_key, sec_lbl in (("facts", "事实卡"), ("judgments", "判断卡"), ("open_questions", "未决问题")):
                for item in pack.get(sec_key) or []:
                    if isinstance(item, dict):
                        txt = " ".join(str(v) for v in item.values() if isinstance(v, (str, int, float)))
                    else:
                        txt = str(item)
                    txt = re.sub(r"\s+", " ", txt).strip()
                    if len(txt) < 6:
                        continue
                    docs.append({
                        "source_type": "ledger",
                        "category": f"客户记忆包·{cname}",
                        "title": f"{cname} · {sec_lbl}",
                        "text": txt[:460],
                    })

    _ledger_cache["loaded_at"] = now
    _ledger_cache["docs"] = docs
    _ledger_cache["stats"] = {"ledger_rows": ledger_rows, "packs": packs}
    return _ledger_cache


def search_ledger(terms: list[str], top_k: int = 2) -> list[dict]:
    if not terms:
        return []
    cache = _load_ledger()
    scored: list[tuple[float, dict]] = []
    for d in cache["docs"]:
        hay = (d["title"] + " " + d["text"]).lower()
        hits = sum(1 for t in terms if t.lower() in hay)
        if hits == 0:
            continue
        score = hits * 3.0
        if "客户记忆包" in d["category"]:
            score += 1.8
        elif "项目台账" in d["category"] or "风险" in d["category"]:
            score += 1.0
        scored.append((score, d))
    scored.sort(key=lambda x: -x[0])
    out = []
    seen_txt: set[str] = set()
    for _sc, d in scored:
        key = d["text"][:60]
        if key in seen_txt:
            continue
        seen_txt.add(key)
        out.append({
            "source_type": "ledger",
            "category": d["category"],
            "title": d["title"],
            "snippet": d["text"][:240],
        })
        if len(out) >= top_k:
            break
    return out


def search_memory(terms: list[str], top_k: int = 2) -> list[dict]:
    """Read-only query against the configured SQLite enterprise memory database."""
    if not terms or not os.path.exists(MEMORY_DB):
        return []
    try:
        db = sqlite3.connect(f"file:{MEMORY_DB}?mode=ro&immutable=1", uri=True, timeout=3)
        db.row_factory = sqlite3.Row
    except Exception:
        return []

    def _run_terms(use_terms: list[str]) -> list[dict]:
        where = " WHERE i.account=?"
        args: list = [MEMORY_ACCOUNT]
        for term in use_terms:
            where += " AND (i.text LIKE ? OR d.title LIKE ?)"
            args += ["%" + term + "%", "%" + term + "%"]
        sql = (
            "SELECT i.signature, count(DISTINCT i.id) AS occurrences,"
            " count(DISTINCT i.document) AS source_count, max(i.occurred) AS occurred,"
            " max(i.seen) AS seen"
            " FROM governed_memories i"
            " JOIN documents d ON d.account=i.account AND d.id=i.document"
            " AND d.version=i.version AND d.state='available'"
            + where
            + " GROUP BY i.signature ORDER BY occurrences DESC, seen DESC LIMIT ?"
        )
        args.append(top_k * 4)
        agg = [dict(r) for r in db.execute(sql, args)]
        rows = []
        for a in agg:
            rep = db.execute(
                "SELECT i.text, i.entities, d.title"
                " FROM governed_memories i JOIN documents d ON d.account=i.account"
                " AND d.id=i.document AND d.version=i.version AND d.state='available'"
                " WHERE i.account=? AND i.signature=?"
                " ORDER BY length(i.text) DESC LIMIT 1",
                (MEMORY_ACCOUNT, a["signature"]),
            ).fetchone()
            if rep:
                rows.append({**a, "text": rep["text"], "entities": rep["entities"], "title": rep["title"]})
        for r in rows:
            score = min(r["occurrences"] or 0, 10) * 0.5
            ents = r.get("entities") or ""
            score += sum(1 for t in use_terms if t in ents) * 3.0
            r["_score"] = score
        rows.sort(key=lambda x: -x["_score"])
        return rows[:top_k]

    try:
        # Try AND of top 2 terms first; if empty, fallback to primary term
        rows = _run_terms(terms[:2])
        if not rows and len(terms) > 1:
            rows = _run_terms([terms[0]])
    except Exception:
        rows = []
    finally:
        try:
            db.close()
        except Exception:
            pass

    out = []
    for r in rows:
        title = (r.get("title") or "治理记忆").strip()
        text = re.sub(r"\s+", " ", str(r.get("text") or "")).strip()
        if not text:
            continue
        out.append({
            "source_type": "memory",
            "category": "记忆底座",
            "title": title[:48],
            "snippet": text[:240],
        })
    return out


def search_all(query: str, *, customer: str = "", top_ledger: int = 2, top_memory: int = 2) -> list[dict]:
    terms = extract_terms(query, customer=customer)
    if not terms:
        return []
    hits: list[dict] = []
    hits.extend(search_ledger(terms, top_k=top_ledger))
    hits.extend(search_memory(terms, top_k=top_memory))
    return hits


def status() -> dict:
    now = time.time()
    cache = _load_ledger()
    if now - _memory_stats_cache["loaded_at"] > 120:
        ok = False
        memories = 0
        documents = 0
        if os.path.exists(MEMORY_DB):
            try:
                db = sqlite3.connect(f"file:{MEMORY_DB}?mode=ro&immutable=1", uri=True, timeout=2)
                memories = int(db.execute("SELECT count(*) FROM governed_memories WHERE account=?", (MEMORY_ACCOUNT,)).fetchone()[0])
                documents = int(db.execute("SELECT count(*) FROM documents WHERE account=? AND state='available'", (MEMORY_ACCOUNT,)).fetchone()[0])
                db.close()
                ok = True
            except Exception:
                ok = False
        _memory_stats_cache.update({"loaded_at": now, "memories": memories, "documents": documents, "ok": ok})
    return {
        "memory_ok": _memory_stats_cache["ok"],
        "memory_count": _memory_stats_cache["memories"],
        "memory_docs": _memory_stats_cache["documents"],
        "ledger_rows": cache["stats"]["ledger_rows"],
        "packs": cache["stats"]["packs"],
    }
