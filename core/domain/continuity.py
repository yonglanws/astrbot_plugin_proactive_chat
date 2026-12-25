"""主动消息「情境化上下文关联」策略（纯函数，无 AstrBot 依赖）。

解决两个极端之间的平衡问题：
- 极端 A（死循环续集）：不管对方说没说、不管隔了多久，连续四五条死磕同一个道具/场景原地打转；
- 极端 B（生硬硬切）：强行禁止任何关联，每条主动消息都像频道乱跳、彼此毫无联系。

这里按**真实时间间隔、最近对话状态、未回复情况、以及连续追随次数**自动判断本轮关联强度：
- ``follow_chat``：刚刚聊过不久或有未闭环话头 → 优先顺着刚聊的内容自然往下接；
- ``echo_proactive``：上一条主动消息发出去不久（默认 <=10h）且尚未连着追太多次（<2）
  → 把上一条当作自己生活里真实发生过的事，自然推进（结果/后续/新小反应），不复述原场景；
- ``soft_bridge``：隔了一阵（10–24h）、刚聊收尾了、或同一条主动线已连跟 2 次
  → 顺着当时的氛围/时间线轻轻拐弯引出新事；找不到自然过渡就直接说新的，绝不硬凑「说到这个」；
- ``fresh_start``：沉默很久（>24h）、无可用前情、或刚被八股/重复拦截 → 自然翻篇，开启新话题。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .content_text import strip_sticker_tags

CONTINUITY_STREAK_KEY = "continuity_streak"
LAST_CONTINUITY_MODE_KEY = "last_continuity_mode"

MODE_FOLLOW_CHAT = "follow_chat"
MODE_ECHO_PROACTIVE = "echo_proactive"
MODE_SOFT_BRIDGE = "soft_bridge"
MODE_FRESH_START = "fresh_start"

# 时间阈值（秒）
_FOLLOW_CHAT_MAX_SECONDS = 12 * 3600
_ECHO_PROACTIVE_MAX_SECONDS = 10 * 3600
_SOFT_BRIDGE_MAX_SECONDS = 24 * 3600
_MAX_CONSECUTIVE_ECHOES = 2

_CLOSURE_RE = re.compile(
    r"(晚安|先睡了?|去睡了?|早点休息|拜拜|先忙了?|回头聊|明天聊|回聊|下次聊|good\s*night|bye)",
    re.IGNORECASE,
)
_RECENT_CHAT_TAG_RE = re.compile(
    r"<recent_chat>(.*?)</recent_chat>", re.DOTALL | re.IGNORECASE
)

MODE_LABELS: dict[str, str] = {
    MODE_FOLLOW_CHAT: "接住刚聊的话题",
    MODE_ECHO_PROACTIVE: "顺着上一条推进",
    MODE_SOFT_BRIDGE: "轻轻过渡换新",
    MODE_FRESH_START: "自然翻篇",
}


@dataclass(frozen=True)
class ContinuityDecision:
    """本轮主动消息的关联决策。"""

    mode: str
    label: str
    reason: str
    prompt_note: str
    skip_topic_pool: bool
    relax_last_motif: bool
    next_streak: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "label": self.label,
            "reason": self.reason,
            "prompt_note": self.prompt_note,
            "skip_topic_pool": self.skip_topic_pool,
            "relax_last_motif": self.relax_last_motif,
            "next_streak": self.next_streak,
        }


def _history_looks_closed(recent_texts: Sequence[str]) -> bool:
    for raw in list(recent_texts)[-2:]:
        text = strip_sticker_tags(str(raw or "")).strip()
        if text and len(text) <= 40 and _CLOSURE_RE.search(text):
            return True
    return False


def choose_continuity_mode(
    *,
    now: float,
    last_user_at: float = 0.0,
    last_proactive_at: float = 0.0,
    has_recent_proactive: bool = False,
    recent_chat_texts: Sequence[str] = (),
    user_open_loop_count: int = 0,
    continuity_streak: int = 0,
    unanswered_count: int = 0,
    intent: str = "",
    recently_blocked: bool = False,
    user_emotion: str = "",
) -> ContinuityDecision:
    """根据当前处境决定本轮与旧主动消息 / 刚聊内容的关联方式。"""
    streak = max(0, int(continuity_streak or 0))
    user_gap = max(0.0, now - float(last_user_at)) if last_user_at and last_user_at > 0 else float("inf")
    proactive_gap = (
        max(0.0, now - float(last_proactive_at))
        if last_proactive_at and last_proactive_at > 0
        else float("inf")
    )
    chat_closed = _history_looks_closed(recent_chat_texts)

    # 1) 刚被八股/重复守卫拦下：这一轮直接翻篇，防止反复撞同一堵墙。
    if recently_blocked:
        return ContinuityDecision(
            mode=MODE_FRESH_START,
            label=MODE_LABELS[MODE_FRESH_START],
            reason="recently_blocked",
            prompt_note="衔接方式：上一轮没发出去，这轮自然换个全新小切口，轻松开启就行。",
            skip_topic_pool=False,
            relax_last_motif=False,
            next_streak=0,
        )

    # 2) 对方刚发过话、还没收尾、且情绪明显或有未说完的话头：优先接住对方！
    has_fresh_user_chat = (
        user_gap <= _FOLLOW_CHAT_MAX_SECONDS
        and (user_gap <= proactive_gap or last_proactive_at <= 0)
        and not chat_closed
    )
    if (
        (has_fresh_user_chat and (user_emotion in {"low", "tired", "stressed"} or intent == "continue_topic"))
        or (intent == "continue_topic" and user_open_loop_count > 0)
        or (has_fresh_user_chat and unanswered_count == 0 and bool(recent_chat_texts))
    ):
        return ContinuityDecision(
            mode=MODE_FOLLOW_CHAT,
            label=MODE_LABELS[MODE_FOLLOW_CHAT],
            reason="recent_user_chat",
            prompt_note=(
                "衔接方式（顺着刚聊的内容）：自然接住最近聊天里的余温、细节或对方还没说完的话头往下说，"
                "不用重新起头，也别复述原话或硬塞「突然想起你」。"
            ),
            skip_topic_pool=True,
            relax_last_motif=True,
            next_streak=0,
        )

    # 3) 上一条主动消息就在这阵子（<=10h），且连续追随未超上限：推进自己的前情。
    if (
        has_recent_proactive
        and proactive_gap <= _ECHO_PROACTIVE_MAX_SECONDS
        and streak < _MAX_CONSECUTIVE_ECHOES
        and intent != "new_topic"
    ):
        if unanswered_count >= 2:
            # 未回复次数较高时只做最轻的“后来怎样了”一句收尾，绝不缠人或提问。
            note = (
                "衔接方式（顺手轻接上一条）：上一条主动消息你刚提过那件事，"
                "可以很轻地补一句后来的小结果或此刻状态（不用解释背景、不提问、别复述原句），"
                "若感觉接起来太刻意，就自然说眼前的事。"
            )
        else:
            note = (
                "衔接方式（顺着上一条推进）：可以参考你上一条主动消息里的事，自然往下推进一小步"
                "（比如后来的结果、解决没、吃完/忙完的感受、或顺带发生的小插曲）；"
                "要往前走一步，别把同一句话换个词再讲一遍。如果确实没什么好续的，再轻轻转到眼前的小事。"
            )
        return ContinuityDecision(
            mode=MODE_ECHO_PROACTIVE,
            label=MODE_LABELS[MODE_ECHO_PROACTIVE],
            reason=f"echo_recent_proactive_streak_{streak}",
            prompt_note=note,
            skip_topic_pool=True,
            relax_last_motif=True,
            next_streak=streak + 1,
        )

    # 4) 隔了一阵（<=24h）、刚聊已收尾、或同一条主动线已连跟够了：轻轻过渡到新事。
    if (
        (has_recent_proactive and proactive_gap <= _SOFT_BRIDGE_MAX_SECONDS)
        or (chat_closed and user_gap <= _SOFT_BRIDGE_MAX_SECONDS)
        or (has_recent_proactive and streak >= _MAX_CONSECUTIVE_ECHOES and proactive_gap <= _SOFT_BRIDGE_MAX_SECONDS)
    ):
        reason = (
            "streak_cap_soft_bridge"
            if streak >= _MAX_CONSECUTIVE_ECHOES
            else ("chat_closed_soft_bridge" if chat_closed else "time_gap_soft_bridge")
        )
        return ContinuityDecision(
            mode=MODE_SOFT_BRIDGE,
            label=MODE_LABELS[MODE_SOFT_BRIDGE],
            reason=reason,
            prompt_note=(
                "衔接方式（轻轻过渡）：可以借上一条消息或刚聊过的情绪、状态或时间线顺势引出新话题"
                "（比如前面还在犯困/忙着/念叨吃的，这会儿有了新状态），别硬转也别强行说「说到这个」；"
                "如果没法自然衔接，就直接聊眼前的新鲜小事。"
            ),
            skip_topic_pool=False,
            relax_last_motif=True,
            next_streak=0,
        )

    # 5) 沉默很久或没有前情：自然翻篇。
    return ContinuityDecision(
        mode=MODE_FRESH_START,
        label=MODE_LABELS[MODE_FRESH_START],
        reason="fresh_start",
        prompt_note="衔接方式（自然翻篇）：离上次联系已经过了一阵子，不用硬扯旧话题，像新时段里随手打个招呼聊点眼前的事。",
        skip_topic_pool=False,
        relax_last_motif=False,
        next_streak=0,
    )


def extract_recent_chat_excerpt(
    *,
    history: Sequence[Any] = (),
    platform_context: str = "",
    limit: int = 6,
    max_line_chars: int = 90,
) -> list[str]:
    """统一提取最近对话行，兼容 conversation_history 与 platform_message_history 两种模式。

    解决生产环境下 ``source_mode == platform_message_history`` 时 ``history`` 为空、
    导致 Planner 看不到任何近期聊天的盲区。
    """
    lines: list[str] = []
    if history:
        for item in list(history)[-max(1, limit) :]:
            if isinstance(item, dict):
                role = str(item.get("role") or "unknown")
                content = str(item.get("content") or "")
            else:
                role = str(getattr(item, "role", "unknown") or "unknown")
                content = str(getattr(item, "content", "") or "")
            cleaned = " ".join(strip_sticker_tags(content).split())
            if cleaned:
                lines.append(f"{role}: {cleaned[:max_line_chars]}")
        if lines:
            return lines

    if platform_context:
        match = _RECENT_CHAT_TAG_RE.search(platform_context)
        body = match.group(1) if match else platform_context
        for raw_line in body.splitlines():
            line = " ".join(strip_sticker_tags(raw_line).split())
            if not line:
                continue
            if line.startswith("<") or line.startswith("以下是你们最近"):
                continue
            lines.append(line[:max_line_chars])
        if lines:
            return lines[-max(1, limit) :]
    return []


def extract_user_only_texts(
    chat_lines: Sequence[str],
    *,
    persona_name: str = "",
    limit: int = 2,
) -> list[str]:
    """从格式化后的聊天行里只提取对方（用户）说的话，避免把 Bot 自己的吐槽误判成对方情绪。"""
    bot_senders = {"assistant", "bot", "我", "ai", "system"}
    pname = str(persona_name or "").strip().lower()
    if pname:
        bot_senders.add(pname)
    user_texts: list[str] = []
    for raw in chat_lines:
        line = str(raw or "").strip()
        if not line or line.startswith("---") or line.startswith("<") or ":" not in line:
            continue
        sender, _, body = line.partition(":")
        sender_norm = sender.strip().lower()
        if sender_norm in bot_senders:
            continue
        cleaned = body.strip()
        if cleaned:
            user_texts.append(cleaned)
    return user_texts[-max(1, limit) :]


def format_recent_proactive_context(
    texts: Sequence[str],
    *,
    timestamps: Sequence[float] = (),
    now: float | None = None,
    format_gap: Any = None,
    limit: int = 3,
) -> list[str]:
    """把最近主动消息整理成带时间感的短列表，供模型判断是否自然推进。"""
    items: list[str] = []
    tail_texts = list(texts)[-max(1, limit) :]
    tail_ts = list(timestamps)[-len(tail_texts) :] if timestamps else []
    for idx, raw in enumerate(tail_texts):
        cleaned = " ".join(strip_sticker_tags(str(raw or "")).split())
        if not cleaned:
            continue
        gap_prefix = ""
        if (
            idx < len(tail_ts)
            and isinstance(tail_ts[idx], (int, float))
            and tail_ts[idx] > 0
            and now is not None
            and callable(format_gap)
        ):
            try:
                gap_prefix = f"[{format_gap(max(0.0, now - float(tail_ts[idx])))}] "
            except Exception:
                gap_prefix = ""
        items.append(f"{gap_prefix}{cleaned[:70]}")
    return items


__all__ = [
    "CONTINUITY_STREAK_KEY",
    "LAST_CONTINUITY_MODE_KEY",
    "MODE_ECHO_PROACTIVE",
    "MODE_FOLLOW_CHAT",
    "MODE_FRESH_START",
    "MODE_LABELS",
    "MODE_SOFT_BRIDGE",
    "ContinuityDecision",
    "choose_continuity_mode",
    "extract_recent_chat_excerpt",
    "extract_user_only_texts",
    "format_recent_proactive_context",
]
