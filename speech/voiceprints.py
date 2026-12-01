"""Persistent, per-account isolated Voiceprint Store with optional Team Colleague sharing.

Stores only L2-normalized 192-d float embeddings (never raw audio).
Supports:
  - Strict per-user isolation under DATA_DIR/voiceprints/users/<owner_hash>.json (mode 0600)
  - Optional shared team colleague pool under DATA_DIR/voiceprints/team_colleagues.json
  - Margin-checked cosine matching + online EMA centroid adaptation
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from pathlib import Path

import numpy as np

from cluster import cosine

DATA_DIR = Path(os.environ.get("SPEECH_DATA_DIR", "/opt/live-assist-speech/data"))
VP_ROOT = DATA_DIR / "voiceprints"
USERS_DIR = VP_ROOT / "users"
TEAM_FILE = VP_ROOT / "team_colleagues.json"

# Tuned for ERes2NetV2 192-dim in real meeting rooms:
# - Higher threshold (0.64, and 0.72 for short <1.8s clips) prevents false snaps
#   to another person in the same room/mic.
# - Strict EMA (score >= 0.78, lr 0.04, anchor drift guard >= 0.80) prevents a
#   profile from ever drifting into a "room-average black hole" centroid.
MATCH_THRESHOLD = float(os.environ.get("VP_MATCH_THRESHOLD", "0.64"))
SHORT_MATCH_THRESHOLD = float(os.environ.get("VP_SHORT_MATCH_THRESHOLD", "0.72"))
MATCH_MARGIN = float(os.environ.get("VP_MATCH_MARGIN", "0.08"))
EMA_MIN_SCORE = float(os.environ.get("VP_EMA_MIN_SCORE", "0.78"))
EMA_ALPHA = float(os.environ.get("VP_EMA_ALPHA", "0.04"))
EMA_MAX_SAMPLES = int(os.environ.get("VP_EMA_MAX_SAMPLES", "20"))
EMA_ANCHOR_MIN_SIM = float(os.environ.get("VP_EMA_ANCHOR_MIN_SIM", "0.80"))

_lock = threading.Lock()


def _user_file(owner: str) -> Path:
    USERS_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(owner.encode("utf-8")).hexdigest()[:24]
    return USERS_DIR / f"{digest}.json"


def _read_list(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _write_list(path: Path, items: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(path)


def _normalize(vec: np.ndarray | list[float]) -> np.ndarray | None:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    if arr.size == 0 or norm <= 1e-8:
        return None
    return arr / norm


def _public_view(p: dict, *, scope: str) -> dict:
    return {
        "id": str(p.get("id") or ""),
        "name": str(p.get("name") or ""),
        "role": str(p.get("role") or "client"),
        "samples": int(p.get("samples") or 1),
        "model": str(p.get("model") or ""),
        "shared": scope == "team",
        "is_me": str(p.get("id") or "") == "vp_me",
        "updated_at": float(p.get("updated_at") or 0),
    }


def list_profiles(owner: str, *, model_tag: str = "") -> list[dict]:
    if not owner:
        return []
    with _lock:
        personal = _read_list(_user_file(owner))
        team = _read_list(TEAM_FILE)
    out = []
    seen = set()
    for p in personal:
        if model_tag and p.get("model") and p.get("model") != model_tag:
            continue
        pid = str(p.get("id") or "")
        if pid and pid not in seen:
            seen.add(pid)
            out.append(_public_view(p, scope="personal"))
    for p in team:
        if model_tag and p.get("model") and p.get("model") != model_tag:
            continue
        pid = str(p.get("id") or "")
        if pid and pid not in seen:
            seen.add(pid)
            out.append(_public_view(p, scope="team"))
    return out


def load_for_session(owner: str | None, *, model_tag: str) -> list[dict]:
    """Load compatible L2-normalized profiles for real-time matching."""
    if not owner:
        return []
    with _lock:
        personal = _read_list(_user_file(owner))
        team = _read_list(TEAM_FILE)
    loaded = []
    seen = set()
    for scope, raw_list in (("personal", personal), ("team", team)):
        for p in raw_list:
            if p.get("model") != model_tag:
                continue
            pid = str(p.get("id") or "")
            if not pid or pid in seen:
                continue
            vec = _normalize(p.get("embedding") or [])
            if vec is None:
                continue
            seen.add(pid)
            loaded.append({
                "id": pid,
                "name": str(p.get("name") or ""),
                "role": str(p.get("role") or "client"),
                "samples": int(p.get("samples") or 1),
                "model": model_tag,
                "scope": scope,
                "vec": vec,
            })
    return loaded


def match_profile(
    profiles: list[dict],
    emb: np.ndarray,
    *,
    duration_s: float = 3.0,
) -> tuple[dict | None, float]:
    """Cosine match with duration-aware threshold and margin check."""
    if not profiles:
        return None, 0.0
    vec = _normalize(emb)
    if vec is None:
        return None, 0.0
    eff_thresh = SHORT_MATCH_THRESHOLD if duration_s < 1.8 else MATCH_THRESHOLD
    scored = []
    for p in profiles:
        if p["vec"].shape != vec.shape:
            continue
        scored.append((cosine(vec, p["vec"]), p))
    if not scored:
        return None, 0.0
    scored.sort(key=lambda x: x[0], reverse=True)
    best_score, best_p = scored[0]
    second_score = scored[1][0] if len(scored) > 1 else -1.0
    if best_score < eff_thresh:
        return None, best_score
    if len(scored) > 1 and (best_score - second_score) < MATCH_MARGIN and best_score < 0.78:
        return None, best_score
    return best_p, float(best_score)


def upsert_profile(
    owner: str,
    *,
    name: str,
    role: str,
    embedding: np.ndarray,
    model_tag: str,
    profile_id: str | None = None,
    shared: bool = False,
) -> dict:
    if not owner:
        raise ValueError("需要登录才能保存声纹")
    vec = _normalize(embedding)
    if vec is None:
        raise ValueError("无效的声纹向量")
    clean_name = (name or "").strip()[:24] or ("我" if role == "me" else "联系人")
    clean_role = "me" if role == "me" else "client"
    use_team = bool(shared and profile_id != "vp_me")
    target_file = TEAM_FILE if use_team else _user_file(owner)

    with _lock:
        items = _read_list(target_file)
        existing = None
        if profile_id:
            existing = next((p for p in items if p.get("id") == profile_id), None)
        if existing is None and clean_name and profile_id != "vp_me":
            existing = next((p for p in items if p.get("name") == clean_name and p.get("model") == model_tag), None)

        now = time.time()
        if existing is not None:
            old_vec = _normalize(existing.get("embedding") or [])
            if old_vec is not None and old_vec.shape == vec.shape and existing.get("model") == model_tag:
                fused = _normalize(old_vec * 0.72 + vec * 0.28)
                vec = fused if fused is not None else vec
                existing["samples"] = min(50, int(existing.get("samples") or 1) + 1)
            else:
                existing["samples"] = 1
            existing["name"] = clean_name
            existing["role"] = clean_role
            existing["model"] = model_tag
            existing["embedding"] = [round(float(x), 6) for x in vec.tolist()]
            existing["updated_at"] = now
            saved = existing
        else:
            if len(items) >= 40:
                raise ValueError("声纹库已达上限（40 人），请先清理不再使用的声纹")
            saved = {
                "id": profile_id or ("vp_" + secrets.token_hex(5)),
                "name": clean_name,
                "role": clean_role,
                "model": model_tag,
                "samples": 1,
                "embedding": [round(float(x), 6) for x in vec.tolist()],
                "updated_at": now,
            }
            items.append(saved)
        _write_list(target_file, items)
    return _public_view(saved, scope="team" if use_team else "personal")


def ema_adapt(owner: str | None, profile: dict, emb: np.ndarray) -> None:
    """Slow, anchor-guarded EMA centroid adaptation to prevent black-hole drift."""
    if not owner or not profile:
        return
    vec = _normalize(emb)
    if vec is None:
        return
    target_file = TEAM_FILE if profile.get("scope") == "team" else _user_file(owner)
    pid = profile.get("id")
    with _lock:
        items = _read_list(target_file)
        for p in items:
            if p.get("id") == pid and p.get("model") == profile.get("model"):
                cur_samples = int(p.get("samples") or 1)
                if cur_samples >= EMA_MAX_SAMPLES:
                    break
                old_vec = _normalize(p.get("embedding") or [])
                if old_vec is not None and old_vec.shape == vec.shape:
                    anchor_vec = _normalize(p.get("anchor_embedding") or p.get("embedding") or [])
                    if "anchor_embedding" not in p:
                        p["anchor_embedding"] = p.get("embedding")
                    fused = _normalize(old_vec * (1.0 - EMA_ALPHA) + vec * EMA_ALPHA)
                    if fused is not None:
                        if anchor_vec is not None and float(np.dot(fused, anchor_vec)) < EMA_ANCHOR_MIN_SIM:
                            break
                        p["embedding"] = [round(float(x), 6) for x in fused.tolist()]
                        p["samples"] = cur_samples + 1
                        p["updated_at"] = time.time()
                        profile["vec"] = fused
                        _write_list(target_file, items)
                break


def delete_profile(owner: str, pid: str) -> bool:
    if not owner or not pid:
        return False
    deleted = False
    with _lock:
        for path in (_user_file(owner), TEAM_FILE):
            items = _read_list(path)
            kept = [p for p in items if p.get("id") != pid]
            if len(kept) != len(items):
                _write_list(path, kept)
                deleted = True
    return deleted


def rename_profile(owner: str, pid: str, *, name: str | None = None, role: str | None = None) -> dict | None:
    if not owner or not pid:
        return None
    with _lock:
        for scope, path in (("personal", _user_file(owner)), ("team", TEAM_FILE)):
            items = _read_list(path)
            for p in items:
                if p.get("id") == pid:
                    if name and name.strip():
                        p["name"] = name.strip()[:24]
                    if role in ("me", "client"):
                        p["role"] = role
                    p["updated_at"] = time.time()
                    _write_list(path, items)
                    return _public_view(p, scope=scope)
    return None


# ---- Recent unidentified session speakers (retroactive enrollment) ---------

MAX_RECENT_SPEAKERS = 24
RECENT_MERGE_SIM = 0.72


def _recent_file(owner: str) -> Path:
    USERS_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(owner.encode("utf-8")).hexdigest()[:24]
    return USERS_DIR / f"{digest}_recent.json"


def _recent_public(item: dict) -> dict:
    return {
        "id": item.get("id"),
        "speaker_id": item.get("speaker_id") or "",
        "sample_text": item.get("sample_text") or "",
        "samples": int(item.get("samples") or 1),
        "updated_at": item.get("updated_at") or 0,
    }


def record_recent_speaker(
    owner: str,
    *,
    recent_id: str,
    speaker_id: str,
    embedding,
    sample_text: str = "",
    samples: int = 1,
    model_tag: str = "",
) -> None:
    if not owner or not recent_id:
        return
    vec = _normalize(embedding)
    if vec is None:
        return
    quote = (sample_text or "").strip().replace("\n", " ")[:48]
    now = time.time()
    path = _recent_file(owner)
    with _lock:
        items = _read_list(path)
        target = None
        for it in items:
            if it.get("id") == recent_id:
                target = it
                break
        if target is None:
            # Merge with an existing recent speaker if same voice (cosine >= 0.72)
            best_sim = 0.0
            for it in items:
                if model_tag and it.get("model") and it.get("model") != model_tag:
                    continue
                v2 = _normalize(it.get("embedding") or [])
                if v2 is not None and v2.shape == vec.shape:
                    sim = float(np.dot(vec, v2))
                    if sim >= RECENT_MERGE_SIM and sim > best_sim:
                        best_sim = sim
                        target = it
        if target is not None:
            old_v = _normalize(target.get("embedding") or [])
            if old_v is not None and old_v.shape == vec.shape:
                fused = _normalize(old_v * 0.65 + vec * 0.35)
                if fused is not None:
                    vec = fused
            target["embedding"] = [round(float(x), 6) for x in vec.tolist()]
            target["samples"] = max(int(target.get("samples") or 1), int(samples or 1))
            if quote and (len(quote) >= len(target.get("sample_text") or "") or len(target.get("sample_text") or "") < 8):
                target["sample_text"] = quote
            target["updated_at"] = now
            target["model"] = model_tag or target.get("model") or ""
        else:
            items.append({
                "id": recent_id,
                "speaker_id": speaker_id,
                "sample_text": quote,
                "samples": max(1, int(samples or 1)),
                "model": model_tag,
                "embedding": [round(float(x), 6) for x in vec.tolist()],
                "updated_at": now,
            })
        items.sort(key=lambda x: x.get("updated_at") or 0, reverse=True)
        items = items[:MAX_RECENT_SPEAKERS]
        _write_list(path, items)


def list_recent_speakers(owner: str, *, model_tag: str = "") -> list[dict]:
    if not owner:
        return []
    profiles = load_for_session(owner, model_tag=model_tag)
    with _lock:
        items = _read_list(_recent_file(owner))
    out: list[dict] = []
    for it in items:
        if model_tag and it.get("model") and it.get("model") != model_tag:
            continue
        vec = _normalize(it.get("embedding") or [])
        if vec is None:
            continue
        # Hide if this voice already matches a registered voiceprint
        matched, _score = match_profile(profiles, vec)
        if matched is not None:
            continue
        out.append(_recent_public(it))
    out.sort(key=lambda x: x.get("updated_at") or 0, reverse=True)
    return out


def dismiss_recent_speaker(owner: str, recent_id: str) -> bool:
    if not owner or not recent_id:
        return False
    path = _recent_file(owner)
    with _lock:
        items = _read_list(path)
        kept = [it for it in items if it.get("id") != recent_id]
        if len(kept) != len(items):
            _write_list(path, kept)
            return True
    return False


def promote_recent_speaker(
    owner: str,
    recent_id: str,
    *,
    name: str,
    role: str = "client",
    shared: bool = False,
    model_tag: str = "",
) -> dict | None:
    if not owner or not recent_id:
        return None
    path = _recent_file(owner)
    found = None
    with _lock:
        items = _read_list(path)
        for it in items:
            if it.get("id") == recent_id:
                found = it
                break
    if not found:
        return None
    vec = _normalize(found.get("embedding") or [])
    if vec is None:
        return None
    clean_name = (name or "").strip()[:24]
    if not clean_name:
        raise ValueError("姓名不能为空")
    pid = "vp_me" if (role == "me" and clean_name == "我") else None
    saved = upsert_profile(
        owner,
        name=clean_name,
        role=role,
        embedding=vec,
        model_tag=model_tag or found.get("model") or "",
        profile_id=pid,
        shared=shared if pid != "vp_me" else False,
    )
    # Remove promoted item (and any near-duplicate recent entries)
    with _lock:
        items = _read_list(path)
        kept = []
        for it in items:
            if it.get("id") == recent_id:
                continue
            v2 = _normalize(it.get("embedding") or [])
            if v2 is not None and v2.shape == vec.shape and float(np.dot(vec, v2)) >= RECENT_MERGE_SIM:
                continue
            kept.append(it)
        if len(kept) != len(items):
            _write_list(path, kept)
    return saved
