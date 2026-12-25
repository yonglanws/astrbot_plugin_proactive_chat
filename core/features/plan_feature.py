"""PLAN 阶段：可选的 planner 多阶段生成。"""

from __future__ import annotations

from typing import Any

from astrbot.api import logger

from ..domain.domain_enums import HookPoint, StageResult
from ..pipeline.stage_protocol import BaseStage
from ..services.guard_service import get_recent_proactive_steering


def ensure_continuity_decision(plugin: Any, ctx: Any) -> dict[str, Any] | None:
    """幂等计算本轮情境化关联策略，并写回 ctx.extra 与 humanization。

    同时供 TopicPoolStage（priority=5）与 PlanStage（priority=10）调用，
    确保话题池能据此决定是否跳过随机选题卡。
    """
    extra = ctx.extra
    if not isinstance(extra, dict):
        return None
    humanization = extra.get("humanization")
    if not isinstance(humanization, dict):
        humanization = {}
        extra["humanization"] = humanization
    existing = humanization.get("continuity")
    if isinstance(existing, dict) and existing.get("mode"):
        extra.setdefault("continuity_mode", existing["mode"])
        extra.setdefault("continuity_next_streak", existing.get("next_streak", 0))
        return existing

    try:
        import time as _time
        from ..domain.continuity import (
            CONTINUITY_STREAK_KEY,
            choose_continuity_mode,
            extract_recent_chat_excerpt,
            extract_user_only_texts,
        )
        from ..domain.texting_style import detect_user_emotion

        steering = get_recent_proactive_steering(plugin, ctx.session_id)
        for key, value in steering.items():
            humanization.setdefault(key, value)

        state_snap = humanization.get("conversation_state") or {}
        rhythm_snap = humanization.get("rhythm") or {}
        conv_mem_snap = humanization.get("conversation_memory") or {}
        last_user_at = float(
            state_snap.get("last_user_at") or rhythm_snap.get("last_user_at") or 0.0
        )
        last_proactive_at = float(
            state_snap.get("last_proactive_at")
            or rhythm_snap.get("last_proactive_at")
            or 0.0
        )
        recent_chat_lines = extract_recent_chat_excerpt(
            history=extra.get("history") or (),
            platform_context=str(extra.get("platform_context") or ""),
            limit=6,
        )
        recent_user_only = extract_user_only_texts(
            recent_chat_lines,
            persona_name=str(humanization.get("persona_name") or ""),
            limit=2,
        )
        user_emotion = str(
            humanization.get("user_emotion") or detect_user_emotion(recent_user_only) or ""
        )
        if user_emotion:
            humanization.setdefault("user_emotion", user_emotion)
        sd_entry = (getattr(plugin, "session_data", None) or {}).get(ctx.session_id, {})
        streak = (
            int(sd_entry.get(CONTINUITY_STREAK_KEY, 0) or 0)
            if isinstance(sd_entry, dict)
            else 0
        )
        topic_pool = getattr(plugin, "topic_pool_service", None)
        recently_blocked = False
        if topic_pool is not None and callable(getattr(topic_pool, "recently_blocked", None)):
            try:
                recently_blocked = bool(topic_pool.recently_blocked(ctx.session_id))
            except Exception:
                recently_blocked = False
        guard_svc = getattr(plugin, "guard_service", None)
        if (
            last_proactive_at <= 0
            and guard_svc is not None
            and callable(getattr(guard_svc, "formula_history", None))
        ):
            try:
                fh = guard_svc.formula_history(ctx.session_id)
                if fh and isinstance(fh[-1][1], (int, float)) and fh[-1][1] > 0:
                    last_proactive_at = float(fh[-1][1])
            except Exception:
                pass
        decision = choose_continuity_mode(
            now=_time.time(),
            last_user_at=last_user_at,
            last_proactive_at=last_proactive_at,
            has_recent_proactive=bool(humanization.get("recent_proactive_texts")),
            recent_chat_texts=recent_chat_lines,
            user_open_loop_count=int(conv_mem_snap.get("user_open_loop_count", 0) or 0),
            continuity_streak=streak,
            unanswered_count=int(getattr(ctx, "unanswered_count", 0) or 0),
            intent=str(extra.get("intent") or humanization.get("intent") or ""),
            recently_blocked=recently_blocked,
            user_emotion=user_emotion,
        )
        result = decision.as_dict()
        humanization["continuity"] = result
        extra["continuity_mode"] = decision.mode
        extra["continuity_next_streak"] = decision.next_streak
        logger.info(
            f"[主动消息] 关联策略：{decision.label}（{decision.reason}，streak→{decision.next_streak}）喵。"
        )
        return result
    except Exception as e:
        logger.debug(f"[主动消息] 计算关联策略失败，按默认处理喵: {e}")
        return None


class PlanStage(BaseStage):
    """在写作前生成一轮简短计划。"""

    name = "plan_stage"
    hook = HookPoint.PLAN
    priority = 10

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    async def handle(self, ctx) -> StageResult:
        plugin = self.orchestrator.plugin
        steering = get_recent_proactive_steering(plugin, ctx.session_id)
        humanization = ctx.extra.get("humanization")
        if not isinstance(humanization, dict):
            humanization = {}
        for key, value in steering.items():
            humanization.setdefault(key, value)
        ctx.extra["humanization"] = humanization

        session_config = plugin.config_service.get_session_config(ctx.session_id) or {}
        ensure_continuity_decision(plugin, ctx)

        planner = getattr(plugin, "planner_service", None)
        if planner is None:
            return StageResult.CONTINUE

        context_text = build_generation_context(ctx)
        try:
            plan = await planner.plan(
                ctx.session_id,
                context_text=context_text,
                session_config=session_config,
            )
        except Exception as e:
            logger.warning(f"[主动消息] planner 阶段异常，已降级喵: {e}")
            plan = None

        if plan:
            ctx.extra["plan"] = plan
            humanization = ctx.extra.get("humanization")
            if not isinstance(humanization, dict):
                humanization = {}
            humanization["plan"] = plan
            ctx.extra["humanization"] = humanization
            logger.info(
                f"[主动消息] 已注入 planner 计划：{plan.get('topic') or plan.get('goal') or ''}喵。"
            )
        return StageResult.CONTINUE


class PlanFeature:
    """PLAN 阶段功能。"""

    name = "plan_feature"

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    def register(self, registry) -> None:
        registry.add_stage(
            hook=HookPoint.PLAN, stage=PlanStage(self.orchestrator), priority=10
        )


_MAX_GENERATION_CONTEXT_CHARS = 1500


def build_generation_context(ctx: Any) -> str:
    """把最近对话、关系状态、意图、记忆、话题账本与候选角度压成规划上下文。

    重点：优先保留「最近对话」与「最近已发主动消息」，防止总长度截断把真实语境切掉。
    """
    extra = ctx.extra or {}
    humanization = extra.get("humanization") or {}
    lines: list[str] = []

    intent_label = humanization.get("intent_label")
    if intent_label:
        lines.append(f"本轮意图：{intent_label}")
    state = humanization.get("conversation_state") or {}
    if state.get("state_label"):
        lines.append(f"关系状态：{state['state_label']}")
    persona = humanization.get("persona") or {}
    if persona.get("enabled"):
        lines.append(
            f"当前状态：{persona.get('mood_label', '平静')}，"
            f"精力 {persona.get('energy_percent', 60)}%，"
            f"{persona.get('activity', '日常')}"
        )
    conv_mem = humanization.get("conversation_memory") or {}
    profile_summary = str(conv_mem.get("profile_summary") or "").strip()
    if profile_summary:
        lines.append(f"对方说话习惯：{profile_summary}")
    if humanization.get("last_proactive_had_question"):
        lines.append(
            "问句交替要求：上一条主动消息已经提问或反问过，本轮严禁再以问句或问号收尾。"
        )

    # 真实最近对话放在靠前位置，兼容 platform_message_history 与 conversation_history 两种模式，
    # 确保绝不会被后面的候选/记忆块截断。
    from ..domain.continuity import extract_recent_chat_excerpt

    continuity = humanization.get("continuity") or {}
    if isinstance(continuity, dict) and continuity.get("prompt_note"):
        lines.append(str(continuity["prompt_note"]))

    recent = extract_recent_chat_excerpt(
        history=extra.get("history") or (),
        platform_context=str(extra.get("platform_context") or ""),
        limit=6,
        max_line_chars=85,
    )
    if recent:
        lines.append("最近对话：\n" + "\n".join(recent))

    recent_proactive = humanization.get("recent_proactive_texts") or []
    if recent_proactive:
        import time as _time
        from ..domain.continuity import format_recent_proactive_context
        from ...utils.time_utils import format_relative_gap

        proactive_lines = [
            f"- {item}"
            for item in format_recent_proactive_context(
                recent_proactive,
                timestamps=humanization.get("recent_proactive_timestamps") or (),
                now=_time.time(),
                format_gap=format_relative_gap,
                limit=3,
            )
        ]
        if proactive_lines:
            mode = str(continuity.get("mode") or "") if isinstance(continuity, dict) else ""
            if mode == "echo_proactive":
                header = "最近已发主动消息（可自然推进其中最新一条，别原话复述，也别复用开头词）："
            elif mode == "soft_bridge":
                header = "最近已发主动消息（可借氛围/状态轻轻过渡，别硬扯也别复用开头词）："
            else:
                header = "最近已发主动消息（避免原样重复和复用开头词）："
            lines.append(header + "\n" + "\n".join(proactive_lines))

    system_prompt = str(extra.get("system_prompt") or "").strip()
    if system_prompt:
        lines.append(f"当前人格设定摘要：\n{system_prompt[:240]}")
    topic_context = str(extra.get("topic_context") or "").strip()
    if topic_context:
        lines.append(f"话题账本：\n{topic_context[:220]}")
    memory_context = str(extra.get("memory_context") or "").strip()
    if memory_context:
        lines.append(f"长期记忆：\n{memory_context[:220]}")
    topic_candidates = str(extra.get("topic_candidates") or "").strip()
    if topic_candidates:
        lines.append(f"本轮候选话题角度：\n{topic_candidates[:300]}")
    return "\n".join(lines)[:_MAX_GENERATION_CONTEXT_CHARS]
