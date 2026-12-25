"""拟人化领域模型与纯逻辑。

本模块不依赖 AstrBot，负责：
- 解析 ``humanization_settings`` 配置；
- 对用户回复做质量分类（敷衍 / 负反馈 / 提问 / 实质回复）；
- 定义会话关系状态与主动意图；
- 提供文本相似度、发送气泡计划等可单测的纯函数。
"""

from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from enum import Enum
from typing import Any, Mapping


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "y", "on", "是"}:
            return True
        if normalized in {"false", "0", "no", "n", "off", "否", ""}:
            return False
    return default


def _as_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(low, min(high, parsed))


def _as_float(value: Any, default: float, low: float, high: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = default
    return max(low, min(high, parsed))


def _section(raw: Mapping[str, Any] | None, key: str) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        return {}
    value = raw.get(key)
    return value if isinstance(value, Mapping) else {}


@dataclass(frozen=True)
class RhythmSettings:
    """作息与发送预算配置。"""

    enabled: bool = True
    learn_active_hours: bool = True
    min_messages_to_learn: int = 10
    active_hours_margin_minutes: int = 45
    weekend_margin_minutes: int = 60
    daily_proactive_limit: int = 6
    min_gap_minutes: int = 30
    circadian_strength: float = 0.5

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> RhythmSettings:
        raw = raw if isinstance(raw, Mapping) else {}
        return cls(
            enabled=_as_bool(raw.get("enable"), True),
            learn_active_hours=_as_bool(raw.get("learn_active_hours"), True),
            min_messages_to_learn=_as_int(
                raw.get("min_messages_to_learn"), 10, 3, 200
            ),
            active_hours_margin_minutes=_as_int(
                raw.get("active_hours_margin_minutes"), 45, 0, 180
            ),
            weekend_margin_minutes=_as_int(
                raw.get("weekend_margin_minutes"), 60, 0, 240
            ),
            daily_proactive_limit=_as_int(
                raw.get("daily_proactive_limit"), 6, 0, 48
            ),
            min_gap_minutes=_as_int(raw.get("min_gap_minutes"), 30, 0, 720),
            circadian_strength=_as_float(
                raw.get("circadian_strength"), 0.5, 0.0, 1.0
            ),
        )


@dataclass(frozen=True)
class StateSettings:
    """会话状态与意图选择配置。"""

    enabled: bool = True
    open_thread_hours: float = 24.0
    awaiting_reply_hours: float = 36.0
    cooling_hours: float = 72.0
    silent_intent_enabled: bool = True
    silent_max_streak: int = 2

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> StateSettings:
        raw = raw if isinstance(raw, Mapping) else {}
        return cls(
            enabled=_as_bool(raw.get("enable"), True),
            open_thread_hours=_as_float(
                raw.get("open_thread_hours"), 24.0, 1.0, 168.0
            ),
            awaiting_reply_hours=_as_float(
                raw.get("awaiting_reply_hours"), 36.0, 1.0, 240.0
            ),
            cooling_hours=_as_float(
                raw.get("cooling_hours"), 72.0, 1.0, 720.0
            ),
            silent_intent_enabled=_as_bool(
                raw.get("silent_intent_enabled"), True
            ),
            silent_max_streak=_as_int(raw.get("silent_max_streak"), 2, 0, 10),
        )


@dataclass(frozen=True)
class FeedbackSettings:
    """回复质量与负反馈冷却配置。"""

    enabled: bool = True
    negative_cooldown_hours: float = 24.0
    perfunctory_no_reset: bool = True
    min_substantive_length: int = 6

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> FeedbackSettings:
        raw = raw if isinstance(raw, Mapping) else {}
        return cls(
            enabled=_as_bool(raw.get("enable"), True),
            negative_cooldown_hours=_as_float(
                raw.get("negative_cooldown_hours"), 24.0, 1.0, 720.0
            ),
            perfunctory_no_reset=_as_bool(
                raw.get("perfunctory_no_reset"), True
            ),
            min_substantive_length=_as_int(
                raw.get("min_substantive_length"), 6, 1, 100
            ),
        )


@dataclass(frozen=True)
class GuardSettings:
    """发送前自然度守卫配置。"""

    enabled: bool = True
    repeat_similarity: float = 0.65
    recent_message_count: int = 5
    max_message_chars: int = 300
    max_consecutive_questions: int = 2
    blocked_patterns: str = ""
    rewrite_on_fail: bool = True
    # —— 八股句式拦截（见 core/domain/formula.py）——
    block_formula: bool = True
    block_recall_question: bool = True
    formula_window_hours: float = 12.0
    formula_cooldown_minutes: int = 240
    formula_max_consecutive_blocks: int = 2
    shape_similarity: float = 0.85
    shape_recent_count: int = 4
    block_ai_prose: bool = True
    max_casual_chars: int = 115

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> GuardSettings:
        raw = raw if isinstance(raw, Mapping) else {}
        return cls(
            enabled=_as_bool(raw.get("enable"), True),
            repeat_similarity=_as_float(
                raw.get("repeat_similarity"), 0.65, 0.1, 1.0
            ),
            recent_message_count=_as_int(
                raw.get("recent_message_count"), 5, 1, 30
            ),
            max_message_chars=_as_int(
                raw.get("max_message_chars"), 300, 40, 2000
            ),
            max_consecutive_questions=_as_int(
                raw.get("max_consecutive_questions"), 2, 1, 10
            ),
            blocked_patterns=str(raw.get("blocked_patterns") or ""),
            rewrite_on_fail=_as_bool(raw.get("rewrite_on_fail"), True),
            block_formula=_as_bool(raw.get("block_formula"), True),
            block_recall_question=_as_bool(
                raw.get("block_recall_question"), True
            ),
            formula_window_hours=_as_float(
                raw.get("formula_window_hours"), 12.0, 0.0, 168.0
            ),
            formula_cooldown_minutes=_as_int(
                raw.get("formula_cooldown_minutes"), 240, 0, 1440
            ),
            formula_max_consecutive_blocks=_as_int(
                raw.get("formula_max_consecutive_blocks"), 2, 0, 10
            ),
            shape_similarity=_as_float(
                raw.get("shape_similarity"), 0.85, 0.5, 1.0
            ),
            shape_recent_count=_as_int(
                raw.get("shape_recent_count"), 4, 1, 12
            ),
            block_ai_prose=_as_bool(raw.get("block_ai_prose"), True),
            max_casual_chars=_as_int(
                raw.get("max_casual_chars"), 115, 0, 500
            ),
        )


@dataclass(frozen=True)
class TopicPoolSettings:
    """主动消息话题角度池配置。"""

    enabled: bool = True
    candidate_count: int = 3
    cooldown_hours: float = 12.0
    custom_topics: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> TopicPoolSettings:
        raw = raw if isinstance(raw, Mapping) else {}
        return cls(
            enabled=_as_bool(raw.get("enable"), True),
            candidate_count=_as_int(raw.get("candidate_count"), 3, 1, 8),
            cooldown_hours=_as_float(
                raw.get("cooldown_hours"), 12.0, 0.0, 336.0
            ),
            custom_topics=str(raw.get("custom_topics") or ""),
        )


@dataclass(frozen=True)
class PacingSettings:
    """主动消息节奏（降频）配置。

    独立于 ``rhythm_settings``：作息负责「什么时候对方醒着」，
    本配置负责「别太频繁」。两者同时生效时取更严格的一侧。
    """

    enabled: bool = True
    min_gap_minutes: int = 90
    daily_limit: int = 4
    no_reply_backoff_enabled: bool = True
    no_reply_backoff_factor: float = 1.5
    no_reply_backoff_max: float = 3.0

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> PacingSettings:
        raw = raw if isinstance(raw, Mapping) else {}
        return cls(
            enabled=_as_bool(raw.get("enable"), True),
            min_gap_minutes=_as_int(
                raw.get("min_gap_minutes"), 90, 0, 1440
            ),
            daily_limit=_as_int(raw.get("daily_limit"), 4, 0, 48),
            no_reply_backoff_enabled=_as_bool(
                raw.get("no_reply_backoff_enabled"), True
            ),
            no_reply_backoff_factor=_as_float(
                raw.get("no_reply_backoff_factor"), 1.5, 1.0, 5.0
            ),
            no_reply_backoff_max=_as_float(
                raw.get("no_reply_backoff_max"), 3.0, 1.0, 10.0
            ),
        )


@dataclass(frozen=True)
class DeliveryPlanSettings:
    """分段发送与语音概率配置。"""

    enabled: bool = True
    max_bubbles: int = 3
    bubble_length_threshold: int = 65
    first_delay_min_seconds: float = 1.0
    first_delay_max_seconds: float = 4.0
    inter_bubble_min_seconds: float = 1.0
    inter_bubble_max_seconds: float = 3.0
    voice_probability: float = 0.25
    max_total_delay_seconds: float = 30.0

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> DeliveryPlanSettings:
        raw = raw if isinstance(raw, Mapping) else {}
        return cls(
            enabled=_as_bool(raw.get("enable"), True),
            max_bubbles=_as_int(raw.get("max_bubbles"), 3, 1, 6),
            bubble_length_threshold=_as_int(
                raw.get("bubble_length_threshold"), 65, 10, 500
            ),
            first_delay_min_seconds=_as_float(
                raw.get("first_delay_min_seconds"), 1.0, 0.0, 30.0
            ),
            first_delay_max_seconds=_as_float(
                raw.get("first_delay_max_seconds"), 4.0, 0.0, 60.0
            ),
            inter_bubble_min_seconds=_as_float(
                raw.get("inter_bubble_min_seconds"), 1.0, 0.0, 30.0
            ),
            inter_bubble_max_seconds=_as_float(
                raw.get("inter_bubble_max_seconds"), 3.0, 0.0, 60.0
            ),
            voice_probability=_as_float(
                raw.get("voice_probability"), 0.25, 0.0, 1.0
            ),
            max_total_delay_seconds=_as_float(
                raw.get("max_total_delay_seconds"), 30.0, 0.0, 120.0
            ),
        )


@dataclass(frozen=True)
class PersonaSettings:
    """人格状态（心情/精力）配置。"""

    enabled: bool = True
    baseline_energy: float = 0.6
    low_energy_threshold: float = 0.35
    low_energy_probability_reduction: float = 0.3

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> PersonaSettings:
        raw = raw if isinstance(raw, Mapping) else {}
        return cls(
            enabled=_as_bool(raw.get("enable"), True),
            baseline_energy=_as_float(
                raw.get("baseline_energy"), 0.6, 0.0, 1.0
            ),
            low_energy_threshold=_as_float(
                raw.get("low_energy_threshold"), 0.35, 0.0, 1.0
            ),
            low_energy_probability_reduction=_as_float(
                raw.get("low_energy_probability_reduction"), 0.3, 0.0, 1.0
            ),
        )


@dataclass(frozen=True)
class MemoryIntegrationSettings:
    """与 LivingMemory 等外部长期记忆插件的集成配置。"""

    enabled: bool = True
    plugin_id: str = "astrbot_plugin_livingmemory"
    top_k: int = 5
    inject_into_prompt: bool = True
    write_proactive: bool = True
    timeout_seconds: float = 5.0

    @classmethod
    def from_dict(
        cls, raw: Mapping[str, Any] | None
    ) -> MemoryIntegrationSettings:
        raw = raw if isinstance(raw, Mapping) else {}
        return cls(
            enabled=_as_bool(raw.get("enable"), True),
            plugin_id=str(
                raw.get("plugin_id") or "astrbot_plugin_livingmemory"
            ).strip(),
            top_k=_as_int(raw.get("top_k"), 5, 0, 20),
            inject_into_prompt=_as_bool(raw.get("inject_into_prompt"), True),
            write_proactive=_as_bool(raw.get("write_proactive"), True),
            timeout_seconds=_as_float(
                raw.get("timeout_seconds"), 5.0, 0.5, 30.0
            ),
        )


@dataclass(frozen=True)
class ConversationMemorySettings:
    """短期工作记忆：画像、开放话题与话题账本。"""

    enabled: bool = True
    max_open_loops: int = 8
    max_recent_topics: int = 8
    ttl_days: float = 7.0
    followup_weight: float = 1.5
    profile_enabled: bool = True

    @classmethod
    def from_dict(
        cls, raw: Mapping[str, Any] | None
    ) -> ConversationMemorySettings:
        raw = raw if isinstance(raw, Mapping) else {}
        return cls(
            enabled=_as_bool(raw.get("enable"), True),
            max_open_loops=_as_int(raw.get("max_open_loops"), 8, 0, 40),
            max_recent_topics=_as_int(raw.get("max_recent_topics"), 8, 0, 40),
            ttl_days=_as_float(raw.get("ttl_days"), 7.0, 0.5, 90.0),
            followup_weight=_as_float(
                raw.get("followup_weight"), 1.5, 1.0, 5.0
            ),
            profile_enabled=_as_bool(raw.get("profile_enabled"), True),
        )


def _as_provider_ids(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = [str(part or "").strip() for part in value]
    else:
        return ()
    return tuple(dict.fromkeys(item for item in items if item))


@dataclass(frozen=True)
class GenerationSettings:
    """多阶段生成：planner / writer / critic 与可选专用主动模型。"""

    planner_enabled: bool = False
    critic_enabled: bool = False
    planner_timeout_seconds: float = 8.0
    critic_timeout_seconds: float = 10.0
    proactive_provider_id: str = ""
    planner_provider_id: str = ""
    critic_provider_id: str = ""
    planner_fallback_provider_ids: tuple[str, ...] = ()
    critic_fallback_provider_ids: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> GenerationSettings:
        raw = raw if isinstance(raw, Mapping) else {}
        return cls(
            planner_enabled=_as_bool(raw.get("planner_enabled"), False),
            critic_enabled=_as_bool(raw.get("critic_enabled"), False),
            planner_timeout_seconds=_as_float(
                raw.get("planner_timeout_seconds"), 8.0, 1.0, 60.0
            ),
            critic_timeout_seconds=_as_float(
                raw.get("critic_timeout_seconds"), 10.0, 1.0, 60.0
            ),
            proactive_provider_id=str(
                raw.get("proactive_provider_id") or ""
            ).strip(),
            planner_provider_id=str(
                raw.get("planner_provider_id") or ""
            ).strip(),
            critic_provider_id=str(
                raw.get("critic_provider_id") or ""
            ).strip(),
            planner_fallback_provider_ids=_as_provider_ids(
                raw.get("planner_fallback_provider_ids")
            ),
            critic_fallback_provider_ids=_as_provider_ids(
                raw.get("critic_fallback_provider_ids")
            ),
        )


@dataclass(frozen=True)
class HumanizationSettings:
    """拟人化配置聚合。"""

    rhythm: RhythmSettings = field(default_factory=RhythmSettings)
    state: StateSettings = field(default_factory=StateSettings)
    feedback: FeedbackSettings = field(default_factory=FeedbackSettings)
    guard: GuardSettings = field(default_factory=GuardSettings)
    delivery: DeliveryPlanSettings = field(default_factory=DeliveryPlanSettings)
    persona: PersonaSettings = field(default_factory=PersonaSettings)
    memory: MemoryIntegrationSettings = field(
        default_factory=MemoryIntegrationSettings
    )
    conversation_memory: ConversationMemorySettings = field(
        default_factory=ConversationMemorySettings
    )
    generation: GenerationSettings = field(default_factory=GenerationSettings)
    topic_pool: TopicPoolSettings = field(default_factory=TopicPoolSettings)
    pacing: PacingSettings = field(default_factory=PacingSettings)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> HumanizationSettings:
        raw = raw if isinstance(raw, Mapping) else {}
        return cls(
            rhythm=RhythmSettings.from_dict(_section(raw, "rhythm_settings")),
            state=StateSettings.from_dict(_section(raw, "state_settings")),
            feedback=FeedbackSettings.from_dict(
                _section(raw, "feedback_settings")
            ),
            guard=GuardSettings.from_dict(_section(raw, "guard_settings")),
            delivery=DeliveryPlanSettings.from_dict(
                _section(raw, "delivery_plan_settings")
            ),
            persona=PersonaSettings.from_dict(
                _section(raw, "persona_settings")
            ),
            memory=MemoryIntegrationSettings.from_dict(
                _section(raw, "memory_integration_settings")
            ),
            conversation_memory=ConversationMemorySettings.from_dict(
                _section(raw, "conversation_memory_settings")
            ),
            generation=GenerationSettings.from_dict(
                _section(raw, "generation_settings")
            ),
            topic_pool=TopicPoolSettings.from_dict(
                _section(raw, "topic_pool_settings")
            ),
            pacing=PacingSettings.from_dict(_section(raw, "pacing_settings")),
        )


# ---------------------------------------------------------------------------
# 回复质量
# ---------------------------------------------------------------------------
class ReplyQuality(str, Enum):
    SUBSTANTIVE = "substantive"
    QUESTION = "question"
    PERFUNCTORY = "perfunctory"
    NEGATIVE = "negative"
    MEDIA = "media"


REPLY_QUALITY_LABELS = {
    ReplyQuality.SUBSTANTIVE: "实质回复",
    ReplyQuality.QUESTION: "提问/接话",
    ReplyQuality.PERFUNCTORY: "敷衍回应",
    ReplyQuality.NEGATIVE: "负反馈",
    ReplyQuality.MEDIA: "媒体消息",
}

_NEGATIVE_STRONG_RE = re.compile(
    r"(别发了?|不要发了?|不要再发|别再发|别找我|别烦|烦不烦|不想聊|"
    r"不要打扰|别打扰|闭嘴|滚开|滚蛋|滚出去|拉黑|举报|"
    r"shut\s*up|leave\s+me\s+alone|do\s+not\s+message|don'?t\s+message|"
    r"stop\s+messaging|i'?m\s+busy)",
    re.IGNORECASE,
)
_NEGATIVE_BUSY_RE = re.compile(
    r"(?:我现在|我正|正|现在|今天|最近|这会儿|有点)?(?:在忙|没空)"
    r"(?:$|[\s，,。.!！~～]|.*(?:别|不要|晚点|回头|改天|再聊|不聊))",
    re.IGNORECASE,
)
_NEGATIVE_BUSY_NEGATION_RE = re.compile(
    r"(之前|以前|刚才|刚|本来|原本|一直|昨天|前几天|终于|已经).*(?:不忙|有空|闲|好)"
    r"|不忙|有空了",
    re.IGNORECASE,
)
_NEGATIVE_SOLO_GUN_RE = re.compile(r"^(?:给我)?滚[啊呀吧!！。.~～\s]*$")
_QUESTION_INTERROGATIVE_RE = re.compile(
    r"(?:^|[，,。！!\n\s])[^，。！？\n]{0,24}?"
    r"(?:吗|怎么样|怎么办|真的假的|真的吗)(?=$|[\s，,。.!！~～])"
    r"|(?:^|[，,。！!\n\s])(?:那|你|它|他|她|这)呢(?=$|[\s，,。.!！~～])"
    r"|(?:^|[，,。！!\n\s])(?:为什么|为啥|什么时候|啥时候|几点|多久|多远|多少|"
    r"哪个|哪儿|哪里|干嘛|干啥|是不是|能不能|要不要|好不好|行不行|"
    r"有没有|会不会|对不对|怎么(?:样|办|突然|不|没|了))"
    r"|(?:^|[，,。！!\n\s])[^，。！？\n]{0,10}([\u4e00-\u9fff])[不没]\1(?=$|[\s，,。.!！~～])"
)
_QUESTION_NON_INTERROGATIVE_RE = re.compile(
    r"(?:不知道|不清楚|没想好|不管|无论|随便)(?:为什么|为啥|怎么|哪个|哪儿|哪里|多少|什么时候)"
)
_EMOJI_ONLY_RE = re.compile(
    r"^[\s\U0001F300-\U0001FAFF\U00002600-\U000027BF"
    r"\U0001F000-\U0001F0FF\U00002190-\U000021FF"
    r"\U00002B00-\U00002BFF。！？!?~…]+$"
)
_PERFUNCTORY_TOKENS = {
    "嗯",
    "嗯嗯",
    "嗯哼",
    "哦",
    "哦哦",
    "哦豁",
    "啊",
    "啊这",
    "哈",
    "哈哈",
    "额",
    "呃",
    "唔",
    "噢",
    "好",
    "好的",
    "好吧",
    "好滴",
    "好哒",
    "行",
    "行吧",
    "可以",
    "收到",
    "收到啦",
    "ok",
    "okay",
    "okok",
    "ok啦",
    "k",
    "6",
    "666",
    "88",
    "1",
    "。",
    "...",
    "……",
}


def _is_negative_feedback(text: str) -> bool:
    if _NEGATIVE_STRONG_RE.search(text):
        return True
    if _NEGATIVE_SOLO_GUN_RE.match(text):
        return True
    if _NEGATIVE_BUSY_RE.search(text) and not _NEGATIVE_BUSY_NEGATION_RE.search(text):
        compact = re.sub(r"\s+", "", text)
        if len(compact) <= 18 or re.search(r"(别|不要|晚点|回头|改天|再聊|不聊)", text):
            return True
    return False


def classify_reply(
    text: str,
    *,
    has_media: bool = False,
    min_substantive_length: int = 6,
) -> ReplyQuality:
    """把一条用户回复分类为可驱动调度与反馈的质量等级。"""
    normalized = str(text or "").strip()
    if not normalized:
        return ReplyQuality.MEDIA if has_media else ReplyQuality.PERFUNCTORY

    if _is_negative_feedback(normalized):
        return ReplyQuality.NEGATIVE
    if has_media:
        return ReplyQuality.MEDIA

    compact = re.sub(r"\s+", "", normalized).lower()
    compact_no_tail = re.sub(r"[!！。.~～]+$", "", compact) or compact
    if (
        len(compact) <= 1
        or compact in _PERFUNCTORY_TOKENS
        or compact_no_tail in _PERFUNCTORY_TOKENS
        or _EMOJI_ONLY_RE.match(normalized)
    ):
        return ReplyQuality.PERFUNCTORY

    if has_question(normalized):
        return ReplyQuality.QUESTION

    # 短回复不必然敷衍：“到了”“晚安”“在路上了”都是有效回应；
    # 只有整句都由语气词构成时才归为敷衍。
    if len(compact) <= max(1, min_substantive_length) and all(
        char in "嗯哦啊哈额呃噢唔好吧行可以收到没在滴哒" for char in compact_no_tail
    ):
        return ReplyQuality.PERFUNCTORY
    return ReplyQuality.SUBSTANTIVE


# ---------------------------------------------------------------------------
# 会话状态与意图
# ---------------------------------------------------------------------------
class ConversationState(str, Enum):
    IDLE = "idle"
    OPEN_THREAD = "open_thread"
    AWAITING_REPLY = "awaiting_reply"
    COOLING = "cooling"
    PAUSED = "paused"


CONVERSATION_STATE_LABELS = {
    ConversationState.IDLE: "空闲",
    ConversationState.OPEN_THREAD: "话题未结束",
    ConversationState.AWAITING_REPLY: "等待回应",
    ConversationState.COOLING: "降温中",
    ConversationState.PAUSED: "已暂停",
}


class Intent(str, Enum):
    SILENT = "silent"
    CONTINUE_TOPIC = "continue_topic"
    NEW_TOPIC = "new_topic"
    CARE = "care"
    SHARE_SELF = "share_self"
    ASK = "ask"


INTENT_LABELS = {
    Intent.SILENT: "暂不发言",
    Intent.CONTINUE_TOPIC: "延续话题",
    Intent.NEW_TOPIC: "开启新话题",
    Intent.CARE: "关心近况",
    Intent.SHARE_SELF: "分享自己",
    Intent.ASK: "具体提问",
}

INTENT_BRIEFS = {
    Intent.CONTINUE_TOPIC: (
        "接着上次没说完的话头随口补一句或回应一下，一两句短话就好，"
        "不用总结前文，也不必硬加问号。"
    ),
    Intent.NEW_TOPIC: (
        "抛一个轻巧的念头或刚撞见的小事，十几二十字就够，"
        "不用铺垫背景，也不用收尾感慨。"
    ),
    Intent.CARE: (
        "轻轻惦记一下对方最近的事或状态，点到为止、别催别说教，"
        "可以用一句平淡的话关心，不一定非要提问。"
    ),
    Intent.SHARE_SELF: (
        "随口提一句你这边的小事或吐槽，短一点，说完就停，"
        "不用写成一段细节描写，也不用硬把话头甩回给对方。"
    ),
    Intent.ASK: (
        "只问一个轻松具体、随手就能答的小问题，不查户口、不连问。"
    ),
}


# ---------------------------------------------------------------------------
# 文本工具
# ---------------------------------------------------------------------------
_PUNCT_RE = re.compile(
    r"[\s，,。.!！?？~～…、；;：:\"'“”‘’（）()\[\]【】<>《》\-—_/\\|]+"
)


def normalize_for_similarity(text: str) -> str:
    normalized = str(text or "").lower()
    normalized = _EMOJI_ONLY_RE.sub("", normalized)
    return _PUNCT_RE.sub("", normalized)


def _char_bigrams(value: str) -> set[str]:
    if len(value) < 2:
        return {value} if value else set()
    return {value[i : i + 2] for i in range(len(value) - 1)}


def text_similarity(left: str, right: str) -> float:
    """返回 0–1 的文本相似度，兼顾字符序列与二元组重合。"""
    a = normalize_for_similarity(left)
    b = normalize_for_similarity(right)
    if not a or not b:
        return 0.0
    sequence = SequenceMatcher(None, a, b).ratio()
    a_bigrams = _char_bigrams(a)
    b_bigrams = _char_bigrams(b)
    union = a_bigrams | b_bigrams
    jaccard = len(a_bigrams & b_bigrams) / len(union) if union else 0.0
    return max(sequence, jaccard)


def has_question(text: str) -> bool:
    content = str(text or "").strip()
    if not content:
        return False
    if "?" in content or "？" in content:
        return True
    if _QUESTION_NON_INTERROGATIVE_RE.search(content) and "吗" not in content:
        return False
    return bool(_QUESTION_INTERROGATIVE_RE.search(content))


# ---------------------------------------------------------------------------
# 发送计划
# ---------------------------------------------------------------------------
@dataclass
class PlannedBubble:
    """一条待发送气泡。"""

    text: str
    delay_seconds: float = 0.0


@dataclass
class DeliveryPlan:
    """一次主动消息的发送计划。"""

    bubbles: list[PlannedBubble] = field(default_factory=list)
    voice: bool = False
    ask_question: bool = False
    use_chain: bool = False
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "bubbles": [
                {"text": bubble.text, "delay_seconds": round(bubble.delay_seconds, 2)}
                for bubble in self.bubbles
            ],
            "voice": bool(self.voice),
            "ask_question": bool(self.ask_question),
            "use_chain": bool(self.use_chain),
            "reason": self.reason,
        }


_STICKER_TAG_RE = re.compile(
    r"<sticker\b[^>]*/>|<sticker\b[^>]*>.*?</sticker>",
    re.IGNORECASE | re.DOTALL,
)
_PUNCT_AND_SPACE_RE = re.compile(
    r"[\s\.,!?;:\"'`~\-—…·、。，！？；：“”‘’（）()\[\]【】《》「」『』～]+"
)


def _semantic_core(text: str) -> str:
    """提取剥离 `<sticker .../>` 标签和纯标点空白后的语义文本。"""
    without_tags = _STICKER_TAG_RE.sub("", str(text or ""))
    return _PUNCT_AND_SPACE_RE.sub("", without_tags)


def _split_sentences(text: str) -> list[str]:
    parts = re.split(
        r"(?<=[。！？!?…~～])(?![。！？!?…~～”’\"'\)\]】》」』])\s*|\n+",
        str(text or ""),
    )
    return [part.strip() for part in parts if part and part.strip()]


def _merge_short_or_punct_bubbles(bubbles: list[str]) -> list[str]:
    """把纯标点、纯标签或极短（<=1 个语义字）的气泡碎片并入相邻语义气泡。"""
    items = [str(item or "").strip() for item in bubbles if str(item or "").strip()]
    if len(items) <= 1:
        return items

    merged: list[str] = []
    pending_prefix = ""
    for item in items:
        candidate = f"{pending_prefix}{item}" if pending_prefix else item
        pending_prefix = ""
        if len(_semantic_core(candidate)) <= 1:
            if merged:
                merged[-1] = f"{merged[-1]}{candidate}"
            else:
                pending_prefix = candidate
            continue
        merged.append(candidate)

    if pending_prefix:
        if merged:
            merged[0] = f"{pending_prefix}{merged[0]}"
        else:
            merged.append(pending_prefix)
    return merged


def _strip_casual_period(bubble_text: str) -> str:
    """短小单句气泡去掉末尾生硬句号，保留问号/感叹号/波浪号/省略号。"""
    text = str(bubble_text or "").strip()
    if (
        len(text) <= 22
        and text.endswith("。")
        and not text.endswith("。。")
        and text.count("。") == 1
    ):
        return text[:-1].rstrip()
    return text


def _is_voice_suitable(text: str) -> bool:
    """过滤不适合转成语音的文本（链接、代码块、纯表情、过长文本）。"""
    content = str(text or "").strip()
    if not content or len(content) > 140:
        return False
    if "http://" in content or "https://" in content or "```" in content:
        return False
    if _EMOJI_ONLY_RE.match(content):
        return False
    return True


def _group_sentences(sentences: list[str], max_bubbles: int) -> list[str]:
    if len(sentences) <= max_bubbles:
        return sentences
    # 按累计长度均分，保证每条气泡不会太短或太长。
    total = sum(len(sentence) for sentence in sentences)
    target = total / max_bubbles
    groups: list[str] = []
    current = ""
    for sentence in sentences:
        if (
            current
            and len(current) + len(sentence) > target * 1.25
            and len(groups) < max_bubbles - 1
        ):
            groups.append(current)
            current = sentence
        else:
            current = current + sentence if current else sentence
    if current:
        groups.append(current)
    return groups[:max_bubbles]


def build_delivery_plan(
    text: str,
    settings: DeliveryPlanSettings,
    *,
    has_rich_chain: bool = False,
    voice_allowed: bool = False,
    rng: random.Random | None = None,
) -> DeliveryPlan:
    """根据文本长度与配置生成气泡级发送计划。"""
    generator = rng or random
    normalized = str(text or "").strip()

    if not settings.enabled:
        return DeliveryPlan(
            bubbles=[PlannedBubble(text=normalized, delay_seconds=0.0)],
            voice=bool(voice_allowed),
            ask_question=has_question(normalized),
            use_chain=has_rich_chain and not normalized,
            reason="delivery_plan_disabled",
        )

    if has_rich_chain and not normalized:
        return DeliveryPlan(
            bubbles=[PlannedBubble(text="", delay_seconds=0.0)],
            voice=False,
            ask_question=False,
            use_chain=True,
            reason="rich_chain",
        )

    if not normalized:
        return DeliveryPlan(reason="empty")

    explicit_lines = [line.strip() for line in normalized.splitlines() if line.strip()]
    if settings.max_bubbles > 1 and len(explicit_lines) >= 2:
        merged_lines = _merge_short_or_punct_bubbles(explicit_lines)
        groups = _group_sentences(merged_lines, settings.max_bubbles)
    elif len(normalized) <= settings.bubble_length_threshold or settings.max_bubbles <= 1:
        groups = [normalized]
    else:
        sentences = _merge_short_or_punct_bubbles(_split_sentences(normalized))
        groups = _group_sentences(sentences, settings.max_bubbles) or [normalized]

    groups = _merge_short_or_punct_bubbles(
        [_strip_casual_period(g) or g for g in groups]
    )

    first_delay = generator.uniform(
        min(settings.first_delay_min_seconds, settings.first_delay_max_seconds),
        max(settings.first_delay_min_seconds, settings.first_delay_max_seconds),
    )
    bubbles: list[PlannedBubble] = []
    total_delay = 0.0
    for index, group in enumerate(groups):
        if index == 0:
            delay = first_delay
        else:
            # 按即将发送气泡的字数模拟打字耗时，而不是上一条气泡的长度。
            upcoming_length = len(group)
            base = generator.uniform(
                min(
                    settings.inter_bubble_min_seconds,
                    settings.inter_bubble_max_seconds,
                ),
                max(
                    settings.inter_bubble_min_seconds,
                    settings.inter_bubble_max_seconds,
                ),
            )
            delay = base + min(3.5, upcoming_length * 0.08)
        if total_delay + delay > settings.max_total_delay_seconds:
            delay = max(0.0, settings.max_total_delay_seconds - total_delay)
        total_delay += delay
        bubbles.append(PlannedBubble(text=group, delay_seconds=delay))

    return DeliveryPlan(
        bubbles=bubbles,
        voice=bool(voice_allowed)
        and _is_voice_suitable(normalized)
        and generator.random() < settings.voice_probability,
        ask_question=has_question(normalized),
        reason="planned",
    )


def persona_energy_curve(hour: int) -> float:
    """一天中的精力曲线（0–1），仅用于制造合理的“作息感”。"""
    hour = int(hour) % 24
    if hour < 6:
        return 0.25
    if hour < 9:
        return 0.5
    if hour < 12:
        return 0.8
    if hour < 14:
        return 0.65
    if hour < 18:
        return 0.85
    if hour < 22:
        return 0.75
    return 0.45


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


def saturate(value: float) -> float:
    """把任意非负值压到 0–1。"""
    return clamp(1.0 - math.exp(-max(0.0, float(value))))
