#!/usr/bin/env python3
"""Isolated speech service: HTTP health + authenticated PCM WebSocket.

Binds 127.0.0.1 only. Transcripts are not written to logs.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import secrets
import struct
import sys
import time
import traceback
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import platform_auth
import voiceprints
from engine import SAMPLE_RATE, SpeechEngine

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8813"))
# Real team usage: several people may run meetings at once, meetings run long,
# and demo/discussion pauses must not kill the mic. All env-tunable.
MAX_SESSIONS = int(os.environ.get("MAX_SESSIONS", "8"))
MAX_AUDIO_S = float(os.environ.get("MAX_AUDIO_S", "7200"))
IDLE_TIMEOUT_S = float(os.environ.get("IDLE_TIMEOUT_S", "600"))

ENGINE: SpeechEngine | None = None
SESSIONS = 0
SESSIONS_LOCK = asyncio.Lock()
STARTED_AT = time.time()
HOTWORDS_PATH = Path(os.environ.get("HOTWORDS_FILE", "/opt/live-assist-speech/hotwords.txt"))
HOTWORD_MAX = 200
HOTWORD_MAX_LEN = 40


def _read_hotwords() -> list[str]:
    try:
        raw = HOTWORDS_PATH.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for w in raw:
        w = w.strip()
        if w and w not in seen:
            seen.add(w)
            out.append(w)
    return out


def _write_hotwords(words: list[str]) -> None:
    HOTWORDS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = HOTWORDS_PATH.with_suffix(".tmp")
    tmp.write_text("\n".join(words) + "\n", encoding="utf-8")
    os.replace(tmp, HOTWORDS_PATH)


def _auth_http(headers: dict[str, str], query: dict[str, list[str]]) -> bool:
    return bool(
        _token_ok(_extract_token(headers, query))
        or platform_auth.platform_cookie_ok(headers.get("cookie"))
    )


async def _read_full_body(reader: asyncio.StreamReader, headers: dict[str, str], rest: bytes) -> bytes:
    """_read_http only captures body bytes that arrived in the header chunk."""
    try:
        clen = int(headers.get("content-length", "0") or 0)
    except ValueError:
        clen = 0
    if clen and len(rest) < clen:
        chunks = [rest]
        remaining = clen - len(rest)
        while remaining > 0:
            chunk = await asyncio.wait_for(reader.read(min(65536, remaining)), timeout=15)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    return rest


def _expected_token() -> str:
    return os.environ.get("ACCESS_TOKEN") or ""


def _token_ok(token: str | None) -> bool:
    expected = _expected_token()
    if not expected or len(expected) < 8 or not token:
        return False
    return hmac.compare_digest(token.encode(), expected.encode())


def _extract_token(headers: dict[str, str], query: dict[str, list[str]]) -> str | None:
    auth = headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    if headers.get("x-access-token"):
        return headers["x-access-token"].strip()
    if os.environ.get("ALLOW_QUERY_TOKEN") == "1" and query.get("token"):
        return (query["token"][0] or "").strip()
    return None


def health_body() -> dict:
    info = ENGINE.info if ENGINE else None
    return {
        "ok": bool(info and info.ready),
        "service": "live-assist-speech",
        "bind": f"{HOST}:{PORT}",
        "ready": bool(info and info.ready),
        "auth_required_for_stream": True,
        "sample_rate": SAMPLE_RATE,
        "encoding": "pcm_s16le",
        "models": {
            "asr": None if not info else info.asr_name or None,
            "rescore": None if not info else getattr(info, "rescore_name", None),
            "embedding": None if not info else info.embedding_name or None,
            "vad": None if not info else info.vad_name,
            "punct": None if not info else info.punct_name,
            "hotwords": 0 if not info else info.hotwords,
        },
        "punct_infer_s_total": round(ENGINE.punct_infer_s, 3) if ENGINE else 0.0,
        "error": None if not info else info.error,
        "uptime_s": int(time.time() - STARTED_AT),
        "active_sessions": SESSIONS,
        "max_sessions": MAX_SESSIONS,
        "notes": [
            "speaker IDs are anonymous (spk_n); voices are not enrolled",
            "overlapping speech is not separated",
            "Unknown is returned when a segment is too short or uncertain",
        ],
    }


def _http_response(code: int, reason: str, body: bytes, content_type: str, extra: list[tuple[str, str]] | None = None) -> bytes:
    headers = [
        f"HTTP/1.1 {code} {reason}",
        f"Content-Type: {content_type}",
        f"Content-Length: {len(body)}",
        "Cache-Control: no-store",
        "X-Robots-Tag: noindex, nofollow",
        "Connection: close",
    ]
    for k, v in extra or []:
        headers.append(f"{k}: {v}")
    headers.append("")
    headers.append("")
    return ("\r\n".join(headers[:-1]) + "\r\n").encode() + body


GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_accept(key: str) -> str:
    digest = hashlib.sha1((key + GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _ws_frame(opcode: int, payload: bytes) -> bytes:
    header = bytes([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        header += bytes([n])
    elif n < 65536:
        header += bytes([126]) + struct.pack("!H", n)
    else:
        header += bytes([127]) + struct.pack("!Q", n)
    return header + payload


class WebSocket:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self.closed = False

    async def recv(self) -> tuple[int, bytes] | None:
        try:
            hdr = await self.reader.readexactly(2)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            self.closed = True
            return None
        opcode = hdr[0] & 0x0F
        masked = (hdr[1] & 0x80) != 0
        length = hdr[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", await self.reader.readexactly(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", await self.reader.readexactly(8))[0]
        if length > 512_000:
            await self.close(1009, "chunk too large")
            return None
        mask = await self.reader.readexactly(4) if masked else b""
        payload = await self.reader.readexactly(length) if length else b""
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        if opcode == 0x8:
            self.closed = True
            try:
                await self.close(1000)
            except Exception:
                pass
            return None
        if opcode == 0x9:
            await self.send_raw(0xA, payload)
            return await self.recv()
        if opcode == 0xA:
            return await self.recv()
        return opcode, payload

    async def send_json(self, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode()
        await self.send_raw(0x1, data)

    async def send_raw(self, opcode: int, payload: bytes) -> None:
        if self.closed:
            return
        self.writer.write(_ws_frame(opcode, payload))
        await self.writer.drain()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self.closed:
            return
        payload = struct.pack("!H", code) + reason.encode()[:120]
        try:
            self.writer.write(_ws_frame(0x8, payload))
            await self.writer.drain()
        except Exception:
            pass
        self.closed = True
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass


async def _read_http(reader: asyncio.StreamReader, limit: int = 64_000) -> tuple[str, str, dict[str, str], bytes]:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = await asyncio.wait_for(reader.read(4096), timeout=15)
        if not chunk:
            break
        buf += chunk
        if len(buf) > limit:
            raise ValueError("request too large")
    head, _, rest = buf.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1", errors="replace").split("\r\n")
    if not lines or " " not in lines[0]:
        raise ValueError("bad request")
    method, path, *_ = lines[0].split(" ")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return method.upper(), path, headers, rest


async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    peer = writer.get_extra_info("peername")
    try:
        method, path, headers, _rest = await _read_http(reader)
    except Exception:
        try:
            writer.write(_http_response(400, "Bad Request", b'{"error":"bad request"}', "application/json"))
            await writer.drain()
        finally:
            writer.close()
        return

    parsed = urlparse(path)
    route = parsed.path.rstrip("/") or "/"
    # Never print query strings (may contain a token).
    print(f"http {method} {route} from {peer[0] if peer else '?'}", flush=True)

    if method in ("GET", "HEAD") and route in ("/", "/health"):
        body = json.dumps(health_body(), ensure_ascii=False).encode()
        writer.write(_http_response(200, "OK", body, "application/json; charset=utf-8"))
        await writer.drain()
        writer.close()
        return

    if method == "GET" and route == "/hotwords":
        if not _auth_http(headers, parse_qs(parsed.query)):
            writer.write(_http_response(403, "Forbidden", b'{"error":"not authorized"}', "application/json"))
            await writer.drain()
            writer.close()
            return
        words = _read_hotwords()
        body = json.dumps({"ok": True, "words": words, "count": len(words), "note": "改动保存后，重启 live-assist-speech 服务生效"}, ensure_ascii=False).encode()
        writer.write(_http_response(200, "OK", body, "application/json; charset=utf-8"))
        await writer.drain()
        writer.close()
        return

    if method == "POST" and route == "/hotwords":
        if not _auth_http(headers, parse_qs(parsed.query)):
            writer.write(_http_response(403, "Forbidden", b'{"error":"not authorized"}', "application/json"))
            await writer.drain()
            writer.close()
            return
        try:
            raw = await _read_full_body(reader, headers, _rest)
            data = json.loads(raw.decode("utf-8"))
            words_in = data.get("words") if isinstance(data, dict) else data
            if not isinstance(words_in, list):
                raise ValueError("words must be a list")
            words = []
            for w in words_in[:HOTWORD_MAX]:
                if not isinstance(w, str):
                    continue
                w = w.strip()
                if w and len(w) <= HOTWORD_MAX_LEN and w not in words:
                    words.append(w)
            _write_hotwords(words)
            body = json.dumps({"ok": True, "count": len(words), "note": "已保存；重启 live-assist-speech 后生效"}, ensure_ascii=False).encode()
            writer.write(_http_response(200, "OK", body, "application/json; charset=utf-8"))
        except Exception as exc:  # noqa: BLE001 — reject bad payloads, keep service up
            body = json.dumps({"ok": False, "error": f"bad request: {exc}"}, ensure_ascii=False).encode()
            writer.write(_http_response(400, "Bad Request", body, "application/json; charset=utf-8"))
        await writer.drain()
        writer.close()
        return

    if route == "/voiceprints" or route.startswith("/voiceprints/"):
        q_params = parse_qs(parsed.query)
        if not _auth_http(headers, q_params):
            writer.write(_http_response(403, "Forbidden", b'{"error":"not authorized"}', "application/json"))
            await writer.drain()
            writer.close()
            return
        tok_ok = _token_ok(_extract_token(headers, q_params))
        owner = platform_auth.owner_key(cookie=headers.get("cookie"), token_ok=tok_ok)
        if not owner:
            writer.write(_http_response(401, "Unauthorized", b'{"error":"login required"}', "application/json"))
            await writer.drain()
            writer.close()
            return
        model_tag = ENGINE.info.embedding_name if (ENGINE and ENGINE.info) else ""
        if method == "GET" and route == "/voiceprints":
            items = voiceprints.list_profiles(owner, model_tag=model_tag)
            recent = voiceprints.list_recent_speakers(owner, model_tag=model_tag)
            body = json.dumps({"ok": True, "items": items, "recent": recent, "model": model_tag}, ensure_ascii=False).encode()
            writer.write(_http_response(200, "OK", body, "application/json; charset=utf-8"))
        elif method == "POST" and route == "/voiceprints/promote":
            try:
                raw = await _read_full_body(reader, headers, _rest)
                data = json.loads(raw.decode("utf-8"))
                saved = voiceprints.promote_recent_speaker(
                    owner,
                    str(data.get("id") or ""),
                    name=str(data.get("name") or ""),
                    role=str(data.get("role") or "client"),
                    shared=bool(data.get("shared", False)),
                    model_tag=model_tag,
                )
                body = json.dumps({"ok": bool(saved), "profile": saved}, ensure_ascii=False).encode()
                writer.write(_http_response(200 if saved else 404, "OK" if saved else "Not Found", body, "application/json; charset=utf-8"))
            except Exception as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                writer.write(_http_response(400, "Bad Request", body, "application/json; charset=utf-8"))
        elif method == "POST" and route == "/voiceprints/rename":
            try:
                raw = await _read_full_body(reader, headers, _rest)
                data = json.loads(raw.decode("utf-8"))
                updated = voiceprints.rename_profile(
                    owner,
                    str(data.get("id") or ""),
                    name=data.get("name"),
                    role=data.get("role"),
                )
                body = json.dumps({"ok": bool(updated), "profile": updated}, ensure_ascii=False).encode()
                writer.write(_http_response(200 if updated else 404, "OK" if updated else "Not Found", body, "application/json; charset=utf-8"))
            except Exception as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                writer.write(_http_response(400, "Bad Request", body, "application/json; charset=utf-8"))
        elif method == "DELETE" and route.startswith("/voiceprints/recent/"):
            rid = route.split("/", 3)[3]
            ok = voiceprints.dismiss_recent_speaker(owner, rid)
            body = json.dumps({"ok": ok}, ensure_ascii=False).encode()
            writer.write(_http_response(200 if ok else 404, "OK" if ok else "Not Found", body, "application/json; charset=utf-8"))
        elif method == "DELETE" and route.startswith("/voiceprints/"):
            pid = route.split("/", 2)[2]
            ok = voiceprints.delete_profile(owner, pid)
            body = json.dumps({"ok": ok}, ensure_ascii=False).encode()
            writer.write(_http_response(200 if ok else 404, "OK" if ok else "Not Found", body, "application/json; charset=utf-8"))
        else:
            writer.write(_http_response(405, "Method Not Allowed", b'{"error":"method not allowed"}', "application/json"))
        await writer.drain()
        writer.close()
        return

    if method == "GET" and route == "/ws":
        if not platform_auth.origin_ok(headers.get("origin")):
            writer.write(_http_response(403, "Forbidden", b'{"error":"origin not allowed"}', "application/json"))
            await writer.drain()
            writer.close()
            return
        if headers.get("upgrade", "").lower() != "websocket":
            writer.write(_http_response(426, "Upgrade Required", b'{"error":"websocket required"}', "application/json"))
            await writer.drain()
            writer.close()
            return
        key = headers.get("sec-websocket-key", "")
        if not key:
            writer.write(_http_response(400, "Bad Request", b'{"error":"missing websocket key"}', "application/json"))
            await writer.drain()
            writer.close()
            return
        extra = [
            ("Upgrade", "websocket"),
            ("Connection", "Upgrade"),
            ("Sec-WebSocket-Accept", _ws_accept(key)),
        ]
        # Switching Protocols has empty body and Connection: Upgrade
        resp = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            + "\r\n".join(f"{k}: {v}" for k, v in extra)
            + "\r\n\r\n"
        )
        writer.write(resp.encode())
        await writer.drain()
        ws = WebSocket(reader, writer)
        await handle_ws(ws, headers, parse_qs(parsed.query))
        return

    writer.write(_http_response(404, "Not Found", b'{"error":"not found"}', "application/json"))
    await writer.drain()
    writer.close()


async def handle_ws(ws: WebSocket, headers: dict[str, str], query: dict[str, list[str]]) -> None:
    global SESSIONS
    token = _extract_token(headers, query)
    authed = _token_ok(token) or platform_auth.platform_cookie_ok(headers.get("cookie"))
    session = None
    t_conn = time.perf_counter()
    first_text_ms = None
    first_label_ms = None

    if not authed:
        # Allow a first JSON auth frame within 5 seconds (browser cannot set WS headers).
        try:
            msg = await asyncio.wait_for(ws.recv(), timeout=5)
        except (asyncio.TimeoutError, Exception):
            await ws.send_json({"type": "error", "code": "unauthorized", "message": "auth required"})
            await ws.close(1008, "unauthorized")
            return
        if not msg or msg[0] != 0x1:
            await ws.send_json({"type": "error", "code": "unauthorized", "message": "auth required"})
            await ws.close(1008, "unauthorized")
            return
        try:
            data = json.loads(msg[1].decode())
        except Exception:
            data = {}
        if not isinstance(data, dict) or data.get("type") != "auth" or not _token_ok(str(data.get("token") or "")):
            await ws.send_json({"type": "error", "code": "unauthorized", "message": "auth required"})
            await ws.close(1008, "unauthorized")
            return
        authed = True

    if not ENGINE or not ENGINE.info.ready:
        await ws.send_json({"type": "error", "code": "not_ready", "message": (ENGINE.info.error if ENGINE else "engine missing")})
        await ws.close(1013, "not ready")
        return

    async with SESSIONS_LOCK:
        if SESSIONS >= MAX_SESSIONS:
            await ws.send_json({"type": "error", "code": "busy", "message": "too many concurrent speech sessions"})
            await ws.close(1013, "busy")
            return
        SESSIONS += 1

    try:
        owner = platform_auth.owner_key(cookie=headers.get("cookie"), token_ok=_token_ok(token))
        session = ENGINE.create_session(owner=owner)
        vp_list = voiceprints.list_profiles(owner or "", model_tag=ENGINE.info.embedding_name) if owner else []
        await ws.send_json(
            {
                "type": "ready",
                "sample_rate": SAMPLE_RATE,
                "encoding": "pcm_s16le",
                "models": health_body()["models"],
                "voiceprints": vp_list,
                "me_enrolled": any(p.get("is_me") for p in vp_list),
                "limitation": "overlapping voices are not separated",
            }
        )
        while not ws.closed:
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=IDLE_TIMEOUT_S)
            except asyncio.TimeoutError:
                await ws.send_json({"type": "error", "code": "idle", "message": "idle timeout"})
                break
            if not msg:
                break
            opcode, payload = msg
            events = []
            if opcode == 0x2:
                # CPU inference must not block the event loop: with concurrent
                # sessions a synchronous call here stalls every other WebSocket.
                events = await asyncio.to_thread(session.accept_pcm16, payload)
            elif opcode == 0x1:
                try:
                    data = json.loads(payload.decode())
                except json.JSONDecodeError:
                    await ws.send_json({"type": "error", "code": "bad_json", "message": "invalid json"})
                    continue
                if not isinstance(data, dict):
                    continue
                typ = data.get("type")
                if typ in ("stop", "flush", "end"):
                    events = await asyncio.to_thread(session.flush, str(typ))
                    for ev in events:
                        _stamp_latency(ev, t_conn)
                        if ev.get("type") == "interim" and first_text_ms is None and ev.get("text"):
                            first_text_ms = ev.get("latency_ms")
                        if ev.get("type") == "final" and first_label_ms is None:
                            first_label_ms = ev.get("latency_ms")
                        await ws.send_json(ev)
                    stats = session.end_stats()
                    stats["time_to_first_text_ms"] = first_text_ms
                    stats["time_to_first_label_ms"] = first_label_ms
                    await ws.send_json(stats)
                    if typ == "stop":
                        break
                    continue
                if typ == "config":
                    # Only 16 kHz pcm_s16le is accepted in this milestone.
                    sr = int(data.get("sample_rate") or SAMPLE_RATE)
                    enc = str(data.get("encoding") or "pcm_s16le")
                    track = str(data.get("track") or "mixed")
                    if sr != SAMPLE_RATE or enc != "pcm_s16le":
                        await ws.send_json(
                            {
                                "type": "error",
                                "code": "unsupported_format",
                                "message": f"only {SAMPLE_RATE} Hz pcm_s16le is supported",
                            }
                        )
                    else:
                        session.set_track(track)
                        await ws.send_json({"type": "config_ok", "sample_rate": SAMPLE_RATE, "encoding": enc, "track": session.track})
                    continue
                if typ == "enroll_commit":
                    result = await asyncio.to_thread(
                        session.enroll_commit,
                        str(data.get("name") or "我"),
                        str(data.get("role") or "me"),
                        bool(data.get("shared", False)),
                    )
                    await ws.send_json(result)
                    continue
                if typ in ("enroll_start", "enroll_cancel"):
                    fn = {
                        "enroll_start": session.enroll_start,
                        "enroll_cancel": session.enroll_cancel,
                    }[typ]
                    result = await asyncio.to_thread(fn)
                    await ws.send_json(result)
                    continue
                if typ == "save_speaker":
                    res = await asyncio.to_thread(
                        session.save_speaker,
                        str(data.get("speaker_id") or ""),
                        str(data.get("name") or ""),
                        str(data.get("role") or "client"),
                        bool(data.get("shared", False)),
                    )
                    await ws.send_json(res)
                    continue
                if typ == "auth":
                    continue
                await ws.send_json({"type": "error", "code": "unknown_type", "message": "unsupported message"})
                continue
            else:
                continue

            if session.audio_s > MAX_AUDIO_S:
                events.extend(session.flush(reason="limit"))
                events.append({"type": "error", "code": "limit", "message": "max audio duration reached"})

            for ev in events:
                _stamp_latency(ev, t_conn)
                if ev.get("type") == "interim" and first_text_ms is None and ev.get("text"):
                    first_text_ms = ev.get("latency_ms")
                if ev.get("type") == "final" and ev.get("speaker_id") and first_label_ms is None:
                    first_label_ms = ev.get("latency_ms")
                await ws.send_json(ev)
            if session.audio_s > MAX_AUDIO_S:
                break
    except Exception as exc:  # noqa: BLE001
        print(f"session error: {type(exc).__name__}", flush=True)
        traceback.print_exc()
        try:
            await ws.send_json({"type": "error", "code": "internal", "message": "session failed"})
        except Exception:
            pass
    finally:
        if session is not None:
            session.close()
        async with SESSIONS_LOCK:
            SESSIONS = max(0, SESSIONS - 1)
        await ws.close()


def _stamp_latency(ev: dict, t_conn: float) -> None:
    ev["latency_ms"] = int((time.perf_counter() - t_conn) * 1000)


async def main() -> None:
    global ENGINE
    print(f"loading models on {HOST}:{PORT}", flush=True)
    ENGINE = SpeechEngine()
    if not ENGINE.info.ready:
        print(f"engine not ready: {ENGINE.info.error}", flush=True)
        # Still serve /health so probes can see the error; WS will refuse.
    else:
        print(f"engine ready asr={ENGINE.info.asr_name} emb={ENGINE.info.embedding_name}", flush=True)
    server = await asyncio.start_server(handle_client, HOST, PORT)
    socks = ", ".join(str(s.getsockname()) for s in server.sockets or [])
    print(f"listening {socks}", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    # Refuse to start if token missing — fail closed.
    if len(_expected_token()) < 8:
        print("ACCESS_TOKEN missing or too short; refusing to start", file=sys.stderr)
        sys.exit(2)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
