"""Per-user MCP (Model Context Protocol) Knowledge Base Connector for Live Assist.

Supports standard MCP Streamable HTTP / JSON-RPC 2.0 servers:
  - initialize (JSON & SSE responses, Mcp-Session-Id header)
  - tools/list (auto-discovers search/query/knowledge tools)
  - tools/call (maps query to tool's inputSchema parameter with strict 2.5s timeout)

All server configurations are strictly isolated per owner under DATA_DIR/mcp/.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import ipaddress
import json
import os
import secrets
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DATA_DIR = Path(os.environ.get("DATA_DIR", "/opt/live-assist/data"))
MCP_DIR = DATA_DIR / "mcp"
PROTOCOL_VERSION = "2024-11-05"
SEARCH_TOOL_HINTS = ("search", "query", "retrieve", "lookup", "find", "knowledge", "kb", "doc", "memory", "rag", "ask")
QUERY_PARAM_CANDIDATES = ("query", "q", "keyword", "keywords", "search", "text", "question", "prompt", "input", "term")


def _owner_file(owner: str) -> Path:
    MCP_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(owner.encode("utf-8")).hexdigest()[:24]
    return MCP_DIR / f"{digest}.json"


def _load_raw(owner: str) -> list[dict]:
    p = _owner_file(owner)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_raw(owner: str, items: list[dict]) -> None:
    p = _owner_file(owner)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(p)


def _validate_url(url: str) -> str:
    u = (url or "").strip()
    parsed = urlparse(u)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("MCP 地址必须是以 http:// 或 https:// 开头的完整 URL")
    host = parsed.hostname.lower()
    # Block link-local / cloud metadata endpoints (169.254.x.x)
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        for _, _, _, _, sockaddr in infos:
            ip = ipaddress.ip_address(sockaddr[0])
            if ip.is_link_local or ip.is_multicast:
                raise ValueError("不允许连接链路本地或元数据地址")
    except ValueError:
        raise
    except Exception:
        pass
    return u


def _mask_token(tok: str) -> str:
    t = (tok or "").strip()
    if not t:
        return ""
    if len(t) <= 8:
        return "••••"
    return t[:4] + "••••" + t[-4:]


def _public_server(s: dict) -> dict:
    return {
        "id": s.get("id", ""),
        "name": s.get("name", ""),
        "url": s.get("url", ""),
        "has_auth": bool(s.get("auth_token")),
        "auth_masked": _mask_token(s.get("auth_token", "")),
        "tool_name": s.get("tool_name", ""),
        "enabled": bool(s.get("enabled", True)),
        "tools": s.get("tools") or [],
        "last_status": s.get("last_status", ""),
        "last_error": s.get("last_error", ""),
        "last_latency_ms": s.get("last_latency_ms"),
        "updated_at": s.get("updated_at", 0),
    }


def list_servers(owner: str) -> list[dict]:
    return [_public_server(s) for s in _load_raw(owner)]


def _parse_rpc_body(raw: bytes, content_type: str) -> dict:
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return {}
    if "text/event-stream" in (content_type or "").lower() or text.startswith("event:") or text.startswith("data:"):
        last_obj: dict = {}
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload and payload != "[DONE]":
                    try:
                        obj = json.loads(payload)
                        if isinstance(obj, dict):
                            last_obj = obj
                    except Exception:
                        pass
        return last_obj
    return json.loads(text)


def _rpc_post(url: str, payload: dict, *, auth_token: str = "", custom_headers: dict | None = None, session_id: str = "", timeout: float = 3.0) -> tuple[dict, str]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": "LiveAssist-MCP/1.0",
    }
    if isinstance(custom_headers, dict):
        for k, v in custom_headers.items():
            if k and v:
                headers[str(k)] = str(v)
    tok = (auth_token or "").strip()
    if tok and "Authorization" not in headers and "authorization" not in headers:
        headers["Authorization"] = tok if tok.lower().startswith(("bearer ", "basic ", "token ")) else f"Bearer {tok}"
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        new_sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id") or session_id
        ct = resp.headers.get("Content-Type") or ""
        raw = resp.read(512 * 1024)
        return _parse_rpc_body(raw, ct), new_sid


def _handshake_and_list(url: str, auth_token: str = "", custom_headers: dict | None = None, timeout: float = 4.0) -> tuple[str, list[dict]]:
    init_req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "live-assist", "version": "1.0"},
        },
    }
    init_resp, sid = _rpc_post(url, init_req, auth_token=auth_token, custom_headers=custom_headers, timeout=timeout)
    if "error" in init_resp:
        err = init_resp["error"]
        raise RuntimeError(err.get("message") if isinstance(err, dict) else str(err))

    # Best-effort initialized notification
    try:
        _rpc_post(url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, auth_token=auth_token, custom_headers=custom_headers, session_id=sid, timeout=1.5)
    except Exception:
        pass

    tools_resp, sid = _rpc_post(
        url,
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        auth_token=auth_token,
        custom_headers=custom_headers,
        session_id=sid,
        timeout=timeout,
    )
    if "error" in tools_resp:
        err = tools_resp["error"]
        raise RuntimeError(err.get("message") if isinstance(err, dict) else str(err))
    raw_tools = ((tools_resp.get("result") or {}).get("tools")) or []
    tools = []
    for t in raw_tools[:40]:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        schema = t.get("inputSchema") or {}
        props = list((schema.get("properties") or {}).keys()) if isinstance(schema, dict) else []
        tools.append({
            "name": str(t["name"]),
            "description": str(t.get("description") or "")[:140],
            "params": props[:12],
        })
    return sid, tools


def _pick_tool(server: dict) -> dict | None:
    tools = server.get("tools") or []
    preferred = (server.get("tool_name") or "").strip()
    if preferred:
        for t in tools:
            if t.get("name") == preferred:
                return t
        return {"name": preferred, "params": ["query"]}
    for t in tools:
        low = (t.get("name", "") + " " + t.get("description", "")).lower()
        if any(h in low for h in SEARCH_TOOL_HINTS):
            return t
    return tools[0] if tools else None


def _build_args(tool: dict, query: str) -> dict:
    params = tool.get("params") or []
    for cand in QUERY_PARAM_CANDIDATES:
        if cand in params:
            return {cand: query}
    if params:
        return {params[0]: query}
    return {"query": query}


def _extract_mcp_text(result: Any) -> str:
    if not isinstance(result, dict):
        return str(result or "")[:600]
    content = result.get("content")
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text" and item.get("text"):
                    parts.append(str(item["text"]).strip())
                elif item.get("resource") and isinstance(item["resource"], dict) and item["resource"].get("text"):
                    parts.append(str(item["resource"]["text"]).strip())
        if parts:
            return "\n".join(parts)
    if result.get("text"):
        return str(result["text"]).strip()
    return json.dumps(result, ensure_ascii=False)[:600]


def save_server(
    owner: str,
    *,
    name: str,
    url: str,
    auth_token: str = "",
    custom_headers: dict | None = None,
    tool_name: str = "",
    server_id: str | None = None,
    enabled: bool = True,
) -> dict:
    clean_url = _validate_url(url)
    clean_name = (name or "").strip()[:48] or (urlparse(clean_url).hostname or "MCP 知识源")
    clean_headers = {str(k).strip()[:64]: str(v).strip()[:400] for k, v in (custom_headers or {}).items() if k and v} if isinstance(custom_headers, dict) else {}
    items = _load_raw(owner)
    existing = next((s for s in items if server_id and s.get("id") == server_id), None)
    if existing:
        existing["name"] = clean_name
        existing["url"] = clean_url
        if auth_token:
            existing["auth_token"] = auth_token.strip()
        if clean_headers:
            existing["headers"] = clean_headers
        existing["tool_name"] = (tool_name or "").strip()[:80]
        existing["enabled"] = bool(enabled)
        existing["updated_at"] = int(time.time())
        target = existing
    else:
        if len(items) >= 12:
            raise ValueError("最多支持配置 12 个 MCP 知识源")
        target = {
            "id": "mcp_" + secrets.token_hex(6),
            "name": clean_name,
            "url": clean_url,
            "auth_token": (auth_token or "").strip(),
            "headers": clean_headers,
            "tool_name": (tool_name or "").strip()[:80],
            "enabled": bool(enabled),
            "tools": [],
            "last_status": "pending",
            "last_error": "",
            "last_latency_ms": None,
            "updated_at": int(time.time()),
        }
        items.append(target)

    # Attempt immediate lightweight discovery so user gets instant feedback
    t0 = time.time()
    try:
        _, tools = _handshake_and_list(target["url"], target.get("auth_token", ""), custom_headers=target.get("headers"), timeout=4.0)
        target["tools"] = tools
        target["last_status"] = "ok"
        target["last_error"] = ""
        target["last_latency_ms"] = int((time.time() - t0) * 1000)
    except Exception as exc:
        target["last_status"] = "error"
        target["last_error"] = str(exc)[:180]
        target["last_latency_ms"] = int((time.time() - t0) * 1000)

    _save_raw(owner, items)
    return _public_server(target)


def test_server(owner: str, server_id: str, sample_query: str = "") -> dict:
    items = _load_raw(owner)
    target = next((s for s in items if s.get("id") == server_id), None)
    if not target:
        raise KeyError("未找到该 MCP 连接")
    t0 = time.time()
    sample_output = ""
    try:
        sid, tools = _handshake_and_list(target["url"], target.get("auth_token", ""), custom_headers=target.get("headers"), timeout=4.5)
        target["tools"] = tools
        if sample_query:
            tool = _pick_tool(target)
            if tool:
                call_resp, _ = _rpc_post(
                    target["url"],
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": tool["name"], "arguments": _build_args(tool, sample_query)},
                    },
                    auth_token=target.get("auth_token", ""),
                    custom_headers=target.get("headers"),
                    session_id=sid,
                    timeout=4.0,
                )
                sample_output = _extract_mcp_text(call_resp.get("result"))[:400]
        target["last_status"] = "ok"
        target["last_error"] = ""
    except Exception as exc:
        target["last_status"] = "error"
        target["last_error"] = str(exc)[:180]
    target["last_latency_ms"] = int((time.time() - t0) * 1000)
    target["updated_at"] = int(time.time())
    _save_raw(owner, items)
    out = _public_server(target)
    if sample_output:
        out["sample_output"] = sample_output
    return out


def toggle_server(owner: str, server_id: str, enabled: bool) -> bool:
    items = _load_raw(owner)
    for s in items:
        if s.get("id") == server_id:
            s["enabled"] = bool(enabled)
            s["updated_at"] = int(time.time())
            _save_raw(owner, items)
            return True
    return False


def delete_server(owner: str, server_id: str) -> bool:
    items = _load_raw(owner)
    kept = [s for s in items if s.get("id") != server_id]
    if len(kept) == len(items):
        return False
    _save_raw(owner, kept)
    return True


def _query_one(server: dict, query: str, timeout: float = 2.5) -> dict | None:
    tool = _pick_tool(server)
    if not tool:
        return None
    try:
        sid, _ = _handshake_and_list(server["url"], server.get("auth_token", ""), custom_headers=server.get("headers"), timeout=min(1.5, timeout))
        call_resp, _ = _rpc_post(
            server["url"],
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": tool["name"], "arguments": _build_args(tool, query)},
            },
            auth_token=server.get("auth_token", ""),
            custom_headers=server.get("headers"),
            session_id=sid,
            timeout=timeout,
        )
        if "error" in call_resp:
            return None
        text = _extract_mcp_text(call_resp.get("result")).strip()
        if not text or len(text) < 4:
            return None
        return {
            "source_type": "mcp",
            "category": "MCP",
            "title": f"{server.get('name', 'MCP')} · {tool['name']}",
            "snippet": text[:360],
        }
    except Exception:
        return None


def search_mcp_servers(owner: str, query: str, *, max_servers: int = 3, timeout: float = 2.5) -> list[dict]:
    q = (query or "").strip()
    if not q:
        return []
    enabled = [s for s in _load_raw(owner) if s.get("enabled") and s.get("url")][:max_servers]
    if not enabled:
        return []
    hits: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(enabled)) as pool:
        futs = [pool.submit(_query_one, s, q, timeout) for s in enabled]
        done, _ = concurrent.futures.wait(futs, timeout=timeout + 0.6)
        for f in done:
            try:
                res = f.result()
                if res:
                    hits.append(res)
            except Exception:
                pass
    return hits
