"""LLM 调用与提示词构建服务。

由旧 core/llm_adapter.py 的提示词与 Provider 调用逻辑等价搬迁而来。
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from astrbot.api import logger

from ...utils.time_utils import format_current_time, format_relative_gap
from ..adapters.astrbot_event import dispatch_event_hook
from ..adapters.astrbot_provider import build_provider_request, invoke_provider

try:  # pragma: no cover - 取决于 AstrBot 版本
    from astrbot.core.star.star_handler import EventType
except ImportError:  # pragma: no cover
    EventType = None  # type: ignore[assignment]

DEFAULT_PROACTIVE_PROMPT = (
    "（此刻 {{current_time}}，你想起对方，在 QQ/微信里随手发条私聊。）\n\n"
    "像真人打字，不像写小作文：\n"
    "- 按下面给你的「这一条节奏」去发，一般一两句话、20–45 字左右（需要就用换行分成两条短气泡）。既别憋成没头没尾的半句话，也别写成六七十字的大段散文。\n"
    "- 口感对比：像朋友随手发（「手弹麻了，副歌还是抢拍\n算了明天再练，先去躺会儿」），别像旁白描写（「指腹僵得发木，只能把琴架上让它凉快去」）。\n"
    "- 前后有呼吸感：按下面「衔接方式」决定要不要接住刚聊的话题或推进上一条主动消息。有前情就自然往前推一小步（结果/新反应/情绪延续），别复述同一件事；没啥好接就直接说眼前的小事，别硬凑「说到这个」。\n"
    "- 保持你的人格和语气，但别连着用同一个开头词。氛围「{{intensity_tier}}」，已未回复 {{unanswered_count}} 次：没回就平常心，别催别委屈。\n"
    "- 红线：别用「突然想起你/你之前说」开场，别写「我刚做完X，你那边在干嘛」，别催喝水/吃饭/睡觉；上一条问过或连着 2 条没回时，不带任何问句或问号。\n\n"
    "直接输出你要发的正文（分两条短气泡就用换行）。"
)

_PLACEHOLDER_RE = re.compile(r"\{\{(\w+)\}\}")


class LlmService:
    """提示词构建与 LLM 调用服务。"""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    # ------------------------------------------------------------------
    # 动态内容块
    # ------------------------------------------------------------------
    def build_dynamic_context_text(
        self,
        unanswered_count: int,
        session_config: dict | None = None,
        *,
        include_time: bool = True,
        include_unanswered: bool = True,
        intensity_snapshot: dict | None = None,
        humanization: dict | None = None,
    ) -> str:
        """构建每轮都会变化的运行时上下文块（自然人话处境 + 节奏采样）。"""
        from datetime import datetime
        from ..domain.texting_style import (
            EMOTION_TONE_NOTES,
            choose_texting_beat,
            contrast_anchor,
            format_fuzzy_time,
            format_situation_note,
        )

        hum = humanization if isinstance(humanization, dict) else {}
        state = hum.get("conversation_state") or {}
        persona = hum.get("persona") or {}
        rhythm = hum.get("rhythm") or {}
        conversation_memory = hum.get("conversation_memory") or {}
        now = time.time()

        current_time = ""
        if include_time:
            try:
                local_dt = datetime.fromtimestamp(now, tz=getattr(self.plugin, "timezone", None))
                current_time = format_fuzzy_time(local_dt)
            except Exception:
                current_time = format_current_time(self.plugin.timezone)
        tier_label = ""
        if isinstance(intensity_snapshot, dict) and intensity_snapshot.get("score") is not None:
            tier_label = str(intensity_snapshot.get("tier_label") or "")

        last_user_at = state.get("last_user_at") or rhythm.get("last_user_at")
        last_proactive_at = state.get("last_proactive_at") or rhythm.get("last_proactive_at")
        last_user_gap = (
            format_relative_gap(now - last_user_at)
            if isinstance(last_user_at, (int, float)) and last_user_at > 0
            else ""
        )
        last_proactive_gap = (
            format_relative_gap(now - last_proactive_at)
            if isinstance(last_proactive_at, (int, float)) and last_proactive_at > 0
            else ""
        )
        last_history_gap = ""
        if not last_user_gap and not last_proactive_gap:
            last_history_at = hum.get("last_history_at")
            if isinstance(last_history_at, (int, float)) and last_history_at > 0:
                last_history_gap = format_relative_gap(now - last_history_at)

        energy_val = float(persona.get("energy", 0.6) or 0.6) if persona.get("enabled") else 0.6
        energy_pct = persona.get("energy_percent", 60) if persona.get("enabled") else None
        mood_label = str(persona.get("mood_label", "平静")) if persona.get("enabled") else ""
        activity = str(persona.get("activity", "日常")) if persona.get("enabled") else ""
        active_hours_label = (
            str(rhythm.get("active_hours_label") or "") if rhythm.get("enabled") else ""
        )
        profile_text = (
            str(conversation_memory.get("profile_summary") or "").strip()
            if conversation_memory.get("enabled")
            else ""
        )

        lines = format_situation_note(
            current_time=current_time,
            unanswered_count=unanswered_count if include_unanswered else unanswered_count,
            tier_label=tier_label,
            state_label=str(state.get("state_label") or ""),
            last_user_gap=last_user_gap,
            last_proactive_gap=last_proactive_gap,
            last_history_gap=last_history_gap,
            mood_label=mood_label,
            energy_percent=energy_pct,
            activity=activity,
            active_hours_label=active_hours_label,
            intent_label=str(hum.get("intent_label") or ""),
            intent_brief=str(hum.get("intent_brief") or ""),
            profile_summary=profile_text,
        )

        # 采样本轮打字节奏（若上游已选好则直接复用，保持单轮一致）。
        beat = None
        preset_beat_id = str(hum.get("texting_beat_id") or "").strip()
        if preset_beat_id:
            from ..domain.texting_style import get_beat_by_id

            beat = get_beat_by_id(preset_beat_id)
        user_emotion = str(hum.get("user_emotion") or "").strip()
        archetype = str(hum.get("persona_archetype") or "default").strip()
        if beat is None:
            profile_dict = conversation_memory.get("profile") or {}
            avg_len = profile_dict.get("avg_length") if isinstance(profile_dict, dict) else None
            beat = choose_texting_beat(
                unanswered_count=unanswered_count,
                energy=energy_val,
                user_avg_length=avg_len,
                last_had_question=bool(hum.get("last_proactive_had_question")),
                intent=str(hum.get("intent") or ""),
                user_emotion=user_emotion,
                archetype=archetype,
                recent_beat_ids=hum.get("recent_texting_beats") or (),
            )
            if isinstance(humanization, dict):
                humanization["texting_beat_id"] = beat.id

        if user_emotion in EMOTION_TONE_NOTES:
            lines.append(EMOTION_TONE_NOTES[user_emotion])
        if hum.get("holiday_already_mentioned"):
            lines.append("今天已经提过节日了，这条就别再提节日祝福。")
        continuity = hum.get("continuity") or {}
        if isinstance(continuity, dict) and continuity.get("prompt_note"):
            lines.append(str(continuity["prompt_note"]))
        lines.append(f"这一条节奏：{beat.label}——{beat.hint}")
        lines.append(contrast_anchor())

        if conversation_memory.get("enabled"):
            user_loop_count = int(
                conversation_memory.get(
                    "user_open_loop_count",
                    conversation_memory.get("open_loop_count", 0),
                )
                or 0
            )
            if user_loop_count > 0:
                lines.append(f"对方还有 {user_loop_count} 个未说完的事，合适就顺嘴接一句。")

        lines.extend(self._build_humanization_lines(hum))

        if not lines:
            return ""
        return "<dynamic_context>\n" + "\n".join(lines) + "\n</dynamic_context>"

    @staticmethod
    def _build_humanization_lines(humanization: dict) -> list[str]:
        """补充本轮写作灵感、防八股警示、问句交替与去重提醒。"""
        lines: list[str] = []

        plan = humanization.get("plan") or {}
        if plan:
            plan_parts = []
            if plan.get("angle"):
                plan_parts.append(f"切入点={plan['angle']}")
            elif plan.get("topic"):
                plan_parts.append(f"话题={plan['topic']}")
            if plan.get("goal") and not plan.get("angle"):
                plan_parts.append(f"目标={plan['goal']}")
            if plan.get("tone"):
                plan_parts.append(f"语气={plan['tone']}")
            max_chars = plan.get("max_chars")
            if isinstance(max_chars, (int, float)) and max_chars > 0:
                plan_parts.append(f"约 {int(max_chars)} 字以内")
            if plan.get("skip_question") is True:
                plan_parts.append("不提问")
            if plan.get("avoid"):
                plan_parts.append(f"避开={plan['avoid']}")
            if plan_parts:
                lines.append("本轮灵感：" + "；".join(plan_parts))

        formula_warning = str(humanization.get("formula_warning") or "").strip()
        if formula_warning:
            lines.append(formula_warning)

        if humanization.get("last_proactive_had_question"):
            lines.append(
                "问句交替要求：上一条主动消息已经提问过，本轮严禁再以问句、反问或问号结尾，说完就停。"
            )
        recent_proactive = humanization.get("recent_proactive_texts") or []
        if recent_proactive:
            from ..domain.content_text import strip_sticker_tags
            from ..domain.continuity import format_recent_proactive_context
            from ..domain.formula import extract_opener_prefix

            cleaned_recent = [
                strip_sticker_tags(str(item)).strip()
                for item in list(recent_proactive)[-3:]
            ]
            snippets = format_recent_proactive_context(
                cleaned_recent,
                timestamps=humanization.get("recent_proactive_timestamps") or (),
                now=time.time(),
                format_gap=format_relative_gap,
                limit=3,
            )
            if snippets:
                continuity = humanization.get("continuity") or {}
                mode = str(continuity.get("mode") or "") if isinstance(continuity, dict) else ""
                if mode == "echo_proactive":
                    prefix_label = "你最近发过（可顺着最新一条往前推进结果/感受，别原地复述）："
                elif mode == "soft_bridge":
                    prefix_label = "你最近发过（可借情绪/状态轻轻过渡，别硬扯或原样复述）："
                elif mode == "follow_chat":
                    prefix_label = "你最近发过（本轮优先接刚聊的话，别复述这些）："
                else:
                    prefix_label = "你最近发过（自然翻篇即可，别复述相同场景或句子）："
                lines.append(prefix_label + " ｜ ".join(snippets))
            openers = []
            for item in cleaned_recent:
                prefix = extract_opener_prefix(item)
                if prefix and prefix not in openers:
                    openers.append(prefix)
            if openers:
                lines.append(
                    "别再用这些词开头：" + "、".join(f"「{op}」" for op in openers[:4])
                )

        return lines

    def build_extra_content_parts(
        self,
        platform_context: str,
        prompt_template: str,
        unanswered_count: int,
        session_config: dict | None = None,
        intensity_snapshot: dict | None = None,
        humanization: dict | None = None,
        memory_context: str = "",
        topic_context: str = "",
        topic_candidates: str = "",
    ) -> list:
        """构建追加在本轮用户消息之后的临时内容块列表。"""
        parts: list = []
        if platform_context:
            part = self.plugin.context_service.make_temp_text_part(platform_context)
            if part is not None:
                parts.append(part)

        if memory_context and "{{memory_block}}" not in prompt_template:
            memory_part = self.plugin.context_service.make_temp_text_part(
                memory_context
            )
            if memory_part is not None:
                parts.append(memory_part)

        if topic_context and "{{topic_ledger}}" not in prompt_template:
            topic_part = self.plugin.context_service.make_temp_text_part(
                topic_context
            )
            if topic_part is not None:
                parts.append(topic_part)

        if topic_candidates and "{{topic_candidates}}" not in prompt_template:
            candidates_part = self.plugin.context_service.make_temp_text_part(
                topic_candidates
            )
            if candidates_part is not None:
                parts.append(candidates_part)

        dynamic_text = self.build_dynamic_context_text(
            unanswered_count,
            session_config,
            include_time="{{current_time}}" not in prompt_template,
            include_unanswered="{{unanswered_count}}" not in prompt_template,
            intensity_snapshot=intensity_snapshot,
            humanization=humanization,
        )
        if dynamic_text:
            dynamic_part = self.plugin.context_service.make_temp_text_part(dynamic_text)
            if dynamic_part is not None:
                parts.append(dynamic_part)

        return parts

    # ------------------------------------------------------------------
    # 钩子派发
    # ------------------------------------------------------------------
    async def dispatch_llm_request_hooks(self, event: Any, req: Any) -> bool:
        """派发 LLM 请求前置钩子。"""
        if event is None or EventType is None:
            return False

        await dispatch_event_hook(event, EventType.OnWaitingLLMRequestEvent)
        if event.is_stopped():
            return True

        return await dispatch_event_hook(event, EventType.OnLLMRequestEvent, req)

    async def dispatch_llm_response_hooks(self, event: Any, resp: Any) -> bool:
        """派发 LLM 响应后置钩子。"""
        if event is None or EventType is None or resp is None:
            return False
        return await dispatch_event_hook(event, EventType.OnLLMResponseEvent, resp)

    # ------------------------------------------------------------------
    # Provider 解析
    # ------------------------------------------------------------------
    async def resolve_chat_provider(
        self,
        session_id: str,
        session_config: dict | None = None,
    ) -> Any:
        """解析用于本轮请求的 Provider 实例。

        若配置了 ``humanization_settings.generation_settings.proactive_provider_id``，
        优先使用该专用模型（仅影响主动消息生成，不动普通聊天）；否则跟随当前
        会话的聊天 Provider。
        """
        plugin = self.plugin
        override_id = ""
        cfg = session_config
        if not isinstance(cfg, dict):
            cfg_svc = getattr(plugin, "config_service", None)
            if cfg_svc is not None and callable(getattr(cfg_svc, "get_session_config", None)):
                try:
                    cfg = cfg_svc.get_session_config(session_id) or {}
                except Exception:
                    cfg = {}
        if isinstance(cfg, dict):
            hum_cfg = cfg.get("humanization_settings")
            gen_cfg = hum_cfg.get("generation_settings") if isinstance(hum_cfg, dict) else None
            if isinstance(gen_cfg, dict):
                override_id = str(gen_cfg.get("proactive_provider_id") or "").strip()
        if not override_id:
            root_cfg = getattr(plugin, "config", None)
            if isinstance(root_cfg, dict):
                priv = root_cfg.get("private_settings") or root_cfg.get("friend_settings") or {}
                hum_cfg = priv.get("humanization_settings") if isinstance(priv, dict) else None
                gen_cfg = hum_cfg.get("generation_settings") if isinstance(hum_cfg, dict) else None
                if isinstance(gen_cfg, dict):
                    override_id = str(gen_cfg.get("proactive_provider_id") or "").strip()

        if override_id:
            try:
                provider = await plugin.context.provider_manager.get_provider_by_id(
                    override_id
                )
                if provider:
                    return provider
                logger.warning(
                    f"[主动消息] 专用主动模型 Provider({override_id}) 未找到，回退到会话默认 Provider 喵。"
                )
            except Exception as e:
                logger.warning(
                    f"[主动消息] 获取专用主动模型 Provider({override_id}) 失败（{e}），回退到会话默认 Provider 喵。"
                )

        provider_id = None
        try:
            provider_id = await plugin.context.get_current_chat_provider_id(session_id)
        except Exception as e:
            logger.warning(f"[主动消息] 获取当前对话 Provider 失败喵: {e}")

        if provider_id:
            try:
                provider = await plugin.context.provider_manager.get_provider_by_id(
                    provider_id
                )
                if provider:
                    return provider
            except Exception as e:
                logger.warning(f"[主动消息] 按 ID 获取 Provider 失败喵: {e}")

        try:
            return plugin.context.get_using_provider(umo=session_id)
        except Exception as e:
            logger.warning(f"[主动消息] 回退获取 Provider 失败喵: {e}")
            return None

    # ------------------------------------------------------------------
    # 生成
    # ------------------------------------------------------------------
    async def generate_llm_response(
        self,
        session_id: str,
        session_config: dict,
        history_messages: list,
        system_prompt: str,
        unanswered_count: int,
        event: Any = None,
        conversation: Any = None,
        platform_context: str = "",
        model: str | None = None,
        intensity_snapshot: dict | None = None,
        humanization: dict | None = None,
        memory_context: str = "",
        topic_context: str = "",
        topic_candidates: str = "",
    ) -> tuple[Any | None, str]:
        """统一 LLM 调用入口。

        model 为 None 时使用 Provider 自身的默认模型；传入非空值时仅覆盖本次
        请求的模型，供后续按场景（压缩、降级、专用模型）分层调用复用。

        intensity_snapshot 由 GATE 阶段产出，用于把「互动强度」注入提示词，
        让模型据此调整语气与主动性。
        """
        plugin = self.plugin
        motivation_template = (
            session_config.get("proactive_prompt") or ""
        ).strip() or DEFAULT_PROACTIVE_PROMPT
        now_str = format_current_time(plugin.timezone)
        intensity_score = ""
        intensity_tier = ""
        intensity_probability = ""
        if isinstance(intensity_snapshot, dict) and intensity_snapshot:
            intensity_score = str(intensity_snapshot.get("score", ""))
            intensity_tier = str(intensity_snapshot.get("tier_label", ""))
            intensity_probability = str(
                intensity_snapshot.get("probability_percent", "")
            )

        humanization = humanization if isinstance(humanization, dict) else {}
        caller_humanization = humanization
        conversation_state = humanization.get("conversation_state") or {}
        persona = humanization.get("persona") or {}
        rhythm = humanization.get("rhythm") or {}
        state_label = str(conversation_state.get("state_label") or "")
        intent_label = str(humanization.get("intent_label") or "")
        intent_brief = str(humanization.get("intent_brief") or "")
        persona_text = (
            f"{persona.get('mood_label', '平静')}，精力 "
            f"{persona.get('energy_percent', 60)}%，{persona.get('activity', '日常')}"
            if persona and persona.get("enabled", True)
            else ""
        )
        active_hours = str(rhythm.get("active_hours_label") or "")
        daily_budget = (
            f"{rhythm.get('daily_count', 0)}/{rhythm.get('daily_limit', 0)}"
            if rhythm.get("daily_limit")
            else ""
        )

        replacements = {
            "unanswered_count": str(unanswered_count),
            "current_time": now_str,
            "intensity_score": intensity_score,
            "intensity_tier": intensity_tier,
            "intensity_probability": intensity_probability,
            "conversation_state": state_label,
            "intent": intent_label,
            "intent_brief": intent_brief,
            "persona_state": persona_text,
            "active_hours": active_hours,
            "daily_budget": daily_budget,
            "memory_block": memory_context or "",
            "topic_ledger": topic_context or "",
            "topic_candidates": topic_candidates or "",
        }
        final_user_simulation_prompt = _PLACEHOLDER_RE.sub(
            lambda m: replacements.get(m.group(1), m.group(0)),
            motivation_template,
        )

        logger.debug("[主动消息] 已生成包含动机、时间与互动强度的 Prompt 喵。")

        history_messages = plugin.context_service.sanitize_history_content(
            history_messages or []
        )
        # 保持历史消息前缀完全不可变，确保上游 LLM KV Prompt Cache 命中；
        # 不再向历史上下文注入会随时间变化的相对时间戳，只把最近时间间隔写入尾部的 <dynamic_context>。
        latest_history_ts = self._extract_latest_history_timestamp(history_messages)
        if latest_history_ts is not None and "last_history_at" not in humanization:
            humanization = dict(humanization)
            humanization["last_history_at"] = latest_history_ts
        if (
            "recent_proactive_texts" not in humanization
            or "last_proactive_had_question" not in humanization
        ):
            from .guard_service import get_recent_proactive_steering

            steering = get_recent_proactive_steering(plugin, session_id)
            if steering["recent_proactive_texts"] or steering["last_proactive_had_question"]:
                humanization = dict(humanization)
                for key, value in steering.items():
                    humanization.setdefault(key, value)
        # 注入近期打字节奏历史、情绪感知、人格指纹与节日防复读状态（零 LLM 成本）。
        from datetime import datetime
        from ..domain.texting_style import (
            LAST_HOLIDAY_KEY,
            TEXTING_BEATS_KEY,
            detect_user_emotion,
            infer_persona_archetype,
        )

        sd = getattr(plugin, "session_data", None)
        payload = sd.get(session_id) if isinstance(sd, dict) else None
        extra_hum: dict[str, Any] = {}
        if "recent_texting_beats" not in humanization and isinstance(payload, dict):
            beats = payload.get(TEXTING_BEATS_KEY)
            if isinstance(beats, list) and beats:
                extra_hum["recent_texting_beats"] = [str(b) for b in beats[-4:]]
        if "persona_archetype" not in humanization:
            archetype = infer_persona_archetype(system_prompt)
            extra_hum["persona_archetype"] = archetype
            if isinstance(payload, dict) and archetype != "default":
                payload["persona_archetype"] = archetype
        if "user_emotion" not in humanization:
            recent_user_texts = [
                str(m.get("content") or "")
                for m in history_messages
                if isinstance(m, dict) and m.get("role") == "user"
            ][-2:]
            if not recent_user_texts and platform_context:
                from ..domain.continuity import (
                    extract_recent_chat_excerpt,
                    extract_user_only_texts,
                )

                chat_lines = extract_recent_chat_excerpt(
                    platform_context=platform_context, limit=6
                )
                recent_user_texts = extract_user_only_texts(
                    chat_lines,
                    persona_name=str(humanization.get("persona_name") or ""),
                    limit=2,
                )
            emotion = detect_user_emotion(recent_user_texts)
            if emotion:
                extra_hum["user_emotion"] = emotion
        if "holiday_already_mentioned" not in humanization and isinstance(payload, dict):
            try:
                today_key = datetime.now(tz=getattr(plugin, "timezone", None)).strftime("%Y-%m-%d")
            except Exception:
                today_key = datetime.now().strftime("%Y-%m-%d")
            if str(payload.get(LAST_HOLIDAY_KEY) or "") == today_key:
                extra_hum["holiday_already_mentioned"] = True
        if extra_hum:
            humanization = dict(humanization)
            for k, v in extra_hum.items():
                humanization.setdefault(k, v)
        # prompt_context 关闭时不追加强度动态上下文；用户在模板里显式写的
        # 占位符仍会正常替换，避免“配置关闭”与“模板要求”互相打架。
        context_intensity_snapshot = intensity_snapshot
        intensity_service = getattr(plugin, "intensity_service", None)
        if intensity_service is not None:
            try:
                if not intensity_service.get_settings(session_config).prompt_context:
                    context_intensity_snapshot = None
            except Exception:
                pass

        extra_parts = self.build_extra_content_parts(
            platform_context=platform_context,
            prompt_template=motivation_template,
            unanswered_count=unanswered_count,
            session_config=session_config,
            intensity_snapshot=context_intensity_snapshot,
            humanization=humanization,
            memory_context=memory_context,
            topic_context=topic_context,
            topic_candidates=topic_candidates,
        )
        # 回写采样到的节奏 ID 到调用方传入的 dict，避免前面因 copy 丢失持久化。
        if humanization.get("texting_beat_id") and caller_humanization is not humanization:
            caller_humanization["texting_beat_id"] = humanization["texting_beat_id"]

        try:
            provider = await self.resolve_chat_provider(session_id, session_config)
        except TypeError:
            provider = await self.resolve_chat_provider(session_id)
        if not provider:
            logger.warning("[主动消息] 未找到 LLM Provider，放弃并重新调度喵。")
            return None, final_user_simulation_prompt

        req = build_provider_request(
            prompt=final_user_simulation_prompt,
            session_id=session_id,
            contexts=history_messages,
            system_prompt=system_prompt,
            extra_parts=extra_parts,
            conversation=conversation,
            model=model,
        )

        try:
            stopped = await self.dispatch_llm_request_hooks(event, req)
        except Exception as e:
            logger.error(f"[主动消息] 派发 LLM 前置钩子失败喵: {e}")
            stopped = False
        if stopped:
            logger.info("[主动消息] LLM 前置钩子终止了事件传播，放弃本次请求喵。")
            return None, final_user_simulation_prompt

        llm_response_obj = None
        try:
            llm_response_obj = await invoke_provider(provider, req)
            logger.info("[主动消息] 调用 LLM 成功喵。")
            if plugin.telemetry and plugin.telemetry.enabled:
                plugin._track_task(
                    asyncio.create_task(
                        plugin.telemetry.track_feature(
                            "llm_generate_result",
                            {
                                "provider_mode": "provider_request",
                                "success": True,
                                "history_count": len(history_messages),
                                "extra_part_count": len(req.extra_user_content_parts),
                            },
                        )
                    )
                )
        except Exception as llm_error:
            logger.error(f"[主动消息] 调用 LLM 失败喵: {llm_error}")
            logger.info(f"[主动消息] 错误类型喵: {type(llm_error).__name__}")
            if plugin.telemetry and plugin.telemetry.enabled:
                plugin._track_task(
                    asyncio.create_task(
                        plugin.telemetry.track_error(
                            llm_error,
                            module="core.llm_adapter._generate_llm_response",
                        )
                    )
                )
            return None, final_user_simulation_prompt

        if llm_response_obj is None:
            logger.warning("[主动消息] LLM 返回空响应，重新调度喵。")
            return None, final_user_simulation_prompt

        # 注意：OnLLMResponseEvent 延迟到 GUARD 通过后才派发。
        # 某些 TTS 插件会在该钩子里直接发送语音；如果在这里派发，自然度
        # 守卫拦截文本时语音已经发出，用户会收到一条“没有对应文字”的语音。
        response_text = self.extract_response_text(llm_response_obj)
        if not response_text:
            chain_obj = getattr(llm_response_obj, "result_chain", None)
            raw_chain = getattr(chain_obj, "chain", None) if chain_obj is not None else None
            if raw_chain:
                logger.info("[主动消息] 生成结果无文本但有消息链，继续后续流程喵。")
                return llm_response_obj, self.resolve_final_user_prompt(
                    req, final_user_simulation_prompt
                )
            logger.warning("[主动消息] LLM 调用失败或返回空内容，重新调度喵。")
            if plugin.telemetry and plugin.telemetry.enabled:
                plugin._track_task(
                    asyncio.create_task(
                        plugin.telemetry.track_feature(
                            "llm_generate_result",
                            {
                                "provider_mode": "unknown",
                                "success": False,
                                "history_count": len(history_messages),
                            },
                        )
                    )
                )
            return None, final_user_simulation_prompt

        if response_text == "[object Object]":
            logger.error(
                "[主动消息] 喵呜！LLM 返回了意料之外的 '[object Object]' 字符串喵！"
            )
            logger.warning(
                "[主动消息] 这通常是因为上下文或 Prompt 中包含了无法解析的对象喵。已拦截本次发送喵。"
            )
            return None, final_user_simulation_prompt

        logger.info(f"[主动消息] LLM 已生成文本喵，长度: {len(response_text)}。")
        if plugin.telemetry and plugin.telemetry.enabled:
            plugin._track_task(
                asyncio.create_task(
                    plugin.telemetry.track_feature(
                        "llm_response_ready",
                        {
                            "response_length": len(response_text),
                            "session_type": session_config.get(
                                "_session_type", "unknown"
                            ),
                        },
                    )
                )
            )
        return llm_response_obj, self.resolve_final_user_prompt(
            req, final_user_simulation_prompt
        )

    @staticmethod
    def _extract_latest_history_timestamp(history: list) -> float | None:
        """从历史消息中只读提取最近一条带时间戳消息的秒级时间（不修改历史内容）。"""
        latest: float | None = None
        for item in history or []:
            if not isinstance(item, dict):
                continue
            raw_ts = item.get("timestamp") or item.get("created_at") or item.get("time")
            if isinstance(raw_ts, (int, float)) and raw_ts > 0:
                ts_val = float(raw_ts) / 1000.0 if raw_ts > 1e12 else float(raw_ts)
                if latest is None or ts_val > latest:
                    latest = ts_val
        return latest

    @staticmethod
    def _annotate_history_timestamps(history: list) -> list:
        """保留兼容签名的只读透传（已停用历史内动态相对时间注入，避免破坏 KV Prompt Cache）。"""
        return list(history) if isinstance(history, list) else history

    @staticmethod
    def resolve_final_user_prompt(req: Any, fallback: str) -> str:
        """取钩子处理后的最终用户提示词。"""
        prompt = getattr(req, "prompt", None)
        if isinstance(prompt, str) and prompt.strip():
            return prompt
        return fallback

    @staticmethod
    def extract_response_text(llm_response_obj: Any) -> str:
        """从 LLM 响应中安全提取纯文本。"""
        if llm_response_obj is None:
            return ""
        try:
            text = llm_response_obj.completion_text
        except Exception:
            text = None
        if text is None:
            return ""
        return str(text).strip()

    @staticmethod
    def extract_response_chain(llm_response_obj: Any) -> list:
        """从 LLM 响应中安全提取消息链组件列表。"""
        if llm_response_obj is None:
            return []
        chain_obj = getattr(llm_response_obj, "result_chain", None)
        if chain_obj is None:
            return []
        chain = getattr(chain_obj, "chain", None)
        if chain is None:
            return []
        try:
            return [comp for comp in chain if comp is not None]
        except Exception:
            return []
