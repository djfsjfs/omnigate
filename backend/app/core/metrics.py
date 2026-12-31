from __future__ import annotations

from collections import defaultdict
from typing import Any

from app.core.circuit_breaker import circuit_breakers
from app.core.concurrency import concurrency_limiter

_TTFT_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
_MAX_LABEL_SERIES = 2000


def _esc(val: str) -> str:
    return (
        str(val)
        .replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\r", "")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


class PrometheusMetricsCollector:
    """轻量零依赖 Prometheus 0.0.4 文本指标收集器"""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._requests: dict[tuple[str, str, str], int] = defaultdict(int)
        self._tokens: dict[tuple[str, str], int] = defaultdict(int)
        self._cost_cny: dict[tuple[str, str], float] = defaultdict(float)
        self._dept_cost_cny: dict[str, float] = defaultdict(float)
        self._ttft_buckets: dict[float, int] = {b: 0 for b in _TTFT_BUCKETS}
        self._ttft_sum: float = 0.0
        self._ttft_count: int = 0
        self._cache_hits: int = 0
        self._fallbacks: int = 0
        self._blocked: int = 0

    def record_request(
        self,
        *,
        model: str,
        provider: str,
        status_code: int,
        ttft_ms: int,
        prompt_tokens: int,
        completion_tokens: int,
        cost_cny: float,
        cache_hit: bool,
        fallback_triggered: bool,
        blocked: bool,
        department: str = "",
    ) -> None:
        m = model or "unknown"
        p = provider or "unknown"
        req_key = (m, p, str(status_code))
        if req_key not in self._requests and len(self._requests) >= _MAX_LABEL_SERIES:
            req_key = ("__other__", "__other__", str(status_code))
        self._requests[req_key] += 1
        if prompt_tokens > 0:
            tk = (m, "prompt") if ((m, "prompt") in self._tokens or len(self._tokens) < _MAX_LABEL_SERIES) else ("__other__", "prompt")
            self._tokens[tk] += prompt_tokens
        if completion_tokens > 0:
            tk = (m, "completion") if ((m, "completion") in self._tokens or len(self._tokens) < _MAX_LABEL_SERIES) else ("__other__", "completion")
            self._tokens[tk] += completion_tokens
        if cost_cny > 0:
            ck = (m, p) if ((m, p) in self._cost_cny or len(self._cost_cny) < _MAX_LABEL_SERIES) else ("__other__", "__other__")
            self._cost_cny[ck] += cost_cny
            dept = (department or "").strip() or "默认部门"
            if dept not in self._dept_cost_cny and len(self._dept_cost_cny) >= _MAX_LABEL_SERIES:
                dept = "__other__"
            self._dept_cost_cny[dept] += cost_cny
        if status_code == 200 and ttft_ms > 0:
            sec = ttft_ms / 1000.0
            self._ttft_sum += sec
            self._ttft_count += 1
            for b in _TTFT_BUCKETS:
                if sec <= b:
                    self._ttft_buckets[b] += 1
        if cache_hit:
            self._cache_hits += 1
        if fallback_triggered:
            self._fallbacks += 1
        if blocked:
            self._blocked += 1

    def render_prometheus(self) -> str:
        lines: list[str] = [
            "# HELP omnigate_requests_total Total proxy requests processed by OmniGate.",
            "# TYPE omnigate_requests_total counter",
        ]
        for (m, p, st), cnt in sorted(self._requests.items()):
            lines.append(f'omnigate_requests_total{{model="{_esc(m)}",provider="{_esc(p)}",status="{_esc(st)}"}} {cnt}')

        lines.extend(
            [
                "# HELP omnigate_tokens_total Total prompt and completion tokens processed.",
                "# TYPE omnigate_tokens_total counter",
            ]
        )
        for (m, direction), cnt in sorted(self._tokens.items()):
            lines.append(f'omnigate_tokens_total{{model="{_esc(m)}",direction="{_esc(direction)}"}} {cnt}')

        lines.extend(
            [
                "# HELP omnigate_cost_cny_total Cumulative proxy spend in CNY.",
                "# TYPE omnigate_cost_cny_total counter",
            ]
        )
        for (m, p), cost in sorted(self._cost_cny.items()):
            lines.append(f'omnigate_cost_cny_total{{model="{_esc(m)}",provider="{_esc(p)}"}} {cost:.6f}')

        lines.extend(
            [
                "# HELP omnigate_ttft_seconds Time to first token histogram in seconds.",
                "# TYPE omnigate_ttft_seconds histogram",
            ]
        )
        for b in _TTFT_BUCKETS:
            lines.append(f'omnigate_ttft_seconds_bucket{{le="{b}"}} {self._ttft_buckets[b]}')
        lines.append(f'omnigate_ttft_seconds_bucket{{le="+Inf"}} {self._ttft_count}')
        lines.append(f"omnigate_ttft_seconds_sum {self._ttft_sum:.6f}")
        lines.append(f"omnigate_ttft_seconds_count {self._ttft_count}")

        lines.extend(
            [
                "# HELP omnigate_cache_hits_total Total response cache hits.",
                "# TYPE omnigate_cache_hits_total counter",
                f"omnigate_cache_hits_total {self._cache_hits}",
                "# HELP omnigate_fallbacks_total Total backup-key failover triggers.",
                "# TYPE omnigate_fallbacks_total counter",
                f"omnigate_fallbacks_total {self._fallbacks}",
                "# HELP omnigate_blocked_total Total requests blocked by gateway security or quota policies.",
                "# TYPE omnigate_blocked_total counter",
                f"omnigate_blocked_total {self._blocked}",
                "# HELP omnigate_circuit_breaker_open Upstream API Key circuit breaker state (1=OPEN, 0=CLOSED/HALF_OPEN).",
                "# TYPE omnigate_circuit_breaker_open gauge",
            ]
        )
        for target, info in sorted(circuit_breakers.snapshot().items()):
            val = 1 if info.get("state") == "OPEN" else 0
            lines.append(f'omnigate_circuit_breaker_open{{target="{_esc(target)}"}} {val}')

        active_conc = sum(concurrency_limiter.snapshot().values())
        lines.extend(
            [
                "# HELP omnigate_active_concurrency Current number of in-flight proxy requests.",
                "# TYPE omnigate_active_concurrency gauge",
                f"omnigate_active_concurrency {active_conc}",
                "# HELP omnigate_department_cost_cny_total Cumulative spend in CNY grouped by FinOps department.",
                "# TYPE omnigate_department_cost_cny_total counter",
            ]
        )
        for dept, cost in sorted(self._dept_cost_cny.items()):
            lines.append(f'omnigate_department_cost_cny_total{{department="{_esc(dept)}"}} {cost:.6f}')

        return "\n".join(lines) + "\n"


metrics_collector = PrometheusMetricsCollector()
