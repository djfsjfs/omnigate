from __future__ import annotations

from collections import deque
import math
import random
import time
from typing import Any


class AdaptiveLatencyRouter:
    """
    Sliding-window EWMA latency + error-rate aware router (#1).

    Tracks per-ProviderModel (pm_id) latency samples (TTFT / total ms) and
    success/failure outcomes over a rolling 5-minute window, then computes
    effective dynamic routing weights with a minimum exploration floor so
    degraded nodes automatically recover once latency/errors improve.
    """

    def __init__(self, window_seconds: int = 300, alpha: float = 0.25) -> None:
        self.window_seconds = window_seconds
        self.alpha = alpha
        # pm_id -> deque[(monotonic_ts, latency_ms, ok_bool)]
        self._samples: dict[int, deque[tuple[float, float, bool]]] = {}
        # pm_id -> ewma_ms
        self._ewma_ms: dict[int, float] = {}
        # pm_id -> label metadata
        self._labels: dict[int, str] = {}

    def reset(self) -> None:
        self._samples.clear()
        self._ewma_ms.clear()
        self._labels.clear()

    _MAX_SAMPLES_PER_NODE = 2000
    _MAX_TRACKED_NODES = 1000

    def _prune(self, pm_id: int, now: float, *, create: bool = False) -> deque[tuple[float, float, bool]] | None:
        cutoff = now - self.window_seconds
        if len(self._samples) > 500:
            stale_ids = [
                pid for pid, q in list(self._samples.items()) if not q or q[-1][0] < cutoff
            ]
            for sid in stale_ids:
                self._samples.pop(sid, None)
                self._ewma_ms.pop(sid, None)
                self._labels.pop(sid, None)
            if len(self._samples) > self._MAX_TRACKED_NODES:
                overflow = len(self._samples) - self._MAX_TRACKED_NODES
                oldest = sorted(self._samples.items(), key=lambda kv: kv[1][-1][0] if kv[1] else 0.0)[:overflow]
                for oid, _ in oldest:
                    self._samples.pop(oid, None)
                    self._ewma_ms.pop(oid, None)
                    self._labels.pop(oid, None)
        dq = self._samples.get(pm_id)
        if dq is None:
            if not create:
                return None
            dq = deque(maxlen=self._MAX_SAMPLES_PER_NODE)
            self._samples[pm_id] = dq
        while dq and dq[0][0] < cutoff:
            dq.popleft()
        if not dq:
            self._ewma_ms.pop(pm_id, None)
            if not create:
                self._samples.pop(pm_id, None)
                return None
        elif not any(s[2] for s in dq):
            # Clear stale EWMA latency once all successful samples have aged out so a 100%-failing node uses baseline
            self._ewma_ms.pop(pm_id, None)
        return dq

    def record_outcome(
        self,
        pm_id: int,
        latency_ms: float,
        ok: bool,
        *,
        label: str = "",
    ) -> None:
        now = time.monotonic()
        dq = self._prune(pm_id, now, create=True)
        assert dq is not None
        lat = max(1.0, float(latency_ms or 1.0))
        dq.append((now, lat, bool(ok)))
        if label:
            self._labels[pm_id] = label
        # Only update EWMA latency on successful requests so fast 50ms errors never boost latency score
        if ok:
            prev = self._ewma_ms.get(pm_id)
            self._ewma_ms[pm_id] = lat if prev is None else (self.alpha * lat + (1.0 - self.alpha) * prev)

    def _health_score(self, pm_id: int, now: float) -> float:
        dq = self._prune(pm_id, now, create=False)
        if not dq:
            return 1.0
        total = len(dq)
        errs = sum(1 for s in dq if not s[2])
        err_rate = errs / total
        ewma = self._ewma_ms.get(pm_id)
        if ewma is None:
            # 0 successful samples (all failures so far): use pessimistic latency baseline so
            # fast-failing 50ms nodes never outrank healthy slow reasoning models.
            ewma = 2000.0
        latency_factor = 1000.0 / (max(50.0, ewma) + 250.0)
        reliability_factor = max(0.05, (1.0 - err_rate) ** 2)
        return round(latency_factor * reliability_factor, 4)

    def node_stats(self, pm_id: int) -> dict[str, Any]:
        now = time.monotonic()
        dq = self._prune(pm_id, now, create=False)
        total = len(dq) if dq else 0
        if total == 0 or dq is None:
            return {
                "provider_model_id": pm_id,
                "label": self._labels.get(pm_id, f"PM#{pm_id}"),
                "samples": 0,
                "ewma_ms": 0.0,
                "p95_ms": 0.0,
                "error_rate": 0.0,
                "health_score": 1.0,
            }
        lats = sorted(s[1] for s in dq)
        errs = sum(1 for s in dq if not s[2])
        err_rate = errs / total
        p95_idx = min(total - 1, max(0, int(math.ceil(total * 0.95)) - 1))
        p95_ms = lats[p95_idx]
        ewma = self._ewma_ms.get(pm_id)
        if ewma is None:
            ewma = 2000.0
        # Higher score = healthier & faster: penalize high error rate heavily, normalize latency against 1000ms
        latency_factor = 1000.0 / (max(50.0, ewma) + 250.0)
        reliability_factor = max(0.05, (1.0 - err_rate) ** 2)
        score = round(latency_factor * reliability_factor, 4)
        return {
            "provider_model_id": pm_id,
            "label": self._labels.get(pm_id, f"PM#{pm_id}"),
            "samples": total,
            "ewma_ms": round(ewma, 1),
            "p95_ms": round(p95_ms, 1),
            "error_rate": round(err_rate * 100.0, 2),
            "health_score": score,
        }

    def snapshot(self) -> list[dict[str, Any]]:
        rows = [
            st
            for pm_id in list(self._samples.keys())
            if (st := self.node_stats(pm_id))["samples"] > 0
        ]
        rows.sort(key=lambda r: r["health_score"], reverse=True)
        return rows

    def pick_primary_group(
        self,
        group_ids: list[int],
        base_weights: dict[int, int] | None = None,
        *,
        min_floor_ratio: float = 0.08,
    ) -> tuple[int, dict[int, float]]:
        """
        Choose primary provider_model_id using adaptive EWMA health scores combined
        with optional static weights, keeping a minimum exploration floor so slow
        or recovering nodes still receive probe traffic.
        """
        if not group_ids:
            raise ValueError("group_ids must not be empty")
        if len(group_ids) <= 1:
            return group_ids[0], {group_ids[0]: 1.0}

        now = time.monotonic()
        raw_scores: dict[int, float] = {}
        for gid in group_ids:
            score = self._health_score(gid, now)
            base_w = max(1.0, float((base_weights or {}).get(gid, 1) or 1))
            raw_scores[gid] = max(0.01, score) * base_w

        total = sum(raw_scores.values()) or 1.0
        probs: dict[int, float] = {}
        floor = max(0.0, min(0.25, float(min_floor_ratio)))
        for gid, sc in raw_scores.items():
            probs[gid] = max(floor, sc / total)
        norm = sum(probs.values()) or 1.0
        probs = {gid: round(p / norm, 4) for gid, p in probs.items()}

        picked = random.choices(group_ids, weights=[probs[g] for g in group_ids], k=1)[0]
        return picked, probs


adaptive_router = AdaptiveLatencyRouter()
