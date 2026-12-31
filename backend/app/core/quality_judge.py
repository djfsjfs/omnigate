from __future__ import annotations

import asyncio
import json
import logging
import math
import random
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.alerts import alert_dispatcher
from app.core.log_storage import log_storage
from app.db.database import AsyncSessionLocal
from app.db.models import QualityEvalRecord, SystemSetting

logger = logging.getLogger("omnigate.quality")

QUALITY_SETTING_KEY = "quality_eval_config"


class QualityJudgeManager:
    """Online traffic sampling & automated quality scoring (LLM-as-a-Judge / deterministic heuristic)."""

    _MAX_IN_FLIGHT = 16

    def __init__(self) -> None:
        self._enabled: bool = False
        self._sample_rate: float = 0.05
        self._judge_model: str = "heuristic"  # "heuristic" or logical model name (e.g. "chat-fast")
        self._min_score_alert: float = 3.0
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def get_config(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "sample_rate": self._sample_rate,
            "judge_model": self._judge_model,
            "min_score_alert": self._min_score_alert,
        }

    async def sync_from_db(self, db: AsyncSession) -> dict[str, Any]:
        row = await db.get(SystemSetting, QUALITY_SETTING_KEY)
        if row and row.value_json:
            try:
                data = json.loads(row.value_json)
                if isinstance(data, dict):
                    self._enabled = bool(data.get("enabled", self._enabled))
                    self._sample_rate = max(0.0, min(1.0, float(data.get("sample_rate", self._sample_rate))))
                    self._judge_model = str(data.get("judge_model", self._judge_model) or "heuristic").strip()
                    self._min_score_alert = max(1.0, min(5.0, float(data.get("min_score_alert", self._min_score_alert))))
            except (json.JSONDecodeError, ValueError):
                pass
        return self.get_config()

    async def save_config(self, db: AsyncSession, payload: dict[str, Any]) -> dict[str, Any]:
        self._enabled = bool(payload.get("enabled", False))
        raw_sr = float(payload.get("sample_rate", 0.05))
        if not math.isfinite(raw_sr):
            raw_sr = 0.05
        self._sample_rate = max(0.0, min(1.0, raw_sr))
        self._judge_model = str(payload.get("judge_model") or "heuristic").strip()
        raw_min = float(payload.get("min_score_alert", 3.0))
        if not math.isfinite(raw_min):
            raw_min = 3.0
        self._min_score_alert = max(1.0, min(5.0, raw_min))
        stored = self.get_config()
        row = await db.get(SystemSetting, QUALITY_SETTING_KEY)
        if row is None:
            db.add(SystemSetting(key=QUALITY_SETTING_KEY, value_json=json.dumps(stored, ensure_ascii=False)))
        else:
            row.value_json = json.dumps(stored, ensure_ascii=False)
        await db.commit()
        return stored

    @staticmethod
    def _has_repetition_loop(text: str) -> bool:
        if len(text) < 80:
            return False
        window = 24
        seen: dict[str, int] = {}
        # Scan sliding 24-char segments across the whole response (capped at 4000 chars for speed)
        sample = text[:4000]
        for i in range(0, len(sample) - window + 1, 6):
            seg = sample[i : i + window].strip()
            if len(seg) < 12:
                continue
            prev = seen.get(seg)
            if prev is not None and i - prev >= window:
                return True
            seen[seg] = i
        return False

    @staticmethod
    def _heuristic_score(prompt: str, response: str) -> tuple[float, dict[str, float], str]:
        resp = (response or "").strip()
        if not resp:
            return 1.0, {"completeness": 1.0, "relevance": 1.0, "coherence": 1.0}, "模型返回正文为空"
        length_score = 5.0 if len(resp) >= 20 else (4.0 if len(resp) >= 6 else 3.0)
        refusal_hits = any(w in resp.lower() for w in ("as an ai", "无法回答", "我不能提供", "i cannot assist", "作为人工智能"))
        relevance = 1.5 if refusal_hits else 4.8
        repeated = QualityJudgeManager._has_repetition_loop(resp)
        coherence = 1.2 if repeated else 4.8
        score = round((length_score * 0.25 + relevance * 0.45 + coherence * 0.30), 2)
        if refusal_hits or repeated:
            score = min(score, 2.5)
        notes = []
        if refusal_hits:
            notes.append("检测到疑似拒答")
        if repeated:
            notes.append("检测到重复复读异常")
        if not notes:
            notes.append("回复完整流畅，无拒答与复读异常")
        return score, {"completeness": length_score, "relevance": relevance, "coherence": coherence}, "；".join(notes)

    async def evaluate_and_record(
        self,
        *,
        request_id: str,
        logical_model: str,
        provider_name: str,
        prompt: str,
        response: str,
    ) -> None:
        score, dims, reason = self._heuristic_score(prompt, response)
        # Accurately record actual evaluator backend ("heuristic") so operators are never misled
        used_judge = "heuristic"
        from app.core.replay_capture import replay_capture

        safe_prompt = replay_capture.sanitize_text(prompt or "")
        safe_response = replay_capture.sanitize_text(response or "")

        try:
            q_detail = await log_storage.write_detail_doc(
                "quality_eval_details",
                request_id,
                {
                    "request_id": request_id,
                    "logical_model": logical_model,
                    "provider_name": provider_name,
                    "judge_model": used_judge,
                    "score": score,
                    "dimensions": dims,
                    "reason": reason[:500],
                    "prompt_preview": safe_prompt[:220],
                    "response_preview": safe_response[:220],
                },
            )
            async with AsyncSessionLocal() as db:
                db.add(
                    QualityEvalRecord(
                        request_id=request_id,
                        logical_model=logical_model,
                        provider_name=provider_name,
                        judge_model=used_judge,
                        score=score,
                        dimensions_json="{}" if q_detail.stored_externally else json.dumps(dims, ensure_ascii=False),
                        reason="" if q_detail.stored_externally else reason[:500],
                        prompt_preview="" if q_detail.stored_externally else safe_prompt[:220],
                        response_preview="" if q_detail.stored_externally else safe_response[:220],
                        detail_ref=q_detail.detail_ref,
                    )
                )
                await db.commit()
        except Exception as exc:
            logger.warning("[OmniGate Quality] failed to record eval %s: %s", request_id, exc)
            return

        if score < self._min_score_alert:
            alert_dispatcher.fire_and_forget(
                event="security_block",
                dedupe_key=f"quality_low:{logical_model}",
                severity="warning",
                title=f"模型质量下降告警：「{logical_model}」抽检评分 {score}/5",
                detail=f"请求 {request_id} 质检原因：{reason}",
            )

    def maybe_schedule(
        self,
        *,
        request_id: str,
        logical_model: str,
        provider_name: str,
        prompt: str,
        response: str,
        status_code: int,
    ) -> None:
        if not self._enabled or status_code != 200 or self._sample_rate <= 0:
            return
        if len(self._bg_tasks) >= self._MAX_IN_FLIGHT:
            return
        if random.random() > self._sample_rate:
            return
        try:
            task = asyncio.get_running_loop().create_task(
                self.evaluate_and_record(
                    request_id=request_id,
                    logical_model=logical_model,
                    provider_name=provider_name,
                    prompt=prompt,
                    response=response,
                )
            )
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except RuntimeError:
            pass


quality_judge = QualityJudgeManager()
