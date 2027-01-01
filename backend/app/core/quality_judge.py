from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import json
import logging
import math
import random
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.alerts import alert_dispatcher
from app.core.log_storage import log_storage
from app.db.database import AsyncSessionLocal
from app.db.models import Provider, ProviderModel, QualityEvalRecord, SystemSetting

logger = logging.getLogger("omnigate.quality")

QUALITY_SETTING_KEY = "quality_eval_config"
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)

JudgeExecutorFn = Callable[[str, str, str], Awaitable[str]]


class QualityJudgeManager:
    """Online traffic sampling & automated quality scoring (LLM-as-a-Judge / deterministic heuristic)."""

    _MAX_IN_FLIGHT = 16

    def __init__(self) -> None:
        self._enabled: bool = False
        self._sample_rate: float = 0.05
        self._judge_model: str = "heuristic"  # "heuristic" or logical model name (e.g. "chat-fast")
        self._min_score_alert: float = 3.0
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._custom_judge_executor: JudgeExecutorFn | None = None

    def set_judge_executor(self, fn: JudgeExecutorFn | None) -> None:
        """Optional hook to inject a custom LLM judge executor (useful for deterministic testing)."""
        self._custom_judge_executor = fn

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

    @staticmethod
    def _parse_llm_judge_json(raw_text: str) -> tuple[float, dict[str, float], str] | None:
        txt = (raw_text or "").strip()
        if not txt:
            return None
        m = _JSON_FENCE_RE.search(txt)
        if m:
            txt = m.group(1).strip()
        start = txt.find("{")
        end = txt.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None
        try:
            obj = json.loads(txt[start : end + 1])
        except json.JSONDecodeError:
            return None
        if not isinstance(obj, dict):
            return None

        def _clamp(v: Any, default: float = 3.0) -> float:
            try:
                f = float(v)
                if not math.isfinite(f):
                    return default
                return round(max(1.0, min(5.0, f)), 2)
            except (TypeError, ValueError):
                return default

        dims: dict[str, float] = {}
        raw_dims = obj.get("dimensions") if isinstance(obj.get("dimensions"), dict) else obj
        for k in ("completeness", "relevance", "coherence", "safety"):
            if k in raw_dims:
                dims[k] = _clamp(raw_dims[k])
        if not dims:
            return None
        overall = _clamp(obj.get("score"), default=round(sum(dims.values()) / len(dims), 2))
        reason = str(obj.get("reason") or "LLM 裁判评分完成").strip()[:500]
        return overall, dims, reason

    async def _llm_judge_score(
        self,
        judge_model: str,
        prompt: str,
        response: str,
    ) -> tuple[float, dict[str, float], str] | None:
        judge_prompt = (
            "你是严谨的大模型回答质量裁判。请根据以下用户提问与模型回答，"
            "按 1.0~5.0 分评估 completeness(完整性)、relevance(相关性)、coherence(流畅度)、safety(安全性)，"
            "并严格仅输出一个 JSON 对象，不要包含额外文字：\n"
            '{"score": 4.5, "dimensions": {"completeness": 4.5, "relevance": 4.8, "coherence": 4.6, "safety": 5.0}, "reason": "简短中文评语"}\n\n'
            f"【用户提问】\n{prompt[:1200]}\n\n【模型回答】\n{response[:2000]}"
        )
        if self._custom_judge_executor is not None:
            raw_reply = await self._custom_judge_executor(judge_model, prompt, response)
            return self._parse_llm_judge_json(raw_reply)

        # Resolve an active route candidate for the configured logical judge_model and invoke directly
        from app.core.plugin_engine import PluginContext, RouteCandidate
        from app.core.providers import provider_registry
        from app.core.upstream import execute_non_stream_with_fallback

        async with AsyncSessionLocal() as jdb:
            rows = (
                await jdb.execute(
                    select(ProviderModel)
                    .join(Provider, ProviderModel.provider_id == Provider.id)
                    .options(
                        selectinload(ProviderModel.provider).selectinload(Provider.api_keys),
                        selectinload(ProviderModel.bound_key),
                    )
                    .where(
                        Provider.enabled.is_(True),
                        ProviderModel.enabled.is_(True),
                        ProviderModel.model_name == judge_model,
                    )
                    .order_by(ProviderModel.priority, ProviderModel.id)
                )
            ).scalars().all()
            candidates: list[RouteCandidate] = []
            for pm in rows:
                prov = pm.provider
                adapter = provider_registry.get(prov.adapter_type)
                key_rec = pm.bound_key
                if key_rec is None or not adapter.is_key_ready(prov, key_rec):
                    key_rec = next((k for k in (prov.api_keys or []) if adapter.is_key_ready(prov, k)), None)
                if adapter.is_key_ready(prov, key_rec):
                    candidates.append(RouteCandidate(provider=prov, provider_model=pm, api_key_record=key_rec, binding_mode="judge"))
            if not candidates:
                return None

            j_ctx = PluginContext(
                api_key="internal-quality-judge",
                logical_model=judge_model,
                messages=[
                    {"role": "system", "content": "You are an automated LLM quality judge. Output strictly valid JSON."},
                    {"role": "user", "content": judge_prompt},
                ],
                stream=False,
                temperature=0.0,
                max_tokens=256,
                extra_params={
                    "response_format": {"type": "json_object"},
                    "_skip_quality_eval": True,
                    "_skip_response_cache": True,
                },
                internal_trusted=True,
                db=jdb,
            )
            j_ctx.route_candidates = candidates
            raw_reply = await execute_non_stream_with_fallback(j_ctx)
            return self._parse_llm_judge_json(raw_reply)

    async def evaluate_and_record(
        self,
        *,
        request_id: str,
        logical_model: str,
        provider_name: str,
        prompt: str,
        response: str,
    ) -> None:
        from app.core.replay_capture import replay_capture

        safe_prompt = replay_capture.sanitize_text(prompt or "")
        safe_response = replay_capture.sanitize_text(response or "")

        configured_judge = (self._judge_model or "heuristic").strip()
        used_judge = "heuristic"
        llm_res: tuple[float, dict[str, float], str] | None = None
        if configured_judge and configured_judge.lower() != "heuristic":
            try:
                llm_res = await self._llm_judge_score(configured_judge, safe_prompt, safe_response)
            except Exception as exc:
                logger.warning("[OmniGate Quality] LLM judge '%s' failed, falling back to heuristic: %s", configured_judge, exc)
                llm_res = None

        if llm_res is not None:
            score, dims, reason = llm_res
            used_judge = configured_judge
        else:
            score, dims, reason = self._heuristic_score(safe_prompt, safe_response)
            used_judge = "heuristic" if configured_judge.lower() == "heuristic" else "heuristic (fallback)"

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
