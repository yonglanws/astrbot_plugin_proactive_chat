"""PLAN 阶段：可选的 planner 多阶段生成。"""

from __future__ import annotations

from typing import Any

from astrbot.api import logger

from ..domain.domain_enums import HookPoint, StageResult
from ..pipeline.stage_protocol import BaseStage
from ..services.guard_service import get_recent_proactive_steering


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
    from ..domain.content_text import strip_sticker_tags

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

    # 真实最近对话放在靠前位置，确保绝不会被后面的候选/记忆块截断。
    history = extra.get("history") or []
    recent = []
    for item in list(history)[-5:]:
        if isinstance(item, dict):
            role = item.get("role", "unknown")
            content = str(item.get("content") or "").strip()
        else:
            role = getattr(item, "role", "unknown")
            content = str(getattr(item, "content", "") or "").strip()
        content = strip_sticker_tags(content).strip()
        if content:
            recent.append(f"{role}: {content[:80]}")
    if recent:
        lines.append("最近对话：\n" + "\n".join(recent))

    recent_proactive = humanization.get("recent_proactive_texts") or []
    if recent_proactive:
        proactive_lines = [
            f"- {strip_sticker_tags(str(item)).strip()[:60]}"
            for item in list(recent_proactive)[-3:]
            if strip_sticker_tags(str(item or "")).strip()
        ]
        if proactive_lines:
            lines.append(
                "最近已发主动消息（换个新点子，别续写前面的事，也别复用开头词）：\n"
                + "\n".join(proactive_lines)
            )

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
