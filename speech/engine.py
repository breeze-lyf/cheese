#!/usr/bin/env python3
"""CPU-only sherpa-onnx streaming ASR (zh-en bilingual when present) + CAM++ embeddings."""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from cluster import UNKNOWN, SpeakerCluster, cosine
import voiceprints

SAMPLE_RATE = 16000
MIN_EMBED_SECONDS = 0.6
RMS_SILENCE = 0.012
# Trailing silence before a final. Tuned for low-latency live meetings while
# avoiding choppy mid-sentence splits. Env-tunable for field tuning.
TRAIL_SILENCE_S = float(os.environ.get("TRAIL_SILENCE_S", "0.58"))
# Tiny fragments (short audio AND few chars) wait a slightly longer pause so a
# brief "好的" merges with the sentence around it instead of standing alone.
MIN_UTT_S = float(os.environ.get("MIN_UTT_S", "0.7"))
TINY_HOLD_FACTOR = float(os.environ.get("TINY_HOLD_FACTOR", "1.35"))
# Smart clause split for long continuous speech: never bottle up 15+ seconds
# waiting for a long silence pause.
MAX_UTT_SOFT_S = float(os.environ.get("MAX_UTT_SOFT_S", "7.0"))
MAX_UTT_HARD_S = float(os.environ.get("MAX_UTT_HARD_S", "10.5"))
# Pre-meeting voiceprint: "lock me" enrollment. When an utterance embedding is
# this close to the enrolled "me" voice, it is labelled spk_me outright.
ME_MATCH_THRESHOLD = float(os.environ.get("ME_MATCH_THRESHOLD", "0.55"))
ENROLL_MIN_S = float(os.environ.get("ENROLL_MIN_S", "1.5"))


def _models_root() -> Path:
    return Path(os.environ.get("SPEECH_MODELS", "/opt/live-assist-speech/models"))


def discover_asr(root: Path) -> dict[str, Path]:
    forced = os.environ.get("ASR_MODEL_DIR", "").strip()
    if forced:
        d = Path(forced)
        if not d.is_dir():
            raise FileNotFoundError(f"ASR_MODEL_DIR not found: {d}")
    else:
        bilingual = sorted(p for p in root.glob("sherpa-onnx-streaming-zipformer-bilingual-zh-en*") if p.is_dir())
        zh = sorted(p for p in root.glob("sherpa-onnx-streaming-zipformer-zh-int8*") if p.is_dir())
        if bilingual:
            d = bilingual[-1]
        elif zh:
            d = zh[-1]
        else:
            raise FileNotFoundError(f"ASR model directory not found under {root}")
    def pick(*pats: str) -> Path:
        for pat in pats:
            found = sorted(d.glob(pat))
            if found:
                return found[0]
        raise FileNotFoundError(f"no file matching {pats} in {d}")
    tokens = d / "tokens.txt"
    if not tokens.exists():
        raise FileNotFoundError(f"tokens.txt missing in {d}")
    return {
        "dir": d,
        "tokens": tokens,
        "encoder": pick("encoder*.int8.onnx", "encoder*.onnx"),
        "decoder": pick("decoder*.onnx", "decoder*.int8.onnx"),
        "joiner": pick("joiner*.int8.onnx", "joiner*.onnx"),
        "bpe": d / "bpe.model" if (d / "bpe.model").exists() else None,
        "bpe_vocab": d / "bpe.vocab" if (d / "bpe.vocab").exists() else None,
    }


def discover_campplus(root: Path) -> Path:
    """Prefer 3D-Speaker ERes2NetV2 (stronger far-field & short-utterance accuracy), fallback to CAM++."""
    forced = os.environ.get("SPK_MODEL_PATH", "").strip()
    if forced and Path(forced).exists():
        return Path(forced)
    for name in (
        "3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx",
        "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
    ):
        p = root / name
        if p.exists():
            return p
    raise FileNotFoundError(f"Speaker embedding model missing under {root}")


def discover_sense_voice(root: Path) -> dict[str, Path] | None:
    """Locate optional SenseVoiceSmall offline model for 2nd-pass rescoring."""
    if os.environ.get("RESCORE_ENABLED", "1") == "0":
        return None
    forced = os.environ.get("RESCORE_MODEL_DIR", "").strip()
    if forced:
        cands = [Path(forced)] if Path(forced).is_dir() else []
    else:
        cands = sorted(p for p in root.glob("sherpa-onnx-sense-voice*") if p.is_dir())
    if not cands:
        return None
    d = cands[-1]
    tokens = d / "tokens.txt"
    if not tokens.exists():
        return None
    prefer_fp32 = os.environ.get("RESCORE_FP32", "0") == "1"
    order = ("model.onnx", "model.int8.onnx") if prefer_fp32 else ("model.int8.onnx", "model.onnx")
    model_path = None
    for name in order:
        p = d / name
        if p.exists():
            model_path = p
            break
    if not model_path:
        return None
    return {"dir": d, "model": model_path, "tokens": tokens}


@dataclass
class EngineInfo:
    ready: bool
    asr_name: str
    embedding_name: str
    vad_name: str | None
    error: str | None = None
    license_notes: list[str] = field(default_factory=list)
    punct_name: str | None = None
    hotwords: int = 0
    rescore_name: str | None = None


class SpeechEngine:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.info = EngineInfo(False, "", "", None, "not loaded")
        self._recognizer = None
        self._extractor = None
        self._punct = None
        self._punct_lock = threading.Lock()
        self.punct_infer_s = 0.0
        self._rescorer = None
        self._rescore_lock = threading.Lock()
        self.rescore_infer_s = 0.0
        self._load()

    def _load(self) -> None:
        import sherpa_onnx

        root = _models_root()
        try:
            asr = discover_asr(root)
            camp = discover_campplus(root)
        except FileNotFoundError as exc:
            self.info = EngineInfo(False, "", "", None, str(exc))
            return

        threads = int(os.environ.get("ASR_NUM_THREADS", "2"))
        spk_threads = int(os.environ.get("SPK_NUM_THREADS", "1"))
        licenses = []
        for name in ("LICENSE", "LICENSE.txt", "README.md"):
            p = asr["dir"] / name
            if p.exists():
                licenses.append(f"asr:{name}")
        # Contextual biasing: sherpa honours hotwords_file only under
        # modified_beam_search, so the decoding method switches only when a
        # non-empty hotword list exists (keeps greedy rtf when unused).
        hotwords_file = os.environ.get(
            "HOTWORDS_FILE", str(_models_root().parent / "hotwords.txt")
        )
        hotwords = ""
        if os.environ.get("HOTWORDS_ENABLED", "1") != "0":
            try:
                lines = [
                    ln.strip()
                    for ln in Path(hotwords_file).read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                hotwords = "\n".join(lines[:200])
            except OSError:
                hotwords = ""
        try:
            asr_kwargs: dict = dict(
                tokens=str(asr["tokens"]),
                encoder=str(asr["encoder"]),
                decoder=str(asr["decoder"]),
                joiner=str(asr["joiner"]),
                num_threads=max(1, min(threads, 6)),
                sample_rate=SAMPLE_RATE,
                feature_dim=80,
                enable_endpoint_detection=True,
                rule1_min_trailing_silence=1.2,
                rule2_min_trailing_silence=1.0,
                rule3_min_utterance_length=20.0,
                decoding_method="greedy_search",
                modeling_unit="cjkchar+bpe" if asr.get("bpe_vocab") else "cjkchar",
                bpe_vocab=str(asr["bpe_vocab"]) if asr.get("bpe_vocab") else "",
                provider="cpu",
            )
            if hotwords:
                asr_kwargs["decoding_method"] = "modified_beam_search"
                asr_kwargs["hotwords_file"] = hotwords_file
                asr_kwargs["hotwords_score"] = float(os.environ.get("HOTWORDS_SCORE", "2.0"))
            self._recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(**asr_kwargs)
            cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(camp),
                num_threads=max(1, min(spk_threads, 2)),
                provider="cpu",
                debug=False,
            )
            self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        except Exception as exc:  # noqa: BLE001 — startup must stay honest
            self.info = EngineInfo(False, asr["dir"].name, camp.name, None, f"load failed: {exc}")
            self._recognizer = None
            self._extractor = None
            return

        # Optional Silero VAD: replaces the fixed RMS gate for in-speech
        # detection so noisy rooms don't freeze segmentation. Degrades to RMS.
        self._vad_config = None
        vad_path = root / "silero_vad.onnx"
        if vad_path.exists() and os.environ.get("VAD_ENABLED", "1") != "0":
            try:
                vcfg = sherpa_onnx.VadModelConfig()
                vcfg.sample_rate = SAMPLE_RATE
                vcfg.silero_vad.model = str(vad_path)
                vcfg.silero_vad.threshold = float(os.environ.get("VAD_THRESHOLD", "0.5"))
                vcfg.silero_vad.min_silence_duration = 0.25
                vcfg.silero_vad.min_speech_duration = 0.15
                vcfg.silero_vad.window_size = 512
                if vcfg.validate():
                    self._vad_config = vcfg
            except Exception:
                self._vad_config = None

        # Optional punctuation restore (ct-transformer): finalized utterances
        # are re-punctuated outside the recognizer lock; any fault degrades
        # silently to raw ASR text so streaming never depends on it.
        self._punct = None
        punct_name = None
        p_model = root / "punct" / "model.onnx"
        if not p_model.exists():
            cands = sorted(root.glob("sherpa-onnx-punct*/model.onnx"))
            p_model = cands[0] if cands else None
        if p_model and os.environ.get("PUNCT_ENABLED", "1") != "0":
            try:
                pcfg = sherpa_onnx.OfflinePunctuationConfig(
                    model=sherpa_onnx.OfflinePunctuationModelConfig(
                        ct_transformer=str(p_model), num_threads=1, provider="cpu", debug=False,
                    )
                )
                self._punct = sherpa_onnx.OfflinePunctuation(pcfg)
                punct_name = p_model.parent.name
            except Exception:
                self._punct = None
                punct_name = None

        # Optional 2nd-pass offline SenseVoiceSmall rescorer: runs once per
        # finalized utterance outside the streaming lock (~150-250ms on CPU),
        # delivering dramatically better zh-en bilingual accuracy, ITN & punctuation.
        self._rescorer = None
        rescore_name = None
        sv = discover_sense_voice(root)
        if sv is not None:
            try:
                rescore_threads = int(os.environ.get("RESCORE_NUM_THREADS", "6"))
                self._rescorer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                    model=str(sv["model"]),
                    tokens=str(sv["tokens"]),
                    num_threads=max(1, min(rescore_threads, 8)),
                    use_itn=True,
                    language=os.environ.get("RESCORE_LANGUAGE", "auto"),
                    provider="cpu",
                    debug=False,
                )
                rescore_name = f"{sv['dir'].name}/{sv['model'].name}"
            except Exception:
                self._rescorer = None
                rescore_name = None

        self.info = EngineInfo(
            ready=True,
            asr_name=asr["dir"].name,
            embedding_name=camp.name,
            vad_name="silero_vad" if self._vad_config else None,
            error=None,
            license_notes=licenses,
            punct_name=punct_name,
            hotwords=len(hotwords.splitlines()) if hotwords else 0,
            rescore_name=rescore_name,
        )

    def rescore(self, samples: np.ndarray) -> str | None:
        """2nd-pass offline SenseVoiceSmall rescoring on a finalized utterance."""
        rec = self._rescorer
        if rec is None or samples is None or samples.size < int(0.35 * SAMPLE_RATE):
            return None
        # Cap to last 30s to keep latency bounded
        if samples.size > 30 * SAMPLE_RATE:
            samples = samples[-30 * SAMPLE_RATE :]
        # Trim long leading/trailing silence while keeping 250ms context margins
        absv = np.abs(samples)
        mask = absv >= (RMS_SILENCE * 0.6)
        if np.any(mask):
            idx = np.where(mask)[0]
            pad = int(0.25 * SAMPLE_RATE)
            samples = samples[max(0, int(idx[0]) - pad) : min(samples.size, int(idx[-1]) + pad)]
        if samples.size < int(0.3 * SAMPLE_RATE):
            return None
        try:
            t0 = time.perf_counter()
            with self._rescore_lock:
                stream = rec.create_stream()
                stream.accept_waveform(SAMPLE_RATE, samples.astype(np.float32))
                rec.decode_stream(stream)
                out = (stream.result.text or "").strip()
            self.rescore_infer_s += time.perf_counter() - t0
            return out or None
        except Exception:
            return None

    def punctuate(self, text: str) -> str | None:
        """Best-effort punctuation restore. None = caller keeps raw ASR text."""
        p = self._punct
        if p is None or not text or len(text) > 1200:
            return None
        try:
            t0 = time.perf_counter()
            with self._punct_lock:
                out = (p.add_punctuation(text) or "").strip()
            self.punct_infer_s += time.perf_counter() - t0
            return out or None
        except Exception:
            return None

    def create_vad(self):
        """One independent VAD stream per meeting session; None = RMS fallback."""
        if not self._vad_config:
            return None
        import sherpa_onnx
        try:
            return sherpa_onnx.VoiceActivityDetector(
                self._vad_config, buffer_size_in_seconds=60
            )
        except Exception:
            return None

    def create_session(self, owner: str | None = None) -> "StreamSession":
        if not self.info.ready or self._recognizer is None or self._extractor is None:
            raise RuntimeError(self.info.error or "engine not ready")
        return StreamSession(self, owner=owner)


class StreamSession:
    def __init__(self, engine: SpeechEngine, owner: str | None = None) -> None:
        self.engine = engine
        self.owner = owner
        self._model_tag = engine.info.embedding_name
        self._rec = engine._recognizer
        self._ext = engine._extractor
        with engine._lock:
            self._stream = self._rec.create_stream()
        threshold = float(os.environ.get("CLUSTER_THRESHOLD", "0.45"))
        self.cluster = SpeakerCluster(threshold=threshold)
        self.utt_seq = 0
        self.audio_samples = 0
        self.infer_s = 0.0
        self._utt_buf = np.zeros((0,), dtype=np.float32)
        self._utt_started_samples = 0
        self._last_text = ""
        self._trail_silent = 0.0
        self._in_speech = False
        self.closed = False
        # Voiceprint enrollment & persistent per-account voiceprint library.
        self._enroll_active = False
        self._enroll_buf: list[np.ndarray] = []
        self._enroll_samples = 0
        self.me_embedding: np.ndarray | None = None
        self._vp_profiles: list[dict] = voiceprints.load_for_session(owner, model_tag=self._model_tag)
        me_prof = next((p for p in self._vp_profiles if p["id"] == "vp_me"), None)
        if me_prof is not None:
            self.me_embedding = me_prof["vec"]
        self._session_tag = uuid.uuid4().hex[:8]
        self._recent_quotes: dict[str, str] = {}
        self.track = "mixed"  # "mixed" (offline), "mic" (online self), "system" (online remote)
        self._vad = engine.create_vad()

    def set_track(self, track: str) -> None:
        if track in ("mixed", "mic", "system"):
            self.track = track

    def reload_voiceprints(self) -> list[dict]:
        self._vp_profiles = voiceprints.load_for_session(self.owner, model_tag=self._model_tag)
        me_prof = next((p for p in self._vp_profiles if p["id"] == "vp_me"), None)
        self.me_embedding = me_prof["vec"] if me_prof is not None else None
        return voiceprints.list_profiles(self.owner or "", model_tag=self._model_tag)

    def save_speaker(self, speaker_id: str, name: str, role: str = "client", shared: bool = False) -> dict:
        """Persist a clustered meeting speaker's multi-utterance centroid into the voiceprint library."""
        if not self.owner:
            return {"type": "speaker_save_fail", "message": "需要登录后才能保存声纹"}
        vec = None
        lookup_sid = ("spk_" + speaker_id[4:]) if speaker_id.startswith("rmt_") else speaker_id
        for sid, centroid, _n in self.cluster.centroids:
            if sid == speaker_id or sid == lookup_sid:
                vec = centroid
                break
        if vec is None:
            for p in self._vp_profiles:
                if p["id"] == speaker_id or (speaker_id == "spk_me" and p["id"] == "vp_me"):
                    vec = p["vec"]
                    break
        if vec is None:
            return {"type": "speaker_save_fail", "message": "未找到该说话人的有效声纹（请等对方说完至少一句再记住）"}
        try:
            pid = "vp_me" if (role == "me" and (name or "").strip() == "我") else None
            saved = voiceprints.upsert_profile(
                self.owner,
                name=name,
                role=role,
                embedding=vec,
                model_tag=self._model_tag,
                profile_id=pid,
                shared=shared if pid != "vp_me" else False,
            )
            self.reload_voiceprints()
            voiceprints.dismiss_recent_speaker(self.owner, f"rec_{self._session_tag}_{speaker_id}")
            return {"type": "speaker_saved", "speaker_id": speaker_id, "profile": saved}
        except Exception as exc:
            return {"type": "speaker_save_fail", "message": str(exc)}

    # ---- voiceprint enrollment -------------------------------------------
    def enroll_start(self) -> dict:
        self._enroll_active = True
        self._enroll_buf = []
        self._enroll_samples = 0
        return {"type": "enroll_started", "min_seconds": ENROLL_MIN_S}

    def enroll_cancel(self) -> dict:
        self._enroll_active = False
        self._enroll_buf = []
        self._enroll_samples = 0
        return {"type": "enroll_cancelled"}

    def enroll_commit(self, name: str = "我", role: str = "me", shared: bool = False) -> dict:
        self._enroll_active = False
        if self._enroll_samples < ENROLL_MIN_S * SAMPLE_RATE:
            self._enroll_buf = []
            self._enroll_samples = 0
            return {"type": "enroll_fail", "message": "注册音频太短，请说满 3 秒再松开"}
        audio = np.concatenate(self._enroll_buf)
        self._enroll_buf = []
        self._enroll_samples = 0
        emb = self._embed(audio)
        if emb is None:
            return {"type": "enroll_fail", "message": "没能从注册音频里提取声纹，请靠近麦克风重试"}
        clean_name = (name or "我").strip()[:24] or "我"
        clean_role = "me" if role == "me" else "client"
        is_self = (clean_role == "me" and clean_name == "我")
        if is_self:
            self.me_embedding = emb
        saved = None
        if self.owner:
            try:
                saved = voiceprints.upsert_profile(
                    self.owner,
                    name=clean_name,
                    role=clean_role,
                    embedding=emb,
                    model_tag=self._model_tag,
                    profile_id="vp_me" if is_self else None,
                    shared=bool(shared) if not is_self else False,
                )
                self.reload_voiceprints()
            except Exception:
                saved = None
        return {"type": "enroll_ok", "threshold": ME_MATCH_THRESHOLD, "persisted": bool(saved), "profile": saved}

    @property
    def audio_s(self) -> float:
        return self.audio_samples / SAMPLE_RATE

    def accept_pcm16(self, raw: bytes) -> list[dict]:
        if self.closed or not raw:
            return []
        if len(raw) % 2:
            raw = raw[:-1]
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        return self.accept_samples(samples)

    def accept_samples(self, samples: np.ndarray) -> list[dict]:
        if self.closed or samples.size == 0:
            return []
        samples = np.asarray(samples, dtype=np.float32).reshape(-1)
        events: list[dict] = []
        t0 = time.perf_counter()
        with self.engine._lock:
            self._stream.accept_waveform(SAMPLE_RATE, samples)
            while self._rec.is_ready(self._stream):
                self._rec.decode_stream(self._stream)
            text = (self._rec.get_result(self._stream) or "").strip()
            is_ep = bool(self._rec.is_endpoint(self._stream))
        self.infer_s += time.perf_counter() - t0

        rms = float(np.sqrt(np.mean(np.square(samples)))) if samples.size else 0.0
        # Silero VAD (per-session instance) decides in-speech; RMS stays as a
        # loud-sound safety net. On any VAD fault we degrade silently to RMS.
        if self._vad is not None:
            try:
                self._vad.accept_waveform(samples)
                vad_speech = bool(self._vad.is_speech_detected())
                while True:
                    empty = self._vad.empty
                    if callable(empty):
                        empty = empty()
                    if empty:
                        break
                    self._vad.pop()  # drain finished segments; boundaries unused
            except Exception:
                self._vad = None
                vad_speech = False
            in_speech = vad_speech or rms >= 0.25
        else:
            in_speech = rms >= RMS_SILENCE
        started_at = self.audio_samples
        self.audio_samples += int(samples.size)
        self._utt_buf = np.concatenate([self._utt_buf, samples])
        if self._enroll_active:
            self._enroll_buf.append(samples.astype(np.float32).copy())
            self._enroll_samples += int(samples.size)

        if in_speech:
            self._trail_silent = 0.0
            if not self._in_speech:
                self._in_speech = True
                if self._utt_buf.size > samples.size + int(0.3 * SAMPLE_RATE):
                    # keep a little pre-roll, drop long leading silence
                    keep = int(0.3 * SAMPLE_RATE) + int(samples.size)
                    dropped = int(self._utt_buf.size - keep)
                    self._utt_buf = self._utt_buf[-keep:]
                    self._utt_started_samples = started_at - int(0.3 * SAMPLE_RATE)
                    if dropped < 0:
                        self._utt_started_samples = 0
                else:
                    self._utt_started_samples = max(0, started_at - int(0.2 * SAMPLE_RATE))
        else:
            self._trail_silent += samples.size / SAMPLE_RATE

        if text and text != self._last_text:
            self._last_text = text
            events.append(
                {
                    "type": "interim",
                    "text": text,
                    "speaker_id": None,
                    "audio_ms": int(self.audio_s * 1000),
                }
            )

        dur_s = (self._utt_buf.size / SAMPLE_RATE) if self._utt_buf.size else 0.0
        tiny = dur_s < 1.1 and len(text) < 7
        pause_needed = TRAIL_SILENCE_S * TINY_HOLD_FACTOR if tiny else TRAIL_SILENCE_S
        should_end = False
        end_reason = "endpoint"
        if is_ep and not tiny and (text or self._utt_buf.size >= int(MIN_UTT_S * SAMPLE_RATE)):
            should_end = True
        elif (
            self._in_speech
            and self._trail_silent >= pause_needed
            and (text or self._utt_buf.size >= int(MIN_UTT_S * SAMPLE_RATE))
        ):
            should_end = True
        elif self._in_speech and dur_s >= MAX_UTT_SOFT_S and self._trail_silent >= 0.22 and text:
            should_end = True
            end_reason = "soft_max"
        elif self._in_speech and dur_s >= MAX_UTT_HARD_S and text:
            should_end = True
            end_reason = "hard_max"

        if should_end:
            events.extend(self._finalize(text, forced=(end_reason != "endpoint"), reason=end_reason))
        return events

    def flush(self, reason: str = "flush") -> list[dict]:
        if self.closed:
            return []
        # pad a little silence so the transducer can emit a trailing endpoint
        pad = np.zeros(int(0.6 * SAMPLE_RATE), dtype=np.float32)
        events = self.accept_samples(pad)
        text = self._last_text
        if self._utt_buf.size or text:
            events.extend(self._finalize(text, forced=True, reason=reason))
        return events


    def _reset_stream_state(self) -> None:
        with self.engine._lock:
            try:
                self._rec.reset(self._stream)
            except Exception:
                self._stream = self._rec.create_stream()
        self._utt_buf = np.zeros((0,), dtype=np.float32)
        self._utt_started_samples = self.audio_samples
        self._last_text = ""
        self._trail_silent = 0.0
        self._in_speech = False

    def _finalize(self, text: str, *, forced: bool, reason: str = "endpoint") -> list[dict]:
        events: list[dict] = []
        text = (text or "").strip()
        if not text:
            self._reset_stream_state()
            return events
        self.utt_seq += 1
        utt_id = f"utt_{self.utt_seq}"
        buf = self._utt_buf
        started_ms = int(self._utt_started_samples * 1000 / SAMPLE_RATE)
        ended_ms = int(self.audio_s * 1000)
        dur = buf.size / SAMPLE_RATE if buf.size else 0.0
        too_short = dur < MIN_EMBED_SECONDS
        speaker_id = UNKNOWN
        speaker_name = None
        speaker_role = None
        score = 0.0
        reattrs: list[dict] = []
        if not too_short and buf.size:
            emb = self._embed(buf)
            if emb is not None:
                # 1. Persistent voiceprint library wins on ALL tracks (mic & system)
                # so multi-person local rooms and shared accounts always rely on voiceprint.
                matched_vp, vp_score = voiceprints.match_profile(self._vp_profiles, emb, duration_s=dur)
                if matched_vp is not None:
                    speaker_id = "spk_me" if matched_vp["id"] == "vp_me" else matched_vp["id"]
                    speaker_name = matched_vp["name"]
                    speaker_role = matched_vp["role"]
                    score = vp_score
                    # Strict anchor-guarded EMA adaptation only on clean long utterances (>= 3.0s)
                    if vp_score >= voiceprints.EMA_MIN_SCORE and dur >= 3.0:
                        voiceprints.ema_adapt(self.owner, matched_vp, emb)
                elif self.me_embedding is not None and cosine(emb, self.me_embedding) >= max(ME_MATCH_THRESHOLD, voiceprints.MATCH_THRESHOLD):
                    speaker_id, speaker_name, speaker_role, score = "spk_me", "我", "me", cosine(emb, self.me_embedding)
                else:
                    speaker_id, score, reattrs = self.cluster.assign(
                        utt_id, emb, started_ms, ended_ms, too_short=False
                    )
            else:
                speaker_id, score, reattrs = self.cluster.assign(
                    utt_id, None, started_ms, ended_ms, too_short=True
                )
        else:
            # Even without an embedding, temporal neighbours may resolve the label.
            speaker_id, score, reattrs = self.cluster.assign(
                utt_id, None, started_ms, ended_ms, too_short=True
            )
        # Keep anonymous cluster IDs distinct between local mic and remote system tracks
        if self.track == "system" and speaker_id.startswith("spk_") and speaker_id != "spk_me":
            speaker_id = "rmt_" + speaker_id[4:]
            for r in reattrs:
                if isinstance(r, dict) and str(r.get("speaker_id") or "").startswith("spk_") and r.get("speaker_id") != "spk_me":
                    r["speaker_id"] = "rmt_" + str(r["speaker_id"])[4:]

        # 2nd-pass offline SenseVoiceSmall rescoring (runs outside streaming lock).
        draft_text = text
        rescored = self.engine.rescore(buf) if buf.size else None
        if rescored:
            text = rescored

        ev_final = {
            "type": "final",
            "utterance_id": utt_id,
            "text": text,
            "speaker_id": speaker_id,
            "score": round(float(score), 3),
            "started_ms": started_ms,
            "ended_ms": ended_ms,
            "duration_s": round(dur, 3),
            "reason": reason if forced else "endpoint",
            "uncertain": speaker_id == UNKNOWN,
        }
        if speaker_name:
            ev_final["speaker_name"] = speaker_name
        if speaker_role:
            ev_final["speaker_role"] = speaker_role
        events.append(ev_final)
        if rescored and rescored != draft_text:
            events[-1]["text_draft"] = draft_text
        # SenseVoiceSmall (use_itn=True) already outputs punctuation; only run
        # ct-transformer punctuation restore when no 2nd-pass rescore happened
        # or when the rescored text lacks sentence punctuation.
        if not rescored or not any(ch in text for ch in "，。？！,.?!"):
            punct = self.engine.punctuate(text)
            if punct and punct != text:
                events[-1]["text_raw"] = text
                events[-1]["text"] = punct
        events.extend(reattrs)

        # Persist unidentified session speaker centroids so they can be registered later in Voiceprint Library
        if self.owner and (speaker_id.startswith("spk_") or speaker_id.startswith("rmt_")) and speaker_id != "spk_me":
            raw_sid = ("spk_" + speaker_id[4:]) if speaker_id.startswith("rmt_") else speaker_id
            final_text = events[-len(reattrs) - 1].get("text") or text
            prev_q = self._recent_quotes.get(speaker_id, "")
            if final_text and (len(final_text) >= len(prev_q) or len(prev_q) < 8):
                self._recent_quotes[speaker_id] = final_text[:48]
            for sid, centroid, cnt in self.cluster.centroids:
                if sid == raw_sid:
                    try:
                        voiceprints.record_recent_speaker(
                            self.owner,
                            recent_id=f"rec_{self._session_tag}_{speaker_id}",
                            speaker_id=speaker_id,
                            embedding=centroid,
                            sample_text=self._recent_quotes.get(speaker_id, ""),
                            samples=cnt,
                            model_tag=self._model_tag,
                        )
                    except Exception:
                        pass
                    break

        self._reset_stream_state()
        return events

    def _embed(self, samples: np.ndarray) -> np.ndarray | None:
        # trim low-energy edges before CAM++
        absv = np.abs(samples)
        if absv.size == 0:
            return None
        mask = absv >= RMS_SILENCE
        if not np.any(mask):
            return None
        idx = np.where(mask)[0]
        trimmed = samples[max(0, idx[0] - 160) : min(samples.size, idx[-1] + 160)]
        if trimmed.size < int(MIN_EMBED_SECONDS * SAMPLE_RATE):
            return None
        t0 = time.perf_counter()
        with self.engine._lock:
            stream = self._ext.create_stream()
            stream.accept_waveform(SAMPLE_RATE, trimmed.astype(np.float32))
            stream.input_finished()
            if not self._ext.is_ready(stream):
                self.infer_s += time.perf_counter() - t0
                return None
            vec = self._ext.compute(stream)
        self.infer_s += time.perf_counter() - t0
        arr = np.asarray(vec, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            return None
        return arr

    def end_stats(self) -> dict:
        rtf = (self.infer_s / self.audio_s) if self.audio_s > 0 else None
        return {
            "type": "session_end",
            "audio_s": round(self.audio_s, 3),
            "infer_s": round(self.infer_s, 3),
            "rtf": None if rtf is None else round(rtf, 3),
            "utterances": self.utt_seq,
            "speakers": self.cluster.snapshot(),
        }

    def close(self) -> None:
        self.closed = True
        self._utt_buf = np.zeros((0,), dtype=np.float32)
