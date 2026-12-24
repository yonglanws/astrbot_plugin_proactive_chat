"""私聊主动消息的「发消息节奏/形态」采样与自然语境化工具（纯逻辑，无 AstrBot 依赖）。

解决两个最核心的“不像真人”问题：
1. **形态同质化**：如果每轮都只要求“写 10–35 字”，模型会永远塌缩成同一长度的完整陈述句。
   这里每轮按精力、未回复次数、对方说话习惯与最近用过的节奏，轮换不同的真实打字节奏
   （超短一句冒泡 / 两条不对称换行短气泡 / 碎碎念半截话 / 直接反应槽点 / 轻问 / 稍展开两句）。
2. **冷冰冰的 RPG 面板感**：把原本 15 行 key-value 遥测清单翻译成几句自然的人话处境提示，
   让模型像“顺手看了一眼聊天记录、突然想敲句话”，而不是在执行填写表单的任务。
"""

from __future__ import annotations

import random
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any


TEXTING_BEATS_KEY = "last_texting_beats"
LAST_HOLIDAY_KEY = "last_holiday_mentioned_date"
MAX_RECENT_BEATS = 6

# ---------------------------------------------------------------------------
# 情绪感知（零 LLM 成本轻量规则）
# ---------------------------------------------------------------------------
_EMOTION_LOW_RE = re.compile(
    r"(好难过|很难过|好伤心|想哭|哭了|难受|委屈|崩溃|破防|心累|绝望|失败了|挂了|"
    r"没考好|考砸|被骂|分手|吵架|不开心|心情不好|好惨|倒霉透|算了吧|没意思)"
)
_EMOTION_STRESSED_RE = re.compile(
    r"(好忙|忙炸|忙死了|压力好大|焦虑|慌了|赶不完|deadline|ddl|熬大夜|通宵|"
    r"加班|考前|要面试|明天考|紧张死了)",
    re.IGNORECASE,
)
_EMOTION_TIRED_RE = re.compile(
    r"(好困|困死了|好累|累死了|累趴|头疼|头痛|发烧|感冒|生病|胃疼|肚子疼|"
    r"没睡好|失眠|虚脱|动不了|躺尸)"
)
_EMOTION_HAPPY_RE = re.compile(
    r"(好开心|超开心|太好了|过了|考过了|拿到offer|中奖|出货|出金|抽到|爽爆|"
    r"幸福|太棒了|终于搞定|成功了|赢了)",
    re.IGNORECASE,
)

EMOTION_TONE_NOTES: dict[str, str] = {
    "low": "对方刚才听着有点难受/低落，语气放软放轻、陪一句就行，别讲冷笑话、别灌鸡汤、别追问。",
    "stressed": "对方刚才听着压力大/在赶事，说句最不添堵的轻话，别布置问题、别催进度。",
    "tired": "对方刚才听着累了/不舒服，简短温柔一点，别长篇大论也别机械催喝水睡觉。",
    "happy": "对方刚才挺开心的，语气可以轻快一点，顺着高兴劲简单接一下。",
}


def detect_user_emotion(texts: Sequence[str]) -> str:
    """从最近 1–2 条用户消息里识别轻量情绪标签（返回空串表示无明显情绪）。"""
    joined = " ".join(str(t or "").strip() for t in list(texts)[-2:] if str(t or "").strip())
    if not joined:
        return ""
    if _EMOTION_LOW_RE.search(joined):
        return "low"
    if _EMOTION_TIRED_RE.search(joined):
        return "tired"
    if _EMOTION_STRESSED_RE.search(joined):
        return "stressed"
    if _EMOTION_HAPPY_RE.search(joined):
        return "happy"
    return ""


# ---------------------------------------------------------------------------
# 极简人格作息/打字指纹
# ---------------------------------------------------------------------------
_ARCHETYPE_NIGHT_OWL_RE = re.compile(
    r"(夜猫|熬夜|深夜|凌晨|通宵|Nightcord|25点|25時|25时|昼伏夜出|夜行)",
    re.IGNORECASE,
)
_ARCHETYPE_COOL_QUIET_RE = re.compile(
    r"(寡言|话少|冷淡|安静|沉稳|克制|三无|面无表情|内向|高冷|淡漠|惜字如金)"
)
_ARCHETYPE_ENERGETIC_RE = re.compile(
    r"(元气|活泼|开朗|热闹|亢奋|大嗓门|元气满满|活力十足|蹦蹦跳跳|啦啦|哇达西)"
)


def infer_persona_archetype(system_prompt: str) -> str:
    """从人格设定文本推导极简作息/打字指纹（无需逐个角色配置）。"""
    text = str(system_prompt or "")
    if not text:
        return "default"
    if _ARCHETYPE_NIGHT_OWL_RE.search(text):
        return "night_owl"
    if _ARCHETYPE_COOL_QUIET_RE.search(text):
        return "cool_quiet"
    if _ARCHETYPE_ENERGETIC_RE.search(text):
        return "energetic"
    return "default"


def persona_energy_curve_for(hour: int, archetype: str = "default") -> float:
    """按人格指纹返回一天中的精力曲线（0–1）。"""
    h = int(hour) % 24
    if archetype == "night_owl":
        if 2 <= h < 6:
            return 0.45
        if 6 <= h < 12:
            return 0.3
        if 12 <= h < 17:
            return 0.6
        if 17 <= h < 23:
            return 0.85
        return 0.9
    if archetype == "energetic":
        if h < 6:
            return 0.2
        if h < 8:
            return 0.55
        if h < 12:
            return 0.92
        if h < 14:
            return 0.78
        if h < 19:
            return 0.95
        if h < 22:
            return 0.8
        return 0.4
    if archetype == "cool_quiet":
        if h < 6:
            return 0.25
        if h < 10:
            return 0.42
        if h < 18:
            return 0.62
        if h < 22:
            return 0.68
        return 0.48
    # default
    if h < 6:
        return 0.25
    if h < 9:
        return 0.5
    if h < 12:
        return 0.8
    if h < 14:
        return 0.65
    if h < 18:
        return 0.85
    if h < 22:
        return 0.75
    return 0.45


# ---------------------------------------------------------------------------
# 模糊时段感 & 节日防复读
# ---------------------------------------------------------------------------
_WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_HOLIDAY_RE = re.compile(
    r"(平安夜|圣诞|元旦|跨年|春节|除夕|大年初一|元宵|情人节|七夕|端午|中秋|国庆|万圣节|愚人节)"
)


def format_fuzzy_time(dt: datetime) -> str:
    """把精确时间戳压成自然时段感（如「周五凌晨」「周六午后」），避免模型机械报时或硬凹节日。"""
    day = _WEEKDAY_ZH[dt.weekday()]
    h = dt.hour
    if 0 <= h < 5:
        slot = "凌晨"
    elif 5 <= h < 8:
        slot = "清早"
    elif 8 <= h < 11:
        slot = "上午"
    elif 11 <= h < 13:
        slot = "中午"
    elif 13 <= h < 17:
        slot = "下午"
    elif 17 <= h < 19:
        slot = "傍晚"
    elif 19 <= h < 22:
        slot = "晚上"
    else:
        slot = "深夜"
    return f"{day}{slot}"


def detect_holiday_mention(text: str) -> str:
    """若文本提到常见节日词，返回命中的节日名，否则返回空字符串。"""
    match = _HOLIDAY_RE.search(str(text or ""))
    return match.group(1) if match else ""


@dataclass(frozen=True)
class TextingBeat:
    """一种真人私聊发消息的节奏/形态（只管怎么发，不管具体内容）。"""

    id: str
    label: str
    hint: str
    max_chars: int
    allow_question: bool = False
    prefer_split: bool = False


TEXTING_BEATS: tuple[TextingBeat, ...] = (
    TextingBeat(
        id="ultra_short",
        label="轻短一句",
        hint="10–18 字轻松说一句完整的话，自然点，别写成没头没尾的暗号。",
        max_chars=24,
        allow_question=False,
    ),
    TextingBeat(
        id="double_text",
        label="两条自然短气泡",
        hint="用换行分成两条消息：第一行 4–14 字起头或抛出反应，第二行 12–28 字补一个具体小细节或想法，像真人连发两条。",
        max_chars=52,
        allow_question=False,
        prefer_split=True,
    ),
    TextingBeat(
        id="casual_drop",
        label="轻松一两句",
        hint="18–36 字大白话，一两句自然说清楚一件事或小念头，口语化、有生活气，说完就停。",
        max_chars=44,
        allow_question=False,
    ),
    TextingBeat(
        id="tiny_reaction",
        label="吐槽加一句细节",
        hint="16–32 字先说你的反应或吐槽，再顺手带一句为什么，让人一眼看懂你在说啥，别铺垫一大段。",
        max_chars=38,
        allow_question=False,
    ),
    TextingBeat(
        id="light_ping",
        label="轻松聊带一小问",
        hint="16–32 字先随口说点自己的小事或想法，再轻飘飘问一个容易回的问题，别查户口。",
        max_chars=38,
        allow_question=True,
    ),
    TextingBeat(
        id="chatty_share",
        label="多聊两三句",
        hint="28–52 字像跟熟人分享件好玩的事，自然用换行分成 2 条短气泡，有画面但保持口语，别写书面散文或总结升华。",
        max_chars=60,
        allow_question=False,
        prefer_split=True,
    ),
)

_BEATS_BY_ID = {beat.id: beat for beat in TEXTING_BEATS}


def get_beat_by_id(beat_id: str) -> TextingBeat | None:
    return _BEATS_BY_ID.get(str(beat_id or "").strip())


def format_unanswered_calibration(unanswered_count: int) -> str:
    """按连续未回复次数给出符合真人社交直觉的分寸提示。"""
    count = max(0, int(unanswered_count or 0))
    if count <= 0:
        return "之前聊完没有欠回复，像平时一样自然说一两句就行。"
    if count == 1:
        return "上一条对方还没回（可能正忙或没看手机），这轮轻松自然一点，换件好玩的事，别追问也别委屈。"
    if count == 2:
        return "连着 2 条没收到回复了，像顺手留个轻松小纸条：简短一两句、零压力、不提问，也别提没回的事。"
    return f"已经连着 {count} 条没回复了，只发一条轻巧不打扰的冒泡（20 字左右、不提问、绝不催或表达失落）。"


def choose_texting_beat(
    *,
    unanswered_count: int = 0,
    energy: float = 0.6,
    user_avg_length: float | None = None,
    last_had_question: bool = False,
    intent: str = "",
    user_emotion: str = "",
    archetype: str = "default",
    recent_beat_ids: Sequence[str] = (),
    rng: random.Random | None = None,
) -> TextingBeat:
    """按当前处境随机抽取一种打字节奏，尽量避开最近刚用过的形态。"""
    generator = rng or random
    count = max(0, int(unanswered_count or 0))
    energy_val = max(0.0, min(1.0, float(energy if energy is not None else 0.6)))
    question_allowed = (not last_had_question) and count < 2

    weights: dict[str, float] = {
        "ultra_short": 0.45,
        "double_text": 2.6,
        "casual_drop": 2.4,
        "tiny_reaction": 1.6,
        "light_ping": 1.2 if question_allowed else 0.0,
        "chatty_share": 1.8 if count == 0 else (0.9 if count == 1 else 0.0),
    }

    # 未回复越多，越轻越短，不给对方压迫感，但仍保持自然完整。
    if count == 1:
        weights["ultra_short"] *= 1.3
        weights["casual_drop"] *= 1.15
        weights["chatty_share"] *= 0.65
    elif count >= 2:
        weights["ultra_short"] *= 1.8
        weights["tiny_reaction"] *= 1.2
        weights["casual_drop"] *= 1.1
        weights["double_text"] *= 0.85
        weights["chatty_share"] = 0.0
        weights["light_ping"] = 0.0

    # 对方平时消息很短时，温和调短一点，但不要压成 8 字暗号。
    if isinstance(user_avg_length, (int, float)) and user_avg_length > 0:
        if user_avg_length <= 10:
            weights["ultra_short"] *= 1.35
            weights["double_text"] *= 1.15
            weights["chatty_share"] *= 0.65
        elif user_avg_length >= 30 and count == 0:
            weights["chatty_share"] *= 1.5

    # 低精力时自然话少一些，但仍保持可接话。
    if energy_val < 0.35:
        weights["ultra_short"] *= 1.4
        weights["double_text"] *= 0.85
        weights["chatty_share"] *= 0.4

    # 对方情绪低落/疲惫/压力大时，收掉搞笑吐槽与长段闲聊。
    if user_emotion in {"low", "tired", "stressed"}:
        weights["tiny_reaction"] = 0.0
        weights["chatty_share"] = 0.0
        weights["light_ping"] = 0.0
        weights["ultra_short"] *= 1.8
        weights["casual_drop"] *= 1.4

    # 人格指纹微调打字习惯。
    if archetype == "cool_quiet":
        weights["ultra_short"] *= 1.9
        weights["double_text"] *= 0.6
        weights["chatty_share"] *= 0.3
        weights["light_ping"] *= 0.6
    elif archetype == "energetic":
        weights["double_text"] *= 1.5
        weights["tiny_reaction"] *= 1.3
        if count == 0:
            weights["chatty_share"] *= 1.3

    # 意图微调（仅温和加权，不写死）。
    if intent == "ask" and question_allowed:
        weights["light_ping"] = max(weights["light_ping"], 1.8)
    elif intent == "continue_topic" and count == 0:
        weights["casual_drop"] *= 1.3
        weights["double_text"] *= 1.2

    # 避开最近 2 条刚用过的节奏，打破单调感。
    recent_tail = [str(b) for b in list(recent_beat_ids)[-2:] if str(b or "").strip()]
    for beat_id in recent_tail:
        if beat_id in weights and weights[beat_id] > 0:
            weights[beat_id] *= 0.25 if beat_id == recent_tail[-1] else 0.55

    candidates = [beat for beat in TEXTING_BEATS if weights.get(beat.id, 0.0) > 0]
    if not candidates:
        return _BEATS_BY_ID["ultra_short"]
    candidate_weights = [max(0.01, weights[beat.id]) for beat in candidates]
    return generator.choices(candidates, weights=candidate_weights, k=1)[0]


def contrast_anchor() -> str:
    """一行极简对比：把 LLM 从“舞台旁白写手”拉回“手机打字朋友”，同时给出自然两句的长度锚点。"""
    return "口感对比：像朋友随手发（「手弹麻了，副歌还是抢拍\n算了明天再练，先去躺会儿」），别像旁白写小说（「指腹僵得发木，只能把琴架上让它凉快去」）。"


def format_situation_note(
    *,
    current_time: str = "",
    unanswered_count: int = 0,
    tier_label: str = "",
    state_label: str = "",
    last_user_gap: str = "",
    last_proactive_gap: str = "",
    last_history_gap: str = "",
    mood_label: str = "",
    energy_percent: int | None = None,
    activity: str = "",
    active_hours_label: str = "",
    intent_label: str = "",
    intent_brief: str = "",
    profile_summary: str = "",
) -> list[str]:
    """把运行时状态揉成几行自然人话处境描述，替代生硬的遥测字段墙。"""
    lines: list[str] = []

    meta_parts: list[str] = []
    if current_time:
        meta_parts.append(current_time)
    if state_label:
        meta_parts.append(state_label)
    if tier_label:
        meta_parts.append(f"平时氛围{tier_label}")
    if last_user_gap:
        meta_parts.append(f"对方上次说话在{last_user_gap}")
    if last_proactive_gap:
        meta_parts.append(f"你上次主动发消息在{last_proactive_gap}")
    if last_history_gap:
        meta_parts.append(f"距上一条历史消息 {last_history_gap}")
    if active_hours_label and active_hours_label != "样本不足":
        meta_parts.append(f"对方常在 {active_hours_label} 活跃")
    if meta_parts:
        lines.append("处境：" + "，".join(meta_parts) + "。")

    # 未回复分寸
    lines.append(format_unanswered_calibration(unanswered_count))

    # 自己此刻状态
    if mood_label or energy_percent is not None or activity:
        self_parts: list[str] = []
        if mood_label:
            self_parts.append(mood_label)
        if energy_percent is not None:
            self_parts.append(f"精力 {energy_percent}%")
        if activity:
            self_parts.append(activity)
        lines.append("你此刻：" + "，".join(self_parts) + "（状态低就少说点）。")

    if intent_label:
        lines.append(
            f"大概想：{intent_label}" + (f"——{intent_brief}" if intent_brief else "")
        )

    if profile_summary:
        lines.append(f"对方平时：{profile_summary}")

    return lines


def should_skip_topic_pool(
    *,
    unanswered_count: int = 0,
    user_open_loop_count: int = 0,
    intent: str = "",
) -> bool:
    """判断本轮是否应该跳过随机话题角度菜单。

    当连续未回复 >= 2（只需极轻短冒泡）或对方留有真实未闭环话头且本轮延续话题时，
    注入 3 条无关的“自我汇报选题卡”反而会诱发长篇小作文。
    """
    if max(0, int(unanswered_count or 0)) >= 2:
        return True
    if intent == "continue_topic" and max(0, int(user_open_loop_count or 0)) > 0:
        return True
    return False


__all__ = [
    "EMOTION_TONE_NOTES",
    "LAST_HOLIDAY_KEY",
    "MAX_RECENT_BEATS",
    "TEXTING_BEATS",
    "TEXTING_BEATS_KEY",
    "TextingBeat",
    "choose_texting_beat",
    "contrast_anchor",
    "detect_holiday_mention",
    "detect_user_emotion",
    "format_fuzzy_time",
    "format_situation_note",
    "format_unanswered_calibration",
    "get_beat_by_id",
    "infer_persona_archetype",
    "persona_energy_curve_for",
    "should_skip_topic_pool",
]
