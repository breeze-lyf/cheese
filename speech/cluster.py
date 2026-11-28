#!/usr/bin/env python3
"""Incremental speaker clustering with optional end-of-utterance reattribution.

Labels are anonymous spk_1, spk_2, ... Voice identity is not registered.
Short or low-energy segments are returned as Unknown rather than guessed.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

UNKNOWN = "Unknown"


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    a = np.asarray(a, dtype=np.float32).reshape(-1)
    b = np.asarray(b, dtype=np.float32).reshape(-1)
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom <= 1e-8:
        return 0.0
    return float(np.dot(a, b) / denom)


@dataclass
class Utterance:
    utt_id: str
    embedding: np.ndarray
    speaker_id: str
    score: float
    started_ms: int
    ended_ms: int
    filled: bool = False


@dataclass
class SpeakerCluster:
    threshold: float = 0.45
    max_speakers: int = 8
    centroids: list[tuple[str, np.ndarray, int]] = field(default_factory=list)
    utterances: list[Utterance] = field(default_factory=list)

    def _next_id(self) -> str:
        return f"spk_{len(self.centroids) + 1}"

    def _nearest(self, emb: np.ndarray) -> tuple[str | None, float]:
        if not self.centroids:
            return None, 0.0
        best_id, best = None, -1.0
        for sid, centroid, _n in self.centroids:
            score = cosine(emb, centroid)
            if score > best:
                best_id, best = sid, score
        return best_id, best

    def _update_centroid(self, speaker_id: str, emb: np.ndarray) -> None:
        updated = []
        for sid, centroid, n in self.centroids:
            if sid == speaker_id:
                new_c = (centroid * n + emb) / (n + 1)
                norm = float(np.linalg.norm(new_c))
                if norm > 1e-8:
                    new_c = new_c / norm
                updated.append((sid, new_c, n + 1))
            else:
                updated.append((sid, centroid, n))
        self.centroids = updated

    def assign(
        self,
        utt_id: str,
        embedding: np.ndarray | None,
        started_ms: int,
        ended_ms: int,
        *,
        too_short: bool = False,
    ) -> tuple[str, float, list[dict]]:
        """Return (speaker_id, score, reattributes).

        Reattributes are previous utterances whose label changed after this
        utterance was folded into the centroids (nearest-centroid re-assignment).
        """
        if too_short or embedding is None:
            self.utterances.append(
                Utterance(utt_id, np.zeros(1, dtype=np.float32), UNKNOWN, 0.0, started_ms, ended_ms)
            )
            # No embedding to reason with, but temporal neighbours may still claim it.
            return UNKNOWN, 0.0, self._fill_unknowns()

        emb = np.asarray(embedding, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(emb))
        if norm <= 1e-8:
            self.utterances.append(Utterance(utt_id, emb, UNKNOWN, 0.0, started_ms, ended_ms))
            return UNKNOWN, 0.0, []
        emb = emb / norm

        nearest_id, score = self._nearest(emb)
        if nearest_id is None:
            speaker_id = self._next_id()
            self.centroids.append((speaker_id, emb, 1))
            assigned_score = 1.0
        elif score >= self.threshold:
            speaker_id = nearest_id
            self._update_centroid(speaker_id, emb)
            assigned_score = score
        elif len(self.centroids) >= self.max_speakers:
            # Do not invent a new identity past the cap; stay Unknown.
            speaker_id = UNKNOWN
            assigned_score = score
        elif (ended_ms - started_ms) < 1000:
            # A sub-second blip is not enough evidence to mint a new identity.
            # Keep the real embedding so later passes can still claim it.
            speaker_id = UNKNOWN
            assigned_score = score
        else:
            speaker_id = self._next_id()
            self.centroids.append((speaker_id, emb, 1))
            # Founding utterance defines the centroid; treat it as confident.
            assigned_score = 1.0

        self.utterances.append(
            Utterance(utt_id, emb, speaker_id, assigned_score, started_ms, ended_ms)
        )
        reattrs = self._reattribute()
        reattrs.extend(self._fill_unknowns())
        return speaker_id, assigned_score, reattrs

    def _reattribute(self) -> list[dict]:
        """Re-assign stored (non-Unknown) embeddings to current centroids.

        IDs stay stable (spk_1 remains the first established speaker). A change
        is reported rather than silently rewritten.
        """
        changes: list[dict] = []
        if not self.centroids:
            return changes
        for utt in self.utterances:
            if utt.embedding.size <= 1 or float(np.linalg.norm(utt.embedding)) <= 1e-8:
                continue
            new_id, score = self._nearest(utt.embedding)
            if new_id and new_id != utt.speaker_id and score >= self.threshold:
                changes.append(
                    {
                        "type": "reattribute",
                        "utterance_id": utt.utt_id,
                        "speaker_id": new_id,
                        "previous": utt.speaker_id,
                        "score": round(score, 3),
                    }
                )
                utt.speaker_id = new_id
                utt.score = score
        return changes

    def _fill_unknowns(self) -> list[dict]:
        """Resolve Unknown utterances from their temporal neighbours.

        Covers short segments that could not produce an embedding: if the same
        known speaker sits on both sides within a small gap, claim it; with one
        confident neighbour only, claim it when the gap is tight.
        """
        changes: list[dict] = []
        changed = True
        while changed:
            changed = False
            for i, u in enumerate(self.utterances):
                if u.speaker_id != UNKNOWN:
                    continue
                prev = next(
                    (self.utterances[j] for j in range(i - 1, -1, -1)
                     if self.utterances[j].speaker_id != UNKNOWN),
                    None,
                )
                nxt = next(
                    (self.utterances[j] for j in range(i + 1, len(self.utterances))
                     if self.utterances[j].speaker_id != UNKNOWN),
                    None,
                )
                target = None
                if (
                    prev and nxt and prev.speaker_id == nxt.speaker_id
                    and u.started_ms - prev.ended_ms <= 1500
                    and nxt.started_ms - u.ended_ms <= 1500
                ):
                    target = prev.speaker_id
                else:
                    cand = None
                    if prev and u.started_ms - prev.ended_ms <= 800:
                        cand = prev
                    elif nxt and nxt.started_ms - u.ended_ms <= 800:
                        cand = nxt
                    if cand is not None:
                        strong = cand.score >= 0.5
                        # A previously filled neighbour is weak evidence; only
                        # propagate it across a very tight gap.
                        weak_ok = cand.filled and (
                            (u.started_ms - cand.ended_ms <= 400)
                            if cand.ended_ms <= u.started_ms
                            else (cand.started_ms - u.ended_ms <= 400)
                        )
                        if strong or weak_ok:
                            target = cand.speaker_id
                if target:
                    changes.append(
                        {
                            "type": "reattribute",
                            "utterance_id": u.utt_id,
                            "speaker_id": target,
                            "previous": UNKNOWN,
                            "score": 0.0,
                            "reason": "neighbour",
                        }
                    )
                    u.speaker_id = target
                    u.filled = True
                    changed = True
        return changes

    def snapshot(self) -> dict:
        return {
            "speakers": [sid for sid, _c, n in self.centroids],
            "counts": {sid: n for sid, _c, n in self.centroids},
            "threshold": self.threshold,
        }
