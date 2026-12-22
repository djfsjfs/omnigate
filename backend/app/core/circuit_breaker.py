from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass
class BreakerState:
    state: str = "CLOSED"  # CLOSED | OPEN | HALF_OPEN
    failure_count: int = 0
    opened_at: float = 0.0
    manual_open: bool = False


class CircuitBreakerRegistry:
    """三态熔断器注册中心（支持自动熔断冷却、半开探活以及演示用手动熔断）"""

    def __init__(self, fail_threshold: int = 3, cooldown_seconds: int = 30) -> None:
        self.fail_threshold = fail_threshold
        self.cooldown_seconds = cooldown_seconds
        self._states: dict[str, BreakerState] = {}

    def _get(self, channel_name: str) -> BreakerState:
        if channel_name not in self._states:
            self._states[channel_name] = BreakerState()
        return self._states[channel_name]

    def get_status(self, channel_name: str) -> str:
        st = self._get(channel_name)
        if st.manual_open:
            return "OPEN"
        if st.state == "OPEN":
            if time.monotonic() - st.opened_at >= self.cooldown_seconds:
                st.state = "HALF_OPEN"
        return st.state

    def is_available(self, channel_name: str) -> bool:
        return self.get_status(channel_name) != "OPEN"

    def record_success(self, channel_name: str) -> None:
        st = self._get(channel_name)
        if not st.manual_open:
            st.state = "CLOSED"
            st.failure_count = 0
            st.opened_at = 0.0

    def record_failure(self, channel_name: str, fail_threshold: int | None = None) -> str:
        st = self._get(channel_name)
        threshold = fail_threshold if fail_threshold is not None else self.fail_threshold
        st.failure_count += 1
        if st.failure_count >= threshold or st.state == "HALF_OPEN":
            st.state = "OPEN"
            st.opened_at = time.monotonic()
        return st.state

    def force_open(self, channel_name: str) -> None:
        st = self._get(channel_name)
        st.manual_open = True
        st.state = "OPEN"
        st.opened_at = time.monotonic()

    def force_close(self, channel_name: str) -> None:
        st = self._get(channel_name)
        st.manual_open = False
        st.state = "CLOSED"
        st.failure_count = 0
        st.opened_at = 0.0

    def snapshot(self) -> dict[str, dict[str, object]]:
        return {
            name: {
                "state": self.get_status(name),
                "failure_count": st.failure_count,
                "manual_open": st.manual_open,
            }
            for name, st in self._states.items()
        }


circuit_breakers = CircuitBreakerRegistry()
