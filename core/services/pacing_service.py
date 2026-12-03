"""主动消息节奏（降频）服务。

``rhythm_service`` 负责「对方什么时候醒着」，本服务负责「别太频繁」：

- **最小间隔**：两次主动消息之间至少隔 ``min_gap_minutes``；
- **每日上限**：单会话每天最多 ``daily_limit`` 条；
- **未回应退避**：连续没被回应时，下一次间隔按 ``no_reply_backoff_factor``
  指数放大（上限 ``no_reply_backoff_max``）；
- **八股冷却**：守卫因八股/重复拦截后，在冷却期内不再主动。

状态保存在 ``session_data[umo]["pacing"]``。
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from ..domain.humanization import PacingSettings

PACING_KEY = "pacing"
STATE_VERSION = 1
MAX_DAILY_KEYS = 14


class PacingService:
    """主动消息节奏控制服务。"""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    def get_private_settings(self) -> dict[str, Any]:
        config = getattr(self.plugin, "config", {}) or {}
        for key in ("private_settings", "friend_settings"):
            value = config.get(key) if hasattr(config, "get") else None
            if isinstance(value, dict):
                return value
        return {}

    def get_settings(
        self, session_config: Mapping[str, Any] | None = None
    ) -> PacingSettings:
        raw: Any = None
        if isinstance(session_config, Mapping):
            humanization = session_config.get("humanization_settings")
            if isinstance(humanization, Mapping):
                raw = humanization.get("pacing_settings")
        if not isinstance(raw, Mapping):
            humanization = self.get_private_settings().get("humanization_settings")
            if isinstance(humanization, Mapping):
                raw = humanization.get("pacing_settings")
        return PacingSettings.from_dict(raw)

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def default_state(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "daily": {},
            "last_sent_at": 0.0,
            "cooldown_until": 0.0,
            "last_blocked_at": 0.0,
            "updated_at": 0.0,
        }

    def get_state(self, session_id: str, *, create: bool = False) -> dict[str, Any]:
        session_data = getattr(self.plugin, "session_data", None)
        if not isinstance(session_data, dict):
            return self.default_state()
        payload = session_data.get(session_id)
        if not isinstance(payload, dict):
            if not create:
                return self.default_state()
            payload = {}
            session_data[session_id] = payload
        state = payload.get(PACING_KEY)
        if not isinstance(state, dict):
            if not create:
                return self.default_state()
            state = self.default_state()
            payload[PACING_KEY] = state
        daily = state.get("daily")
        state["daily"] = daily if isinstance(daily, dict) else {}
        return state

    def _local_datetime(self, timestamp: float) -> datetime:
        tz = getattr(self.plugin, "timezone", None)
        try:
            return datetime.fromtimestamp(float(timestamp), tz=tz)
        except Exception:
            return datetime.fromtimestamp(float(timestamp))

    def _date_key(self, timestamp: float) -> str:
        return self._local_datetime(timestamp).strftime("%Y-%m-%d")

    def _last_proactive_at(self, session_id: str, state: Mapping[str, Any]) -> float:
        try:
            last_sent = float(state.get("last_sent_at", 0) or 0)
        except (TypeError, ValueError):
            last_sent = 0.0
        if last_sent > 0:
            return last_sent
        session_data = getattr(self.plugin, "session_data", None)
        payload = session_data.get(session_id) if isinstance(session_data, dict) else None
        if isinstance(payload, dict):
            conv_state = payload.get("conversation_state")
            if isinstance(conv_state, dict):
                try:
                    return float(conv_state.get("last_proactive_at", 0) or 0)
                except (TypeError, ValueError):
                    return 0.0
        return 0.0

    def daily_count(self, session_id: str, *, now: float | None = None) -> int:
        timestamp = float(now if now is not None else time.time())
        state = self.get_state(session_id)
        daily = state.get("daily")
        if not isinstance(daily, dict):
            return 0
        try:
            return max(0, int(daily.get(self._date_key(timestamp), 0) or 0))
        except (TypeError, ValueError):
            return 0

    # ------------------------------------------------------------------
    # 准入
    # ------------------------------------------------------------------
    def can_send_now(
        self,
        session_id: str,
        *,
        now: float | None = None,
        session_config: Mapping[str, Any] | None = None,
    ) -> tuple[bool, str, float]:
        """返回 ``(allowed, reason, next_delay_seconds)``。"""
        settings = self.get_settings(session_config)
        if not settings.enabled:
            return True, "disabled", 0.0

        current = float(now if now is not None else time.time())
        state = self.get_state(session_id)

        try:
            cooldown_until = float(state.get("cooldown_until", 0) or 0)
        except (TypeError, ValueError):
            cooldown_until = 0.0
        if cooldown_until > current:
            return False, "pacing_cooldown", max(60.0, cooldown_until - current)

        min_gap = max(0, int(settings.min_gap_minutes)) * 60
        last_proactive = self._last_proactive_at(session_id, state)
        if min_gap > 0 and last_proactive > 0:
            earliest = last_proactive + min_gap
            if current < earliest:
                return False, "pacing_min_gap", max(60.0, earliest - current)

        if settings.daily_limit > 0:
            count = self.daily_count(session_id, now=current)
            if count >= settings.daily_limit:
                next_day = (
                    self._local_datetime(current) + timedelta(days=1)
                ).replace(hour=0, minute=0, second=0, microsecond=0)
                return False, "pacing_daily_limit", max(
                    60.0, next_day.timestamp() - current
                )

        return True, "ok", 0.0

    # ------------------------------------------------------------------
    # 间隔退避
    # ------------------------------------------------------------------
    def interval_multiplier(
        self,
        session_id: str,
        session_config: Mapping[str, Any] | None = None,
    ) -> float:
        """连续未获回应时放大下一次间隔。"""
        settings = self.get_settings(session_config)
        if not settings.enabled or not settings.no_reply_backoff_enabled:
            return 1.0
        session_data = getattr(self.plugin, "session_data", None)
        payload = session_data.get(session_id) if isinstance(session_data, dict) else None
        unanswered = 0
        if isinstance(payload, dict):
            try:
                unanswered = max(0, int(payload.get("unanswered_count", 0) or 0))
            except (TypeError, ValueError):
                unanswered = 0
        if unanswered <= 0:
            return 1.0
        factor = max(1.0, float(settings.no_reply_backoff_factor))
        multiplier = factor ** unanswered
        return min(max(1.0, float(settings.no_reply_backoff_max)), multiplier)

    def earliest_next_at(
        self,
        session_id: str,
        *,
        now: float | None = None,
        session_config: Mapping[str, Any] | None = None,
    ) -> float:
        """返回下一次允许发送的最早时间戳（0 表示无限制）。"""
        settings = self.get_settings(session_config)
        if not settings.enabled:
            return 0.0
        current = float(now if now is not None else time.time())
        state = self.get_state(session_id)
        candidates: list[float] = []

        try:
            cooldown_until = float(state.get("cooldown_until", 0) or 0)
        except (TypeError, ValueError):
            cooldown_until = 0.0
        if cooldown_until > current:
            candidates.append(cooldown_until)

        min_gap = max(0, int(settings.min_gap_minutes)) * 60
        last_proactive = self._last_proactive_at(session_id, state)
        if min_gap > 0 and last_proactive > 0:
            candidates.append(last_proactive + min_gap)

        if settings.daily_limit > 0 and self.daily_count(
            session_id, now=current
        ) >= settings.daily_limit:
            next_day = (self._local_datetime(current) + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            candidates.append(next_day.timestamp())

        return max(candidates) if candidates else 0.0

    # ------------------------------------------------------------------
    # 记账
    # ------------------------------------------------------------------
    def record_sent(
        self, session_id: str, *, now: float | None = None
    ) -> None:
        timestamp = float(now if now is not None else time.time())
        state = self.get_state(session_id, create=True)
        state["last_sent_at"] = timestamp
        date_key = self._date_key(timestamp)
        daily = state.get("daily")
        if not isinstance(daily, dict):
            daily = {}
        try:
            daily[date_key] = max(0, int(daily.get(date_key, 0) or 0)) + 1
        except (TypeError, ValueError):
            daily[date_key] = 1
        if len(daily) > MAX_DAILY_KEYS:
            for stale_key in sorted(daily.keys())[:-MAX_DAILY_KEYS]:
                daily.pop(stale_key, None)
        state["daily"] = daily
        state["updated_at"] = timestamp

    def record_blocked(
        self,
        session_id: str,
        *,
        cooldown_seconds: float = 0.0,
        now: float | None = None,
    ) -> None:
        """守卫拦截后进入冷却；``cooldown_seconds<=0`` 时只记录时间。"""
        timestamp = float(now if now is not None else time.time())
        state = self.get_state(session_id, create=True)
        state["last_blocked_at"] = timestamp
        if cooldown_seconds > 0:
            until = timestamp + float(cooldown_seconds)
            try:
                current_until = float(state.get("cooldown_until", 0) or 0)
            except (TypeError, ValueError):
                current_until = 0.0
            state["cooldown_until"] = max(current_until, until)
        state["updated_at"] = timestamp

    def reset_cooldown(self, session_id: str) -> None:
        state = self.get_state(session_id, create=True)
        state["cooldown_until"] = 0.0

    # ------------------------------------------------------------------
    # 快照
    # ------------------------------------------------------------------
    def snapshot(
        self,
        session_id: str,
        session_config: Mapping[str, Any] | None = None,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        settings = self.get_settings(session_config)
        timestamp = float(now if now is not None else time.time())
        state = self.get_state(session_id)
        allowed, reason, delay = self.can_send_now(
            session_id, now=timestamp, session_config=session_config
        )
        return {
            "enabled": settings.enabled,
            "min_gap_minutes": settings.min_gap_minutes,
            "daily_limit": settings.daily_limit,
            "daily_count": self.daily_count(session_id, now=timestamp),
            "last_sent_at": float(state.get("last_sent_at", 0) or 0),
            "cooldown_until": float(state.get("cooldown_until", 0) or 0),
            "interval_multiplier": round(
                self.interval_multiplier(session_id, session_config), 3
            ),
            "can_send_now": allowed,
            "reason": reason,
            "next_delay_seconds": int(delay),
        }


__all__ = ["PACING_KEY", "PacingService"]
