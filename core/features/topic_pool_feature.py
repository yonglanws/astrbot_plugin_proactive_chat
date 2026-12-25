"""PLAN 阶段前置功能：为这一轮抽取候选话题角度。

跑在 ``PlanStage``（priority=10）之前，让 planner 与最终提示词都能看到
本轮候选角度；同时把「上一轮因八股被拦截」的事实带进提示词。
"""

from __future__ import annotations

from astrbot.api import logger

from ..domain.domain_enums import HookPoint, StageResult
from ..pipeline.stage_protocol import BaseStage

FORMULA_WARNING_TEXT = (
    "上一轮主动消息因为句式八股（回忆对方开场 / 自述后查岗 / 催吃饭睡觉）"
    "被拦下没有发出。本轮必须换一个全新的角度和句式，"
    "不要重复任何一句式骨架。"
)


class TopicPoolStage(BaseStage):
    """候选话题角度抽取阶段。"""

    name = "topic_pool_stage"
    hook = HookPoint.PLAN
    priority = 5

    def __init__(self, orchestrator) -> None:
        self.orchestrator = orchestrator

    async def handle(self, ctx) -> StageResult:
        plugin = self.orchestrator.plugin
        service = getattr(plugin, "topic_pool_service", None)
        if service is None:
            return StageResult.CONTINUE

        session_id = ctx.session_id
        session_config = plugin.config_service.get_session_config(session_id) or {}
        extra = ctx.extra or {}
        intent = str(extra.get("intent") or "")
        unanswered_count = int(getattr(ctx, "unanswered_count", 0) or 0)
        hum = extra.get("humanization") or {}
        conv_mem = hum.get("conversation_memory") or {} if isinstance(hum, dict) else {}
        user_open_loops = int(conv_mem.get("user_open_loop_count", 0) or 0)

        from ..domain.texting_style import should_skip_topic_pool
        from .plan_feature import ensure_continuity_decision

        continuity = ensure_continuity_decision(plugin, ctx)
        skip_by_continuity = bool(
            isinstance(continuity, dict) and continuity.get("skip_topic_pool")
        )

        if skip_by_continuity or should_skip_topic_pool(
            unanswered_count=unanswered_count,
            user_open_loop_count=user_open_loops,
            intent=intent,
        ):
            extra["topic_candidates"] = ""
            extra["topic_candidate_ids"] = []
            clear_fn = getattr(service, "clear_candidates", None)
            if callable(clear_fn):
                try:
                    clear_fn(session_id)
                except Exception:
                    pass
            try:
                if service.recently_blocked(session_id):
                    humanization = extra.get("humanization")
                    if not isinstance(humanization, dict):
                        humanization = {}
                    humanization["formula_warning"] = FORMULA_WARNING_TEXT
                    extra["humanization"] = humanization
            except Exception:
                pass
            return StageResult.CONTINUE

        try:
            lock = getattr(plugin, "data_lock", None)
            if lock is not None:
                async with lock:
                    result = service.pick(
                        session_id, session_config, intent=intent
                    )
            else:
                result = service.pick(session_id, session_config, intent=intent)
        except Exception as e:  # 话题池失败不应阻断主流程
            logger.warning(f"[主动消息] 抽取候选话题角度失败喵，已降级: {e}")
            return StageResult.CONTINUE

        ctx.extra["topic_candidates"] = result.get("block", "")
        ctx.extra["topic_candidate_ids"] = result.get("ids", [])

        try:
            if service.recently_blocked(session_id):
                humanization = ctx.extra.get("humanization")
                if not isinstance(humanization, dict):
                    humanization = {}
                humanization["formula_warning"] = FORMULA_WARNING_TEXT
                ctx.extra["humanization"] = humanization
                logger.info("[主动消息] 上一轮因八股被拦，本轮已追加换角度提示喵。")
        except Exception as e:
            logger.debug(f"[主动消息] 读取八股拦截记录失败喵: {e}")

        return StageResult.CONTINUE


class TopicPoolFeature:
    """PLAN 阶段功能（候选话题角度）。"""

    name = "topic_pool_feature"

    def __init__(self, orchestrator) -> None:
        self.orchestrator = orchestrator

    def register(self, registry) -> None:
        registry.add_stage(
            hook=HookPoint.PLAN, stage=TopicPoolStage(self.orchestrator), priority=5
        )
