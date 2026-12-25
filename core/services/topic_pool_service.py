"""话题角度池服务：每轮抽候选角度、发送后记录已用角度。

状态保存在 ``session_data[umo]["topic_pool"]``：
- ``used``: ``{角度 id: 最近使用时间戳}``，用于冷却与轮换；
- ``last_candidates``: 上一轮给出的候选角度 id，供发送后回填已用记录；
- ``last_blocked_at``: 最近一次因八股被守卫拦截的时间，用于给下一轮加提示。

本服务只负责「给候选 + 记账」，不直接改写提示词模板；提示词注入由
``core/features/topic_pool_feature.py`` 与 ``llm_service`` 完成。
"""

from __future__ import annotations

import random
import time
from collections.abc import Mapping, Sequence
from typing import Any

from astrbot.api import logger

from ..domain.humanization import TopicPoolSettings
from ..domain.topic_pool import (
    BUILTIN_ANGLES,
    TopicAngle,
    format_candidates_block,
    match_angle,
    merge_angles,
    parse_custom_angles,
    prune_used,
    select_candidates,
)

TOPIC_POOL_KEY = "topic_pool"
STATE_VERSION = 1
USED_KEEP_SECONDS = 30 * 86400


class TopicPoolService:
    """话题角度池服务。"""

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
    ) -> TopicPoolSettings:
        raw: Any = None
        if isinstance(session_config, Mapping):
            humanization = session_config.get("humanization_settings")
            if isinstance(humanization, Mapping):
                raw = humanization.get("topic_pool_settings")
        if not isinstance(raw, Mapping):
            humanization = self.get_private_settings().get("humanization_settings")
            if isinstance(humanization, Mapping):
                raw = humanization.get("topic_pool_settings")
        return TopicPoolSettings.from_dict(raw)

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def default_state(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "used": {},
            "last_candidates": [],
            "last_picked": "",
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
        state = payload.get(TOPIC_POOL_KEY)
        if not isinstance(state, dict):
            if not create:
                return self.default_state()
            state = self.default_state()
            payload[TOPIC_POOL_KEY] = state
        used = state.get("used")
        state["used"] = used if isinstance(used, dict) else {}
        candidates = state.get("last_candidates")
        state["last_candidates"] = (
            [str(item) for item in candidates] if isinstance(candidates, list) else []
        )
        return state

    # ------------------------------------------------------------------
    # 角度池
    # ------------------------------------------------------------------
    def angles(self, settings: TopicPoolSettings | None = None) -> list[TopicAngle]:
        settings = settings or self.get_settings()
        custom = parse_custom_angles(settings.custom_topics)
        return merge_angles(custom, BUILTIN_ANGLES)

    def _angle_by_id(self, angle_id: str, angles: Sequence[TopicAngle]) -> TopicAngle | None:
        for angle in angles:
            if angle.id == angle_id:
                return angle
        return None

    # ------------------------------------------------------------------
    # 抽取候选
    # ------------------------------------------------------------------
    def pick(
        self,
        session_id: str,
        session_config: Mapping[str, Any] | None = None,
        *,
        now: float | None = None,
        rng: random.Random | None = None,
        intent: str = "",
    ) -> dict[str, Any]:
        """抽取本轮候选角度，并返回可直接注入提示词的文本块。"""
        settings = self.get_settings(session_config)
        if not settings.enabled:
            return {"enabled": False, "candidates": [], "block": "", "ids": []}

        timestamp = float(now if now is not None else time.time())
        angles = self.angles(settings)
        state = self.get_state(session_id, create=True)
        used = prune_used(state.get("used"), now=timestamp, keep_seconds=USED_KEEP_SECONDS)
        state["used"] = used

        candidates = select_candidates(
            angles,
            used,
            now=timestamp,
            count=settings.candidate_count,
            cooldown_hours=settings.cooldown_hours,
            rng=rng,
        )
        recent_labels: list[str] = []
        for angle_id, last_used in sorted(
            used.items(), key=lambda item: float(item[1] or 0), reverse=True
        ):
            angle = self._angle_by_id(angle_id, angles)
            if angle is not None:
                recent_labels.append(angle.label)
            if len(recent_labels) >= 6:
                break

        block = format_candidates_block(
            candidates, recent_labels=recent_labels, intent=intent
        )
        state["last_candidates"] = [angle.id for angle in candidates]
        state["updated_at"] = timestamp

        logger.info(
            f"[主动消息] 本轮候选话题角度："
            f"{'、'.join(angle.label for angle in candidates) or '（无）'}喵。"
        )
        return {
            "enabled": True,
            "candidates": candidates,
            "ids": [angle.id for angle in candidates],
            "block": block,
            "recent_labels": recent_labels,
        }

    # ------------------------------------------------------------------
    # 发送后记账
    # ------------------------------------------------------------------
    def record_sent(
        self,
        session_id: str,
        text: str,
        *,
        session_config: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> str:
        """发送成功后把本轮实际用到的角度记为已用，返回角度 id（无则空串）。"""
        settings = self.get_settings(session_config)
        if not settings.enabled:
            return ""
        timestamp = float(now if now is not None else time.time())
        state = self.get_state(session_id, create=True)
        angles = self.angles(settings)
        candidate_ids = state.get("last_candidates") or []
        candidates = [
            angle
            for angle in (self._angle_by_id(str(item), angles) for item in candidate_ids)
            if angle is not None
        ]
        matched = match_angle(text, candidates)
        used = state.get("used")
        if not isinstance(used, dict):
            used = {}
        if matched is not None:
            used[matched.id] = timestamp
            state["last_picked"] = matched.id
            logger.debug(f"[主动消息] 本轮话题角度记为「{matched.label}」喵。")
        # 发送成功后清空上一轮候选与拦截标记，避免后续跳过话题池时误记账，
        # 也避免一次拦截在 12 小时内反复把健康会话强制打回 fresh_start。
        state["last_candidates"] = []
        state["last_blocked_at"] = 0.0
        state["used"] = prune_used(
            used, now=timestamp, keep_seconds=USED_KEEP_SECONDS
        )
        state["updated_at"] = timestamp
        return matched.id if matched is not None else ""

    def clear_candidates(self, session_id: str) -> None:
        """本轮跳过话题池时清空遗留候选，防止发送后误归因到旧候选。"""
        state = self.get_state(session_id, create=False)
        if state.get("last_candidates"):
            state["last_candidates"] = []

    def record_blocked(
        self, session_id: str, *, now: float | None = None
    ) -> None:
        """记录一次「因八股被守卫拦截」，供下一轮提示词加约束。"""
        timestamp = float(now if now is not None else time.time())
        state = self.get_state(session_id, create=True)
        state["last_blocked_at"] = timestamp
        state["updated_at"] = timestamp

    def recently_blocked(
        self, session_id: str, *, now: float | None = None, within_seconds: float = 12 * 3600
    ) -> bool:
        state = self.get_state(session_id)
        try:
            blocked_at = float(state.get("last_blocked_at", 0) or 0)
        except (TypeError, ValueError):
            return False
        if blocked_at <= 0:
            return False
        timestamp = float(now if now is not None else time.time())
        return 0 <= (timestamp - blocked_at) <= float(within_seconds)

    # ------------------------------------------------------------------
    # 快照（管理端/调试）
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
        used = state.get("used") if isinstance(state.get("used"), dict) else {}
        angles = self.angles(settings)
        recent = [
            {
                "id": angle_id,
                "label": (self._angle_by_id(str(angle_id), angles) or TopicAngle(
                    str(angle_id), str(angle_id), ""
                )).label,
                "at": float(at or 0),
                "age_hours": round(max(0.0, timestamp - float(at or 0)) / 3600, 2),
            }
            for angle_id, at in sorted(
                used.items(), key=lambda item: float(item[1] or 0), reverse=True
            )
            if float(at or 0) > 0
        ]
        return {
            "enabled": settings.enabled,
            "candidate_count": settings.candidate_count,
            "cooldown_hours": settings.cooldown_hours,
            "angle_total": len(angles),
            "last_candidates": list(state.get("last_candidates") or []),
            "last_picked": str(state.get("last_picked") or ""),
            "recent_used": recent[:8],
            "last_blocked_at": float(state.get("last_blocked_at", 0) or 0),
        }


__all__ = ["TOPIC_POOL_KEY", "TopicPoolService"]
