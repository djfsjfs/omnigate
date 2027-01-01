from __future__ import annotations

import time
import uuid
from dataclasses import dataclass


@dataclass
class BreakerState:
    state: str = "CLOSED"  # CLOSED | OPEN | HALF_OPEN
    failure_count: int = 0
    opened_at: float = 0.0
    cooldown_override_sec: float = 0.0
    manual_open: bool = False
    half_open_probe_started_at: float = 0.0
    half_open_probe_token: str = ""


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
        st = self._states.get(channel_name)
        if st is None:
            return "CLOSED"
        if st.manual_open:
            return "OPEN"
        if st.state == "OPEN":
            eff_cooldown = st.cooldown_override_sec if st.cooldown_override_sec > 0 else float(self.cooldown_seconds)
            if time.monotonic() - st.opened_at >= eff_cooldown:
                st.state = "HALF_OPEN"
                st.cooldown_override_sec = 0.0
                st.half_open_probe_started_at = 0.0
                st.half_open_probe_token = ""
        return st.state

    def can_select(self, channel_name: str, probe_timeout_sec: float = 35.0) -> bool:
        """Read-only availability check (does NOT consume HALF_OPEN probe lock)."""
        status = self.get_status(channel_name)
        if status == "OPEN":
            return False
        if status == "HALF_OPEN":
            st = self._states.get(channel_name)
            if st is None:
                return True
            now = time.monotonic()
            timeout = max(15.0, float(probe_timeout_sec or 35.0))
            if st.half_open_probe_started_at > 0 and (now - st.half_open_probe_started_at) < timeout:
                return False
        return True

    def acquire_slot(self, channel_name: str, probe_timeout_sec: float = 35.0) -> tuple[bool, str | None]:
        """Acquire a channel slot. Returns (available, probe_token); probe_token is set only for HALF_OPEN probe owners."""
        status = self.get_status(channel_name)
        if status == "OPEN":
            return False, None
        if status == "HALF_OPEN":
            # Allow only one probe request at a time (respecting provider timeout)
            st = self._get(channel_name)
            now = time.monotonic()
            timeout = max(15.0, float(probe_timeout_sec or 35.0))
            if st.half_open_probe_started_at > 0 and (now - st.half_open_probe_started_at) < timeout:
                return False, None
            token = uuid.uuid4().hex
            st.half_open_probe_started_at = now
            st.half_open_probe_token = token
            return True, token
        return True, None

    def is_available(self, channel_name: str, probe_timeout_sec: float = 35.0) -> bool:
        avail, _ = self.acquire_slot(channel_name, probe_timeout_sec=probe_timeout_sec)
        return avail

    def release_probe(self, channel_name: str, token: str | None = None) -> None:
        st = self._states.get(channel_name)
        if st is None or st.state != "HALF_OPEN":
            return
        if token is not None and st.half_open_probe_token and st.half_open_probe_token != token:
            return
        st.half_open_probe_started_at = 0.0
        st.half_open_probe_token = ""

    def _broadcast_state(self, channel_name: str, action: str, *, cooldown_sec: float = 0.0) -> None:
        import asyncio
        from app.core.cluster import cluster_manager

        if not cluster_manager.is_distributed:
            return
        try:
            asyncio.get_running_loop().create_task(
                cluster_manager.broadcast_reload(
                    "circuit_breaker",
                    {"channel": channel_name, "action": action, "cooldown_sec": cooldown_sec},
                )
            )
        except RuntimeError:
            pass

    def apply_cluster_event(self, payload: dict[str, object]) -> None:
        channel = str(payload.get("channel") or "").strip()
        action = str(payload.get("action") or "").strip()
        if not channel or not action:
            return
        if action == "force_open":
            st = self._get(channel)
            st.manual_open = True
            st.state = "OPEN"
            st.opened_at = time.monotonic()
            st.cooldown_override_sec = 0.0
            st.half_open_probe_started_at = 0.0
        elif action == "force_close":
            st = self._get(channel)
            st.manual_open = False
            st.state = "CLOSED"
            st.failure_count = 0
            st.opened_at = 0.0
            st.cooldown_override_sec = 0.0
            st.half_open_probe_started_at = 0.0
        elif action == "success":
            st = self._get(channel)
            if not st.manual_open:
                st.state = "CLOSED"
                st.failure_count = 0
                st.opened_at = 0.0
                st.cooldown_override_sec = 0.0
                st.half_open_probe_started_at = 0.0
        elif action == "open":
            st = self._get(channel)
            cd = float(payload.get("cooldown_sec") or self.cooldown_seconds)
            st.state = "OPEN"
            st.opened_at = time.monotonic()
            st.cooldown_override_sec = cd if cd > 0 else 0.0
            st.half_open_probe_started_at = 0.0

    def record_success(self, channel_name: str) -> None:
        st = self._get(channel_name)
        was_non_closed = st.state != "CLOSED" or st.failure_count > 0
        if not st.manual_open:
            st.state = "CLOSED"
            st.failure_count = 0
            st.opened_at = 0.0
            st.cooldown_override_sec = 0.0
            st.half_open_probe_started_at = 0.0
            st.half_open_probe_token = ""
            if was_non_closed:
                self._broadcast_state(channel_name, "success")

    def record_failure(
        self,
        channel_name: str,
        fail_threshold: int | None = None,
        retry_after_sec: float | None = None,
    ) -> str:
        st = self._get(channel_name)
        threshold = max(1, int(fail_threshold if fail_threshold is not None else self.fail_threshold))
        st.failure_count += 1
        st.half_open_probe_started_at = 0.0
        st.half_open_probe_token = ""
        now = time.monotonic()

        # B10: Never shorten an active OPEN cooldown (especially an upstream Retry-After window)
        cur_deadline = 0.0
        if st.state == "OPEN" and not st.manual_open:
            cur_eff = st.cooldown_override_sec if st.cooldown_override_sec > 0 else float(self.cooldown_seconds)
            cur_deadline = st.opened_at + cur_eff

        if retry_after_sec is not None and retry_after_sec > 0:
            clamped = max(1.0, min(600.0, float(retry_after_sec)))
            new_deadline = max(cur_deadline, now + clamped)
            st.state = "OPEN"
            st.opened_at = now
            st.cooldown_override_sec = max(1.0, new_deadline - now)
            self._broadcast_state(channel_name, "open", cooldown_sec=st.cooldown_override_sec)
            return st.state

        if st.failure_count >= threshold or st.state == "HALF_OPEN":
            new_deadline = max(cur_deadline, now + float(self.cooldown_seconds))
            st.state = "OPEN"
            st.opened_at = now
            rem = new_deadline - now
            st.cooldown_override_sec = rem if rem > float(self.cooldown_seconds) + 0.01 else 0.0
            self._broadcast_state(channel_name, "open", cooldown_sec=st.cooldown_override_sec or float(self.cooldown_seconds))
        return st.state

    def force_open(self, channel_name: str) -> None:
        st = self._get(channel_name)
        st.manual_open = True
        st.state = "OPEN"
        st.opened_at = time.monotonic()
        st.cooldown_override_sec = 0.0
        st.half_open_probe_started_at = 0.0
        self._broadcast_state(channel_name, "force_open")

    def force_close(self, channel_name: str) -> None:
        st = self._get(channel_name)
        st.manual_open = False
        st.state = "CLOSED"
        st.failure_count = 0
        st.opened_at = 0.0
        st.cooldown_override_sec = 0.0
        st.half_open_probe_started_at = 0.0
        self._broadcast_state(channel_name, "force_close")

    def remove(self, channel_name: str) -> None:
        self._states.pop(channel_name, None)

    def remove_prefix(self, prefix: str) -> None:
        for k in [name for name in list(self._states.keys()) if name.startswith(prefix)]:
            self._states.pop(k, None)

    def rename(self, old_name: str, new_name: str) -> None:
        if old_name == new_name:
            return
        st = self._states.pop(old_name, None)
        if st is not None:
            self._states[new_name] = st

    def rename_prefix(self, old_prefix: str, new_prefix: str) -> None:
        if old_prefix == new_prefix:
            return
        for k in [name for name in list(self._states.keys()) if name.startswith(old_prefix)]:
            st = self._states.pop(k, None)
            if st is not None:
                self._states[new_prefix + k[len(old_prefix) :]] = st

    def snapshot(self) -> dict[str, dict[str, object]]:
        now = time.monotonic()
        out: dict[str, dict[str, object]] = {}
        for name, st in self._states.items():
            status = self.get_status(name)
            rem = 0.0
            if status == "OPEN" and not st.manual_open:
                eff = st.cooldown_override_sec if st.cooldown_override_sec > 0 else float(self.cooldown_seconds)
                rem = max(0.0, eff - (now - st.opened_at))
            out[name] = {
                "state": status,
                "failure_count": st.failure_count,
                "manual_open": st.manual_open,
                "cooldown_remaining_sec": round(rem, 1),
            }
        return out


circuit_breakers = CircuitBreakerRegistry()
