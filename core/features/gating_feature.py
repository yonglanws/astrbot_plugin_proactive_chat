"""GATE 阶段默认功能：私聊准入、未回复上限与互动强度概率判定。"""

from __future__ import annotations

import asyncio
import random
import time
from datetime import datetime, timedelta
from typing import Any

from astrbot.api import logger

from ..domain.domain_enums import HookPoint, StageResult, TriggerSource
from ..pipeline.stage_protocol import BaseStage


def _safe_non_negative_int(value: Any, default: int) -> int:
    """安全将配置或计数转为非负整数。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _seconds_until_quiet_ends(quiet_hours_str: str, tz: Any) -> int:
    """计算距离免打扰时段结束的秒数（含 1~5 分钟抖动）。"""
    try:
        start_str, end_str = str(quiet_hours_str).split("-")
        start_hour, end_hour = int(start_str), int(end_str)
    except (ValueError, TypeError):
        return 3600

    if start_hour == end_hour or not (0 <= end_hour <= 24) or not (0 <= start_hour <= 24):
        return 3600

    now = datetime.now(tz) if tz else datetime.now()
    if end_hour == 24:
        end_dt = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    elif start_hour <= end_hour:
        end_dt = now.replace(hour=end_hour, minute=0, second=0, microsecond=0)
        if end_dt <= now:
            end_dt += timedelta(days=1)
    else:
        end_dt = now.replace(hour=end_hour, minute=0, second=0, microsecond=0)
        if now.hour >= start_hour or end_dt <= now:
            end_dt += timedelta(days=1)

    remaining = max(60, int((end_dt - now).total_seconds()))
    return remaining + random.randint(60, 300)


class GatingStage(BaseStage):
    """准入校验阶段。"""

    name = "gating_stage"
    hook = HookPoint.GATE
    priority = 10

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    async def handle(self, ctx) -> StageResult:
        """执行准入校验：免打扰 / 会话禁用 / 未回复上限。

        不满足条件时按原因记录日志并中止流水线（RESCHEDULE 或 STOP）。
        """
        plugin = self.orchestrator.plugin
        session_id = ctx.session_id

        is_allowed, block_reason = await self.orchestrator.is_chat_allowed(
            session_id, ctx.trigger
        )
        if not is_allowed:
            # 免打扰、会话禁用、配置缺失等应重新调度；其余原因统一提示。
            if block_reason == "not_private":
                logger.info(
                    f"[主动消息] {session_id} 不是私聊会话，跳过并终止喵。"
                )
                ctx.abort(block_reason)
                return StageResult.STOP
            if block_reason == "quiet_hours":
                cfg = plugin.config_service.get_session_config(session_id) or {}
                quiet_str = str(
                    (cfg.get("schedule_settings") or {}).get("quiet_hours", "1-7")
                    or "1-7"
                )
                ctx.extra["retry_after_seconds"] = _seconds_until_quiet_ends(
                    quiet_str, getattr(plugin, "timezone", None)
                )
                logger.info("[主动消息] 当前为免打扰时段，跳过并重新调度喵。")
            elif block_reason == "session_disabled":
                logger.info(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 已被禁用，跳过并重新调度喵。"
                )
            elif block_reason == "session_config_missing":
                logger.info(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 未命中有效会话配置，跳过并重新调度喵。"
                )
            else:
                logger.info(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 当前不满足触发条件（原因: {block_reason}），跳过并重新调度喵。"
                )
            ctx.abort(block_reason)
            return StageResult.RESCHEDULE

        session_config = plugin.config_service.get_session_config(session_id)
        if not session_config:
            # 配置缺失：终止本次流程，不再重调度。
            ctx.abort("session_config_missing")
            return StageResult.STOP

        schedule_conf = session_config.get("schedule_settings", {})
        in_cooldown = getattr(plugin.scheduler_service, "is_in_cooldown", None)
        remaining_fn = getattr(plugin.scheduler_service, "cooldown_remaining", None)

        # 在锁内原子检查暂停状态、负反馈冷却与未回复上限，避免并发消息与判定交错。
        async with plugin.data_lock:
            # 已暂停的会话不再发送任何主动消息；手动触发也不例外。
            # 只有用户发来新消息（event_handlers 清除暂停）或管理端显式恢复后才会继续。
            if plugin.scheduler_service.is_session_paused(session_id):
                logger.info(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} "
                    f"处于未回复暂停中，等待用户重新开启话题，跳过本次触发喵。"
                )
                ctx.abort("proactive_paused")
                return StageResult.STOP

            # 负反馈冷却：用户明确说过“别发了/在忙”后，冷却期内不主动。
            if callable(in_cooldown) and in_cooldown(session_id):
                remaining = (
                    int(remaining_fn(session_id)) if callable(remaining_fn) else 3600
                )
                ctx.extra["retry_after_seconds"] = max(60, remaining)
                logger.info(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} "
                    f"处于负反馈冷却中，约 {max(1, remaining // 60)} 分钟后才会再次尝试喵。"
                )
                ctx.abort("negative_cooldown")
                return StageResult.RESCHEDULE

            unanswered_count = _safe_non_negative_int(
                plugin.session_data.get(session_id, {}).get("unanswered_count", 0), 0
            )
            max_unanswered = _safe_non_negative_int(
                schedule_conf.get("max_unanswered_times", 4), 4
            )
            if max_unanswered > 0 and unanswered_count >= max_unanswered:
                logger.info(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} "
                    f"的未回复次数 ({unanswered_count}) 已达到上限 ({max_unanswered})，"
                    f"临时停用该会话的主动消息，直到用户再次发来消息喵。"
                )
                await plugin.scheduler_service.pause_session(
                    session_id,
                    threshold=max_unanswered,
                    unanswered_count=unanswered_count,
                )
                ctx.abort("proactive_paused")
                return StageResult.STOP

            ctx.unanswered_count = unanswered_count

            # 作息节律：非手动触发时，避免在对方不活跃或今日预算已用完时发送。
            rhythm_service = getattr(plugin, "rhythm_service", None)
            if rhythm_service is not None and ctx.trigger is not TriggerSource.MANUAL:
                allowed, rhythm_reason, delay = rhythm_service.can_send_now(
                    session_id,
                    now=time.time(),
                    schedule_conf=schedule_conf,
                    session_config=session_config,
                )
                ctx.extra["rhythm"] = rhythm_service.snapshot(
                    session_id, session_config=session_config
                )
                if not allowed:
                    retry_after = int(max(60, delay))
                    ctx.extra["retry_after_seconds"] = retry_after
                    logger.info(
                        f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} "
                        f"当前不在适合发送的作息窗口（{rhythm_reason}），"
                        f"约 {max(1, retry_after // 60)} 分钟后重试喵。"
                    )
                    ctx.abort(f"rhythm_{rhythm_reason}")
                    return StageResult.RESCHEDULE

            # 节奏控制：最小间隔 / 每日上限 / 八股冷却。比作息更严格的一侧生效。
            pacing_service = getattr(plugin, "pacing_service", None)
            if pacing_service is not None and ctx.trigger is not TriggerSource.MANUAL:
                try:
                    pacing_allowed, pacing_reason, pacing_delay = (
                        pacing_service.can_send_now(
                            session_id,
                            now=time.time(),
                            session_config=session_config,
                        )
                    )
                except Exception as e:
                    logger.debug(f"[主动消息] 节奏准入检查失败喵，按放行处理: {e}")
                    pacing_allowed, pacing_reason, pacing_delay = True, "", 0.0
                if not pacing_allowed:
                    retry_after = int(max(60, pacing_delay))
                    ctx.extra["retry_after_seconds"] = retry_after
                    logger.info(
                        f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} "
                        f"节奏控制未放行（{pacing_reason}），"
                        f"约 {max(1, retry_after // 60)} 分钟后重试喵。"
                    )
                    ctx.abort(pacing_reason)
                    return StageResult.RESCHEDULE

            # 人格精力：低精力时降低本轮主动概率，但手动触发不受影响。
            probability_multiplier = 1.0
            if rhythm_service is not None and ctx.trigger is not TriggerSource.MANUAL:
                try:
                    probability_multiplier *= (
                        rhythm_service.circadian_probability_multiplier(
                            session_id,
                            now=time.time(),
                            session_config=session_config,
                        )
                    )
                except Exception as e:
                    logger.debug(f"[主动消息] 计算昼夜概率系数失败喵: {e}")

            persona_service = getattr(plugin, "persona_state_service", None)
            if persona_service is not None and ctx.trigger is not TriggerSource.MANUAL:
                try:
                    persona_snapshot = persona_service.snapshot(
                        session_id, session_config=session_config
                    )
                    ctx.extra["persona"] = persona_snapshot
                    probability_multiplier *= float(
                        persona_snapshot.get("probability_multiplier", 1.0) or 1.0
                    )
                except Exception as e:
                    logger.debug(f"[主动消息] 读取人格状态失败喵: {e}")

            # 互动强度概率判定：手动触发永远放行，但仍要生成强度快照供
            # 提示词占位符使用；自动触发可按配置关闭强度修正。
            intensity_service = getattr(plugin, "intensity_service", None)
            if intensity_service is not None:
                intensity_settings = intensity_service.get_settings(session_config)
                if ctx.trigger is TriggerSource.MANUAL:
                    try:
                        snapshot = intensity_service.evaluate(
                            session_id, session_config
                        )
                        snapshot["will_send"] = True
                        snapshot["skip_reason"] = "manual_trigger"
                        snapshot["retry_after_seconds"] = 0
                        ctx.extra["intensity"] = snapshot
                    except Exception as e:
                        logger.debug(
                            f"[主动消息] 手动触发时读取互动强度失败喵: {e}"
                        )
                elif intensity_settings.enabled and (
                    ctx.trigger is not TriggerSource.AUTO_TRIGGER
                    or intensity_settings.apply_to_auto_trigger
                ):
                    will_send, snapshot = intensity_service.decide(
                        session_id,
                        session_config,
                        trigger=ctx.trigger.value,
                        probability_multiplier=probability_multiplier,
                    )
                    ctx.extra["intensity"] = snapshot
                    if not will_send:
                        retry_after = snapshot.get("retry_after_seconds") or 300
                        logger.info(
                            f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} "
                            f"互动强度 {snapshot['score']}/100（{snapshot['tier_label']}），"
                            f"触发概率 {snapshot['probability_percent']}%，本次随机值 "
                            f"{snapshot.get('roll')} 未命中，将在约 "
                            f"{max(1, int(retry_after) // 60)} 分钟后重新判定喵。"
                        )
                        ctx.extra["retry_after_seconds"] = retry_after
                        ctx.abort("intensity_probability_skip")
                        return StageResult.RESCHEDULE
                    logger.info(
                        f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} "
                        f"互动强度 {snapshot['score']}/100（{snapshot['tier_label']}），"
                        f"触发概率 {snapshot['probability_percent']}%，本次命中，继续生成喵。"
                    )
                else:
                    # 强度调节关闭 / 自动触发不参与概率判定时，仍生成一份只读
                    # 快照，保证 {{intensity_score}} 等占位符不会变成空字符串。
                    try:
                        ctx.extra["intensity"] = intensity_service.evaluate(
                            session_id, session_config
                        )
                    except Exception as e:
                        logger.debug(
                            f"[主动消息] 读取互动强度快照失败喵: {e}"
                        )

        logger.info(
            f"[主动消息] 开始生成第 {unanswered_count + 1} 次主动消息喵，当前未回复次数: {unanswered_count} 次喵。"
        )
        # 遥测启用时上报“主动任务已开始”。
        if plugin.telemetry and plugin.telemetry.enabled:
            plugin._track_task(
                asyncio.create_task(
                    plugin.telemetry.track_feature(
                        "proactive_task_started",
                        {
                            "session_type": session_config.get(
                                "_session_type", "unknown"
                            ),
                            "unanswered_count": unanswered_count,
                        },
                    )
                )
            )
        return StageResult.CONTINUE


class GatingFeature:
    """GATE 阶段功能。"""

    name = "gating_feature"

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    def register(self, registry) -> None:
        registry.add_stage(
            hook=HookPoint.GATE, stage=GatingStage(self.orchestrator), priority=10
        )
