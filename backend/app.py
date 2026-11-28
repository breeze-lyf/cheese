#!/usr/bin/env python3
import json
import re
import secrets
import sys
import os
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import history
import kb
import mcp_client
import model
import platform_auth
import router
import schema
import search
import sessions
import enterprise_bridge

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8812"))


def _token_ok(handler: BaseHTTPRequestHandler) -> bool:
    expected = os.environ.get("ACCESS_TOKEN") or ""
    if not expected:
        return False
    auth = handler.headers.get("Authorization") or ""
    token = handler.headers.get("X-Access-Token") or ""
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip() or token
    if not token or len(expected) < 8:
        return False
    return hmac_compare(token, expected)


def hmac_compare(a: str, b: str) -> bool:
    import hmac
    return hmac.compare_digest(a.encode(), b.encode())


def _authorized(handler: BaseHTTPRequestHandler) -> bool:
    origin = handler.headers.get("Origin")
    if not platform_auth.origin_ok(origin):
        return False
    if _token_ok(handler):
        return True
    return platform_auth.platform_cookie_ok(handler.headers.get("Cookie"))


def _owner(handler: BaseHTTPRequestHandler) -> str | None:
    return platform_auth.owner_key(
        cookie=handler.headers.get("Cookie"),
        token_ok=_token_ok(handler),
    )


def _view_and_save(session: dict) -> dict:
    try:
        sessions.persist(session)
    except Exception:
        pass
    return sessions.public_view(session)


def _read_json(handler: BaseHTTPRequestHandler):
    length = int(handler.headers.get("Content-Length") or 0)
    if length <= 0:
        return {}
    # Long meetings snapshot up to 200 transcript rows; 512KB keeps them safe.
    if length > 524_288:
        raise ValueError("payload too large")
    raw = handler.rfile.read(length)
    try:
        data = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError("invalid json") from exc
    if not isinstance(data, dict):
        raise ValueError("invalid json")
    return data


def _send(handler: BaseHTTPRequestHandler, code: int, body: dict):
    payload = json.dumps(body, ensure_ascii=False).encode()
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(payload)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Robots-Tag", "noindex, nofollow")
    handler.end_headers()
    handler.wfile.write(payload)


SPEAKER_LABELS = {"user": "我", "customer": "客户", "other": "其他参会人"}


def _kb_lookup(owner: str, query: str, *, customer: str = "") -> tuple[str, list[dict]]:
    """Unified knowledge retrieval: private KB + ZITOO AI Ledger + ZITOO Memory Foundation."""
    if not query and not customer:
        return "", []
    refs: list[dict] = []
    lines: list[str] = []

    # 1. Private KB (highest priority)
    try:
        kb_hits = kb.search_chunks(owner, query, top_k=2) if query else []
    except Exception:
        kb_hits = []
    for h in kb_hits:
        refs.append({
            "source_type": "kb",
            "category": str(h.get("category") or "内部知识库")[:20],
            "title": str(h.get("title") or "")[:60],
            "snippet": str(h.get("chunk_text") or "").strip()[:240],
        })

    # 2. Enterprise AI Ledger + Memory Foundation
    try:
        ext_hits = enterprise_bridge.search_all(query, customer=customer, top_ledger=2, top_memory=2)
    except Exception:
        ext_hits = []
    refs.extend(ext_hits)

    # 3. 用户自定义 MCP 外部知识库（并行调用，2.5s 超时保护）
    try:
        mcp_hits = mcp_client.search_mcp_servers(owner, query, max_servers=3, timeout=2.5) if query else []
    except Exception:
        mcp_hits = []
    refs.extend(mcp_hits)

    if not refs:
        return "", []
    lines.append("【企业知识、记忆与 MCP 依据（最高优先级：其中的数字、客户事实、方案口径照用，不要改动、不要编造）】")
    for i, r in enumerate(refs[:6], 1):
        lines.append(f"[{i}]（{r['category']}·{r['title']}）{r['snippet']}")
    return "\n".join(lines), refs[:6]


def _kb_context(owner: str, query: str, *, customer: str = "") -> str:
    ctx, _ = _kb_lookup(owner, query, customer=customer)
    return ctx


def _question_text(q) -> str:
    return q if isinstance(q, str) else str((q or {}).get("text") or "")


def _norm_question(q) -> str:
    text = _question_text(q)
    return "".join(ch for ch in text.lower() if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")


def _brief_prompt(session: dict, extra: str = "") -> str:
    parts = [
        f"客户：{session.get('customer') or '未提供'}",
        f"行业：{session.get('industry') or '未提供'}",
        f"参会人角色：{session.get('role') or '未提供'}",
        f"本次会议目标：{session.get('brief_goal') or '未提供'}",
    ]
    if session.get("rolling_summary"):
        parts.append("此前阶段摘要（更早对话已压缩在这里，仍然有效）：\n" + session["rolling_summary"])
    turns = session.get("turns") or []
    if turns:
        lines = []
        for t in turns[-10:]:
            who = SPEAKER_LABELS.get(t.get("speaker") or "customer", "客户")
            text = str(t.get("text") or "").strip()
            if text:
                lines.append(f"{who}：{text}")
        if lines:
            parts.append("最近对话（按时间顺序，是完整上下文）：\n" + "\n".join(lines))
    if extra:
        parts.append("刚刚新增：" + extra)
    payload = session.get("last_payload") or {}
    nodes = payload.get("nodes") or []
    if nodes:
        chain = "；".join(f"{n.get('kind')}:{n.get('label')}" for n in nodes[:16])
        parts.append("当前图谱节点：" + chain)
    asked = [str(q) for q in (session.get("asked_questions") or []) if str(q).strip()]
    if asked:
        parts.append(
            "已问过或已建议过的追问（不要重复，除非基于客户的新回答有实质跟进）：\n"
            + "\n".join("- " + q for q in asked[-10:])
        )
    parts.append(
        "请结合完整对话历史保持因果链连贯；若话题转换，请改写节点，不要另起一套无关图谱。"
        "不要编造案例或指标。next_questions 通常为空：仅当出现会改变下一步行动的关键未知时，最多给 1 条。"
    )
    return "\n".join(parts)


def _dedupe_questions(payload: dict, session: dict) -> dict:
    """Drop suggested questions that were already asked or suggested before."""
    asked = {_norm_question(q) for q in (session.get("asked_questions") or [])}
    prev = (session.get("last_payload") or {}).get("next_questions") or []
    seen = {_norm_question(q) for q in prev}
    fresh = []
    for q in payload.get("next_questions") or []:
        key = _norm_question(q)
        if not key or key in asked or key in seen:
            continue
        if any(key == _norm_question(x) for x in fresh):
            continue
        fresh.append(q)
    payload["next_questions"] = fresh[:1]
    return payload


def _run_model(prompt: str) -> tuple[dict, str, dict | None, float]:
    t0 = time.time()
    try:
        result = model.complete(prompt)
        raw = schema.parse_model_json(result.get("content") or "")
        payload = schema.validate_payload(
            raw,
            search_status=search.status(),
            model_status="ok",
        )
        return payload, "ok", None, time.time() - t0
    except model.ModelError as exc:
        status = "timeout" if exc.code == "timeout" else "error"
        payload = schema.empty_payload(
            search_status=search.status(),
            model_status=status,
            error={"code": exc.code, "message": exc.message},
        )
        return payload, status, payload["error"], time.time() - t0


def _augment_with_search(payload: dict) -> dict:
    """When the answer flags missing facts, pull real sourced cards from search."""
    ans = payload.get("answer") or {}
    if not ans.get("needs_lookup"):
        return payload
    query = ans.get("lookup_query") or ans.get("detected_question") or ans.get("lookup_reason") or ""
    cards, st = search.lookup(query)
    if cards:
        payload["case_cards"] = cards[:3]
        payload["search_status"] = st
    elif st in {"error", "empty"}:
        payload["search_status"] = st
    return payload


# ---------------------------------------------------------------- SSE ask-stream
_slow_executor = ThreadPoolExecutor(max_workers=int(os.environ.get("SLOW_WORKERS", "6")))


class _ClientGone(Exception):
    """Browser closed the SSE stream mid-answer; abort model generation."""


def _with_kb(owner: str, prompt: str, query: str) -> str:
    ctx = _kb_context(owner, query)
    return prompt + "\n\n" + ctx if ctx else prompt


def _maybe_update_summary(sid: str, owner: str, session: dict) -> None:
    """Every ~10 new turns, fold older dialogue into a rolling summary."""
    turns = session.get("turns") or []
    done_n = int(session.get("summarized_turns") or 0)
    if len(turns) - done_n < 10:
        return
    fresh = sessions.get(sid, owner=owner)
    if not fresh:
        return
    fresh_turns = fresh.get("turns") or []
    if len(fresh_turns) <= done_n:
        return
    try:
        summary = model.summarize_turns(
            fresh.get("rolling_summary") or "",
            fresh_turns[done_n:],
        )
    except Exception:
        return
    if summary:
        sessions.set_rolling_summary(sid, summary)
        sessions.mark_summarized(sid, len(fresh_turns))


def _sse_headers(handler: BaseHTTPRequestHandler) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("X-Accel-Buffering", "no")
    handler.send_header("X-Robots-Tag", "noindex, nofollow")
    handler.end_headers()


def _sse_write(handler: BaseHTTPRequestHandler, event: str, data: dict) -> bool:
    try:
        body = ("event: " + event + "\ndata: " + json.dumps(data, ensure_ascii=False) + "\n\n").encode()
        handler.wfile.write(body)
        handler.wfile.flush()
        return True
    except (BrokenPipeError, ConnectionResetError, OSError):
        return False


def _slow_workspace(sid: str, owner: str, prompt: str, question: str, draft: str, card_id: str) -> dict:
    """Slow channel (executor): full analysis, optional search + verified refine."""
    fresh = sessions.get(sid, owner=owner)
    prompt = _with_kb(owner, prompt, question or draft)
    payload, _status, err, _lat = _run_model(prompt)
    if fresh:
        payload = _dedupe_questions(payload, fresh)
        _maybe_update_summary(sid, owner, fresh)
    ans = payload.get("answer") or {}
    verified = ""
    sources: list = []
    st = payload.get("search_status") or "idle"
    if ans.get("needs_lookup"):
        query = ans.get("lookup_query") or ans.get("detected_question") or ans.get("lookup_reason") or ""
        cards, st2 = search.lookup(query)
        if st2 in {"ready", "empty", "error"}:
            st = st2
        if cards:
            payload["case_cards"] = cards[:3]
            payload["search_status"] = st
            sources = cards[:3]
            verified = model.refine_with_sources(
                question or ans.get("detected_question") or "",
                draft or ans.get("answer") or "",
                cards,
            )
    card_patch: dict = {}
    if card_id and fresh:
        # 主问题只放抽象提炼后的问句：模型没给就再蒸馏一次；仍没有就留空，
        # 绝不把带语气词的原话当问题展示（原话只存 question_raw 作注脚）。
        refined_q = (ans.get("detected_question") or "").strip()
        raw_q = (question or "").strip()
        if not refined_q and raw_q:
            refined_q = model.distill_question(raw_q)
        patch = {
            "alternatives": ans.get("alternatives") or [],
            "topic": ans.get("topic") or "",
            "topic_points": payload.get("topic_points") or [],
        }
        if refined_q:
            patch["question"] = refined_q
        if raw_q:
            patch["question_raw"] = raw_q[:300]
        if verified:
            patch.update({
                "verified_note": verified,
                "sources": sources,
                "search_status": st,
                "needs_lookup": True,
                "lookup_reason": ans.get("lookup_reason") or "",
                "lookup_query": ans.get("lookup_query") or "",
            })
        sessions.patch_card(sid, card_id, **patch)
        card_patch = dict(patch)
    if fresh:
        sessions.set_payload(sid, payload)
    return {
        "payload": payload,
        "card_patch": card_patch,
        "verified_note": verified,
        "sources": sources,
        "search_status": st,
        "error": err,
    }


def _replay_latest_answer(payload: dict, session: dict) -> dict:
    """Keep the on-screen answer stable for archive turns."""
    kept = sessions.latest_answer_fields(session)
    if kept:
        payload["answer"] = {
            "detected_question": kept.get("question") or "",
            "answer": kept.get("answer") or "",
            "alternatives": kept.get("alternatives") or [],
            "topic": kept.get("topic") or "",
            "needs_lookup": bool(kept.get("needs_lookup")),
            "lookup_reason": kept.get("lookup_reason") or "",
            "lookup_query": kept.get("lookup_query") or "",
        }
    return payload


class Handler(BaseHTTPRequestHandler):
    server_version = "live-assist/0.1"

    def log_message(self, fmt, *args):
        # Do not log headers, tokens, or transcript bodies.
        sys_stderr_write = self.address_string()
        try:
            line = fmt % args
        except Exception:
            line = fmt
        if "Authorization" in line or "Bearer" in line or "LLM_KEY" in line:
            line = "[redacted]"
        print(f"{sys_stderr_write} {line}")

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/health":
            _send(self, 200, {
                "ok": True,
                "service": "live-assist",
                "model_configured": model.configured(),
                "search_configured": search.configured(),
                "search_provider": search.provider() or None,
            })
            return
        if path == "/auth/status":
            if not _authorized(self):
                _send(self, 401, {"error": {"code": "unauthorized", "message": "需要登录"}})
                return
            _send(self, 200, {"ok": True, "auth": "ok", "login": "/login?next=/p/live-assist-next/"})
            return
        if path == "/kb/docs":
            if not _authorized(self):
                _send(self, 401, {"error": {"code": "unauthorized", "message": "需要登录"}})
                return
            owner = _owner(self)
            if not owner:
                _send(self, 401, {"error": {"code": "unauthorized", "message": "需要登录"}})
                return
            _send(self, 200, {
                "ok": True,
                "items": kb.list_docs(owner),
                "categories": kb.CAT_LABELS,
                "stats": kb.stats(owner),
                "enterprise_sources": enterprise_bridge.status(),
                "mcp_servers": mcp_client.list_servers(owner),
            })
            return
        if path == "/mcp/servers":
            if not _authorized(self):
                _send(self, 401, {"error": {"code": "unauthorized", "message": "需要登录"}})
                return
            owner = _owner(self)
            if not owner:
                _send(self, 401, {"error": {"code": "unauthorized", "message": "需要登录"}})
                return
            _send(self, 200, {"ok": True, "servers": mcp_client.list_servers(owner)})
            return
        if path == "/history":
            if not _authorized(self):
                _send(self, 401, {"error": {"code": "unauthorized", "message": "需要登录"}})
                return
            owner = _owner(self)
            if not owner:
                _send(self, 401, {"error": {"code": "unauthorized", "message": "需要登录"}})
                return
            _send(self, 200, {
                "ok": True,
                "items": history.list_summaries(owner),
                "retention": "仅保存本账号在本服务上的文字记录、说话人角色与图谱，最多 50 条，不保存录音。清空当前会议不会删除历史。",
            })
            return
        if path.startswith("/history/"):
            if not _authorized(self):
                _send(self, 401, {"error": {"code": "unauthorized", "message": "需要登录"}})
                return
            owner = _owner(self)
            if not owner:
                _send(self, 401, {"error": {"code": "unauthorized", "message": "需要登录"}})
                return
            sid = path.split("/", 2)[2]
            rec = history.load(owner, sid)
            if not rec:
                _send(self, 404, {"error": {"code": "not_found", "message": "没有这条历史"}})
                return
            session = sessions.load_from_history(owner, sid)
            _send(self, 200, sessions.public_view(session) if session else rec)
            return
        if path.startswith("/session/"):
            if not _authorized(self):
                _send(self, 401, {"error": {"code": "unauthorized", "message": "需要登录"}})
                return
            owner = _owner(self)
            sid = path.split("/", 2)[2]
            session = sessions.get(sid, owner=owner) if owner else None
            if not session and owner:
                session = sessions.load_from_history(owner, sid)
            if not session:
                _send(self, 404, {"error": {"code": "not_found", "message": "会话不存在"}})
                return
            _send(self, 200, sessions.public_view(session))
            return
        _send(self, 404, {"error": {"code": "not_found", "message": "未找到"}})

    def do_DELETE(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if not _authorized(self):
            _send(self, 401, {"error": {"code": "unauthorized", "message": "需要登录"}})
            return
        owner = _owner(self)
        if not owner:
            _send(self, 401, {"error": {"code": "unauthorized", "message": "需要登录"}})
            return
        parts = path.split("/")
        if len(parts) == 4 and parts[1] == "mcp" and parts[2] == "servers":
            ok = mcp_client.delete_server(owner, parts[3])
            _send(self, 200, {"ok": ok} if ok else {"error": {"code": "not_found", "message": "MCP 连接不存在"}})
            return
        if len(parts) == 4 and parts[1] == "kb" and parts[2] == "docs":
            ok = kb.delete_doc(owner, parts[3])
            _send(self, 200, {"ok": ok} if ok else {"error": {"code": "not_found", "message": "文档不存在"}})
            return
        if len(parts) == 3 and parts[1] == "history":
            ok = history.delete(owner, parts[2])
            _send(self, 200, {"ok": ok} if ok else {"error": {"code": "not_found", "message": "记录不存在"}})
            return
        _send(self, 404, {"error": {"code": "not_found", "message": "未找到"}})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if not _authorized(self):
            _send(self, 401, {"error": {"code": "unauthorized", "message": "需要登录"}})
            return
        try:
            body = _read_json(self)
        except ValueError as exc:
            _send(self, 400, {"error": {"code": "bad_request", "message": str(exc)}})
            return

        owner = _owner(self)
        if not owner:
            _send(self, 401, {"error": {"code": "unauthorized", "message": "需要登录"}})
            return

        if path == "/kb/docs":
            item = kb.add_doc(
                owner,
                category=str(body.get("category") or "product"),
                title=str(body.get("title") or ""),
                content=str(body.get("content") or ""),
                enabled=bool(body.get("enabled", True)),
                doc_id=str(body.get("id") or "").strip() or None,
            )
            _send(self, 200, {"ok": True, "doc": item})
            return
        if path == "/kb/docs/toggle":
            ok = kb.set_enabled(owner, str(body.get("id") or ""), bool(body.get("enabled")))
            _send(self, 200, {"ok": ok})
            return
        if path == "/kb/search":
            q = str(body.get("query") or "")
            customer = str(body.get("customer") or "")
            kb_hits = kb.search_chunks(owner, q, top_k=int(body.get("top_k") or 3))
            ext_hits = enterprise_bridge.search_all(q, customer=customer, top_ledger=3, top_memory=3)
            mcp_hits = mcp_client.search_mcp_servers(owner, q, max_servers=3, timeout=3.0) if q else []
            _send(self, 200, {"ok": True, "hits": kb_hits, "enterprise_hits": ext_hits + mcp_hits})
            return
        if path == "/mcp/servers":
            try:
                srv = mcp_client.save_server(
                    owner,
                    name=str(body.get("name") or ""),
                    url=str(body.get("url") or ""),
                    auth_token=str(body.get("auth_token") or ""),
                    tool_name=str(body.get("tool_name") or ""),
                    server_id=str(body.get("id") or "").strip() or None,
                    enabled=bool(body.get("enabled", True)),
                )
                _send(self, 200, {"ok": True, "server": srv})
            except ValueError as exc:
                _send(self, 400, {"error": {"code": "bad_request", "message": str(exc)}})
            return
        if path == "/mcp/servers/toggle":
            ok = mcp_client.toggle_server(owner, str(body.get("id") or ""), bool(body.get("enabled")))
            _send(self, 200, {"ok": ok})
            return
        if path == "/mcp/servers/test":
            try:
                srv = mcp_client.test_server(
                    owner,
                    str(body.get("id") or ""),
                    sample_query=str(body.get("query") or ""),
                )
                _send(self, 200, {"ok": True, "server": srv})
            except KeyError as exc:
                _send(self, 404, {"error": {"code": "not_found", "message": str(exc)}})
            return

        if path == "/session/start":
            session = sessions.create({
                "customer": str(body.get("customer") or ""),
                "industry": str(body.get("industry") or ""),
                "role": str(body.get("role") or ""),
                "goal": str(body.get("goal") or ""),
                "demo_script_id": str(body.get("demo_script_id") or ""),
                "title": str(body.get("title") or ""),
            }, owner=owner)
            payload, _, _, latency = _run_model(_brief_prompt(session, "请根据会前简报给出初始图谱。不要给追问。"))
            payload = _dedupe_questions(payload, session)
            sessions.set_payload(session["id"], payload)
            view = _view_and_save(sessions.get(session["id"], owner=owner))
            view["latency_s"] = round(latency, 3)
            _send(self, 200, view)
            return

        parts = path.split("/")
        if len(parts) == 4 and parts[1] == "session":
            sid, action = parts[2], parts[3]
            session = sessions.get(sid, owner=owner)
            if not session and action in {"resume", "snapshot"}:
                session = sessions.load_from_history(owner, sid)
            if not session:
                _send(self, 404, {"error": {"code": "not_found", "message": "会话不存在"}})
                return
            if action == "stop":
                sessions.stop(sid)
                _send(self, 200, _view_and_save(sessions.get(sid, owner=owner)))
                return
            if action == "resume":
                sessions.resume(sid)
                _send(self, 200, _view_and_save(sessions.get(sid, owner=owner)))
                return
            if action == "snapshot":
                sessions.apply_snapshot(
                    sid,
                    transcript=body.get("transcript"),
                    speaker_roles=body.get("speaker_roles"),
                    title=body.get("title"),
                    asked_questions=body.get("asked_questions"),
                )
                _send(self, 200, _view_and_save(sessions.get(sid, owner=owner)))
                return
            if action == "clear":
                # Persist the last state first so 清空 current meeting does not erase history.
                current = sessions.get(sid, owner=owner)
                if current:
                    _view_and_save(current)
                sessions.clear(sid)
                _send(self, 200, sessions.public_view(sessions.get(sid, owner=owner)))
                return
            if action == "brief":
                session = sessions.set_brief(
                    sid,
                    customer=body.get("customer"),
                    industry=body.get("industry"),
                    role=body.get("role"),
                    goal=body.get("goal"),
                    title=body.get("title"),
                )
                if not session:
                    _send(self, 404, {"error": {"code": "not_found", "message": "会话不存在"}})
                    return
                _send(self, 200, _view_and_save(session))
                return
            if action == "pin":
                card = sessions.toggle_pin_card(sid, str(body.get("card_id") or ""))
                if not card:
                    _send(self, 404, {"error": {"code": "not_found", "message": "答案卡不存在"}})
                    return
                _send(self, 200, _view_and_save(sessions.get(sid, owner=owner)))
                return
            if action == "ask-stream":
                if session["stopped"]:
                    _send(self, 409, {"error": {"code": "stopped", "message": "会话已停止"}})
                    return
                text = str(body.get("text") or "").strip()
                # 防御性剥离前端误拼进原文的角色标签（如「客户：」），
                # 否则标签字符会撑长度、触发不该有的答案卡。
                text = re.sub(r"^(客户|我|其他参会人|user|customer|other)\s*[:：]\s*", "", text)
                context = str(body.get("context") or "").strip()
                if len(context) > 2000:
                    context = context[:2000]
                speaker = str(body.get("speaker") or "customer").strip() or "customer"
                if speaker not in {"customer", "user", "other"}:
                    speaker = "customer"
                if not text:
                    _send(self, 400, {"error": {"code": "bad_request", "message": "需要文本"}})
                    return
                if len(text) > 2000:
                    text = text[:2000]
                decision = router.classify(speaker, text, force=bool(body.get("force_answer")))
                stats = sessions.bump_routing_stat(sid, decision)
                _sse_headers(self)
                t0 = time.time()
                if decision == router.IGNORE:
                    if not body.get("no_record"):
                        sessions.append_turn(sid, speaker, text, None)
                    _sse_write(self, "done", {"routed": "ignore", "routing_stats": stats})
                    return
                card_id = ""
                kb_ctx = ""
                kb_refs: list[dict] = []
                if decision == router.ANSWER_AND_UPDATE:
                    card_id = "ans_" + secrets.token_urlsafe(6)
                    kb_ctx, kb_refs = _kb_lookup(owner, text, customer=session.get("customer") or "")
                    _sse_write(self, "card_init", {
                        "card_id": card_id,
                        "question_raw": text,
                        "speaker": speaker,
                        "kb_refs": kb_refs,
                        "created_at": time.time(),
                    })
                answer_text = ""
                if decision == router.ANSWER_AND_UPDATE:
                    style_hint = str(body.get("style_hint") or "").strip()[:60]
                    instr = ""
                    if context:
                        instr += "同一批更早的发言（仅作上下文，最后这句才是客户刚说的）：\n" + context + "\n"
                    instr += "客户刚刚说：「" + text + "」。请直接给出可以马上说出口的回答，只输出回答本身。"
                    if style_hint:
                        instr += "风格要求：" + style_hint + "。"
                    base_fast = _brief_prompt(session, instr)
                    fast_prompt = base_fast + "\n\n" + kb_ctx if kb_ctx else base_fast

                    def _delta(chunk: str) -> None:
                        if not _sse_write(self, "delta", {"card_id": card_id, "text": chunk}):
                            raise _ClientGone()

                    try:
                        result = model.stream_complete(
                            fast_prompt,
                            on_delta=_delta,
                            system=model.FAST_SYSTEM_PROMPT,
                        )
                        answer_text = (result.get("content") or "").strip()
                    except _ClientGone:
                        return
                    except model.ModelError as exc:
                        _sse_write(self, "note", {"level": "warn", "message": "流式回答失败，改用完整分析：" + exc.message})
                    if not answer_text:
                        payload0, _, _err0, _ = _run_model(fast_prompt)
                        answer_text = ((payload0.get("answer") or {}).get("answer") or "").strip()
                        if answer_text:
                            _sse_write(self, "delta", {"card_id": card_id, "text": answer_text})
                    if not answer_text:
                        _sse_write(self, "error", {"message": "模型未能生成回答"})
                        _sse_write(self, "done", {})
                        return
                if not body.get("no_record"):
                    sessions.append_turn(sid, speaker, text, None)
                fut = _slow_executor.submit(
                    _slow_workspace,
                    sid, owner,
                    _brief_prompt(session, (("同批更早的发言：\n" + context + "\n") if context else "") + f"{speaker}: {text}"),
                    text, answer_text, card_id,
                )
                if answer_text:
                    ans_card = {
                        "id": card_id,
                        "created_at": time.time(),
                        "utterance_id": str(body.get("utterance_id") or "")[:64],
                        "topic": "",
                        "question": "",
                        "question_raw": text[:300],
                        "answer": answer_text,
                        "alternatives": [],
                        "topic_points": [],
                        "needs_lookup": False,
                        "lookup_reason": "",
                        "lookup_query": "",
                        "verified_note": "",
                        "sources": [],
                        "kb_refs": kb_refs,
                        "search_status": "idle",
                        "pinned": False,
                    }
                    sessions.add_answer_card(sid, ans_card)
                    _sse_write(self, "answer_done", {"card_id": card_id, "answer": answer_text, "kb_refs": kb_refs})
                try:
                    slow = fut.result(timeout=90)
                except Exception:
                    slow = {"payload": None, "card_patch": {}, "verified_note": "", "sources": [], "search_status": "error", "error": {"code": "slow_error", "message": "工作区分析失败"}}
                payload = slow.get("payload")
                if payload:
                    if not answer_text:
                        payload = _replay_latest_answer(payload, sessions.get(sid, owner=owner) or {})
                        sessions.set_payload(sid, payload)
                    _sse_write(self, "workspace_ready", {
                        "card_id": card_id,
                        "card_patch": slow.get("card_patch") or {},
                        "payload": {k: payload.get(k) for k in (
                            "keywords", "nodes", "edges", "next_questions",
                            "topic_points", "objections", "commitments", "signals",
                            "model_status", "error",
                        )},
                    })
                if slow.get("verified_note"):
                    _sse_write(self, "sources_ready", {
                        "card_id": card_id,
                        "verified_note": slow["verified_note"],
                        "sources": slow["sources"],
                        "search_status": slow["search_status"],
                    })
                view = _view_and_save(sessions.get(sid, owner=owner)) if sessions.get(sid, owner=owner) else {}
                _sse_write(self, "done", {
                    "routed": decision.lower(),
                    "latency_s": round(time.time() - t0, 3),
                    "turn_count": view.get("turn_count"),
                    "answer_cards": view.get("answer_cards") or [],
                    "routing_stats": view.get("routing_stats") or stats,
                })
                return
            if action == "recap":
                fresh = sessions.get(sid, owner=owner)
                if not fresh:
                    _send(self, 404, {"error": {"code": "not_found", "message": "会话不存在"}})
                    return
                turns = fresh.get("turns") or []
                transcript = fresh.get("transcript") or []
                who_map = {"user": "我", "customer": "客户", "other": "其他参会人"}
                lines = []
                for seg in transcript[-200:]:
                    who = who_map.get(str(seg.get("speaker") or ""), "客户")
                    lines.append(f"{who}：{str(seg.get('text') or '').strip()}")
                if not lines:
                    for t in turns:
                        who = who_map.get(t.get("speaker") or "", "客户")
                        lines.append(f"{who}：{str(t.get('text') or '').strip()}")
                if not lines:
                    _send(self, 400, {"error": {"code": "empty", "message": "还没有可复盘的内容"}})
                    return
                prompt_parts = [
                    f"客户：{fresh.get('customer') or '未提供'}",
                    f"行业：{fresh.get('industry') or '未提供'}",
                    f"本次会议目标：{fresh.get('brief_goal') or '未提供'}",
                ]
                if fresh.get("rolling_summary"):
                    prompt_parts.append("阶段摘要：" + fresh["rolling_summary"])
                prompt_parts.append("完整转写：\n" + "\n".join(lines))
                try:
                    recap = model.recap_complete("\n".join(prompt_parts))
                except model.ModelError as exc:
                    _send(self, 502, {"error": {"code": exc.code, "message": exc.message}})
                    return
                sessions.set_recap(sid, recap)
                _send(self, 200, _view_and_save(sessions.get(sid, owner=owner)))
                return
            if action == "turn":
                if session["stopped"]:
                    _send(self, 409, {"error": {"code": "stopped", "message": "会话已停止"}})
                    return
                text = str(body.get("text") or "").strip()
                # 防御性剥离前端误拼进原文的角色标签（如「客户：」），
                # 否则标签字符会撑长度、触发不该有的答案卡。
                text = re.sub(r"^(客户|我|其他参会人|user|customer|other)\s*[:：]\s*", "", text)
                context = str(body.get("context") or "").strip()
                if len(context) > 2000:
                    context = context[:2000]
                speaker = str(body.get("speaker") or "customer").strip() or "customer"
                if speaker not in {"customer", "user", "other"}:
                    speaker = "customer"
                if not text:
                    _send(self, 400, {"error": {"code": "bad_request", "message": "需要文本"}})
                    return
                if len(text) > 2000:
                    text = text[:2000]
                decision = router.classify(
                    speaker, text, force=bool(body.get("force_answer")),
                )
                if decision == router.IGNORE:
                    # Back-channel chatter: keep it in context, never touch the
                    # answer card or spend a model call.
                    sessions.append_turn(sid, speaker, text, None)
                    view = _view_and_save(sessions.get(sid, owner=owner))
                    view["routed"] = "ignore"
                    _send(self, 200, view)
                    return
                payload, _, _, latency = _run_model(_brief_prompt(session, f"{speaker}: {text}"))
                payload = _dedupe_questions(payload, session)
                payload = _augment_with_search(payload)
                sessions.append_turn(sid, speaker, text, payload)
                if decision == router.ANSWER_AND_UPDATE and (payload.get("answer") or {}).get("answer"):
                    ans = payload["answer"]
                    card = {
                        "id": "",
                        "created_at": time.time(),
                        "utterance_id": str(body.get("utterance_id") or "")[:64],
                        "topic": ans.get("topic") or "",
                        "question": (ans.get("detected_question") or "").strip(),
                        "question_raw": text[:300],
                        "answer": ans.get("answer") or "",
                        "alternatives": ans.get("alternatives") or [],
                        "topic_points": payload.get("topic_points") or [],
                        "needs_lookup": bool(ans.get("needs_lookup")),
                        "lookup_reason": ans.get("lookup_reason") or "",
                        "lookup_query": ans.get("lookup_query") or "",
                        "verified_note": "",
                        "sources": payload.get("case_cards") or [],
                        "search_status": payload.get("search_status") or "idle",
                        "pinned": False,
                    }
                    sessions.add_answer_card(sid, card)
                else:
                    # Keep the on-screen answer stable: replay the latest card
                    # instead of the (usually empty) archive-turn answer.
                    kept = sessions.latest_answer_fields(sessions.get(sid, owner=owner))
                    if kept:
                        payload["answer"] = {
                            "detected_question": kept.get("question") or "",
                            "answer": kept.get("answer") or "",
                            "alternatives": kept.get("alternatives") or [],
                            "topic": kept.get("topic") or "",
                            "needs_lookup": bool(kept.get("needs_lookup")),
                            "lookup_reason": kept.get("lookup_reason") or "",
                            "lookup_query": kept.get("lookup_query") or "",
                        }
                sessions.set_payload(sid, payload)
                view = _view_and_save(sessions.get(sid, owner=owner))
                view["latency_s"] = round(latency, 3)
                view["routed"] = decision.lower()
                _send(self, 200, view)
                return
        _send(self, 404, {"error": {"code": "not_found", "message": "未找到"}})


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"live-assist listening on {HOST}:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
