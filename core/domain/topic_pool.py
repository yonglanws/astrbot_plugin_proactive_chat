"""主动消息「话题角度池」纯逻辑。

主动消息八股的根因是模型每次都从同一批套路里取题：回忆对方、自述后查岗、
催吃饭睡觉。这里提供一批**与具体人设无关的切入角度**，由模型结合自己的人设
和此刻状态展开成具体内容；会话级记录「最近用过哪些角度」，按冷却随机抽取
候选，从而让主动消息在角度层面轮换，而不是永远回到同一句式。

本模块只做纯逻辑（可单测），持久化与配置解析在 services/topic_pool_service.py。
"""

from __future__ import annotations

import random
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TopicAngle:
    """一个可切入的话题角度。"""

    id: str
    label: str
    hint: str
    keywords: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "hint": self.hint,
            "keywords": list(self.keywords),
        }


# 内置角度池：只给「从哪切入」，不给具体内容，避免和人格冲突。
BUILTIN_ANGLES: tuple[TopicAngle, ...] = (
    TopicAngle(
        "now_doing",
        "此刻手头的小事",
        "说你此刻正在做/刚做完的一件具体小事（练什么、写什么、在忙什么），"
        "带上一个细节，不要问对方在干嘛。",
        ("刚", "正在", "在练", "在写", "在忙", "刚做完", "收工", "完工"),
    ),
    TopicAngle(
        "just_saw",
        "刚刚看到/听到的细节",
        "说一个你刚刚看到、听到或闻到的具体画面（路人、猫、便利店、屏幕、"
        "窗外），像随手拍给对方看一样。",
        ("看到", "听到", "路过", "窗外", "便利店", "猫", "地铁", "屏幕"),
    ),
    TopicAngle(
        "small_progress",
        "自己的一点进展",
        "说你最近在推进的一件事有了什么小进展或小成果，语气轻，不求夸奖。",
        ("终于", "搞定", "顺了", "进步", "完成", "改完", "练会"),
    ),
    TopicAngle(
        "small_rant",
        "一个无恶意的小吐槽",
        "吐槽一件今天遇到的倒霉小事或小麻烦，只吐槽，不索取安慰，也不反问。",
        ("烦", "离谱", "服了", "崩溃", "又", "结果", "居然"),
    ),
    TopicAngle(
        "new_thing",
        "新发现/新学会的东西",
        "分享一个你最近新发现、新学会或新买的东西，说清它哪里有意思。",
        ("发现", "新", "学会", "买了", "第一次", "原来"),
    ),
    TopicAngle(
        "food_self",
        "自己在吃的东西",
        "只说你正在吃/刚吃到的具体食物和它的味道，不要问对方吃了没。",
        ("吃", "喝", "面", "饭", "面包", "咖啡", "奶茶", "薯条", "味道"),
    ),
    TopicAngle(
        "plan_ahead",
        "接下来的一个小计划",
        "说你接下来打算做的一件具体小事（周末、明天、散场后），带一点期待。",
        ("打算", "准备", "明天", "周末", "下次", "想去", "要"),
    ),
    TopicAngle(
        "body_state",
        "自己的身体/作息状态",
        "只说你自己现在的身体或作息状态（困、饿、眼睛酸、刚醒），不催对方。",
        ("困", "饿", "眼睛", "腰", "刚醒", "累", "打哈欠"),
    ),
    TopicAngle(
        "weather_scene",
        "天气/季节/环境",
        "从天气、季节或此刻的环境变化切入，说你被它影响到的一个具体细节。",
        ("风", "降温", "下雨", "太阳", "冷", "热", "天气", "换季"),
    ),
    TopicAngle(
        "media_detail",
        "在听/在看/在玩的具体细节",
        "说你最近在听、在看或在玩的某个具体作品里的一个细节，不要泛泛推荐。",
        ("歌", "曲", "番", "剧", "电影", "游戏", "谱", "MV", "打"),
    ),
    TopicAngle(
        "object_pet",
        "身边的物件/宠物/植物",
        "说你身边某个物件、宠物或植物的近况，像给它一个特写。",
        ("猫", "狗", "龟", "娃娃", "植物", "书桌", "杯子", "键盘"),
    ),
    TopicAngle(
        "random_thought",
        "突然冒出的念头",
        "抛出一个突然冒出来的念头、冷知识或梗，自言自语式地说出来。",
        ("突然", "忽然", "想到", "好奇", "原来", "话说"),
    ),
    TopicAngle(
        "open_question",
        "一个开放式问题",
        "问一个具体的、容易回答的开放式问题（不要问在干嘛/吃了吗/睡了吗，"
        "也不要查户口式连问）。",
        ("你觉得", "你会", "有没有", "哪个", "为什么", "怎么"),
    ),
    TopicAngle(
        "pure_vibe",
        "一句纯感叹",
        "只发一句感叹或废话，不带任何问题，把话头留给对方自由接。",
        ("啊", "唉", "呜", "哈哈", "嗯", "好", "爽"),
    ),
    TopicAngle(
        "show_something",
        "想给对方看的东西",
        "描述一个你想发给对方看的东西（一张图、一段素材、一个成品），"
        "说清它长什么样。",
        ("给你看", "拍", "录", "成品", "截图", "素材", "图"),
    ),
    TopicAngle(
        "self_memory",
        "自己的一段小回忆",
        "讲你自己的一段小回忆或以前的一件小事——是回忆你自己，不是回忆对方。",
        ("以前", "小时候", "记得我", "那会儿", "当年"),
    ),
)

_CUSTOM_ID_PREFIX = "custom:"
_LABEL_SPLIT_RE = re.compile(r"[|｜:：]")
_WORD_CHAR_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")


def parse_custom_angles(raw: str) -> list[TopicAngle]:
    """解析用户自定义角度：每行一条，支持 ``角度名｜提示`` 或只写角度名。"""
    angles: list[TopicAngle] = []
    seen: set[str] = set()
    for line in str(raw or "").splitlines():
        content = line.strip()
        if not content or content.startswith("#"):
            continue
        parts = _LABEL_SPLIT_RE.split(content, maxsplit=1)
        label = parts[0].strip()
        hint = parts[1].strip() if len(parts) > 1 else ""
        if not label:
            continue
        angle_id = f"{_CUSTOM_ID_PREFIX}{label}"
        if angle_id in seen:
            continue
        seen.add(angle_id)
        angles.append(
            TopicAngle(
                id=angle_id,
                label=label,
                hint=hint or f"围绕「{label}」说一件具体的小事。",
                keywords=(),
            )
        )
    return angles


def merge_angles(
    custom: Iterable[TopicAngle], builtin: Sequence[TopicAngle] = BUILTIN_ANGLES
) -> list[TopicAngle]:
    """自定义角度优先，其后是内置角度；同 id 去重。"""
    merged: list[TopicAngle] = []
    seen: set[str] = set()
    for angle in list(custom) + list(builtin):
        if angle.id in seen:
            continue
        seen.add(angle.id)
        merged.append(angle)
    return merged


def select_candidates(
    angles: Sequence[TopicAngle],
    used: Mapping[str, float] | None = None,
    *,
    now: float | None = None,
    count: int = 3,
    cooldown_hours: float = 12.0,
    rng: random.Random | None = None,
) -> list[TopicAngle]:
    """按冷却与新鲜度随机抽取候选角度（不放回）。

    优先级：从未用过 > 冷却期已过（按「多久没用」加权随机）> 冷却期内
    （仅在候选不够时按最久没用补位）。只要新鲜角度够用，就绝不会给出
    冷却期内的角度。
    """
    pool = list(angles)
    if not pool:
        return []
    timestamp = float(now if now is not None else time.time())
    used_map = {
        str(key): float(value)
        for key, value in (used or {}).items()
        if isinstance(value, (int, float))
    }
    generator = rng or random
    cooldown_seconds = max(0.0, float(cooldown_hours)) * 3600.0
    target = max(1, min(int(count), len(pool)))

    def _last_used(angle: TopicAngle) -> float:
        value = used_map.get(angle.id, 0.0)
        return value if value > 0 else 0.0

    def _age(angle: TopicAngle) -> float:
        last = _last_used(angle)
        if last <= 0:
            return float("inf")
        return max(0.0, timestamp - last)

    never_used = [angle for angle in pool if _last_used(angle) <= 0]
    fresh = [
        angle
        for angle in pool
        if _last_used(angle) > 0 and _age(angle) >= cooldown_seconds
    ]
    stale = sorted(
        (
            angle
            for angle in pool
            if _last_used(angle) > 0 and _age(angle) < cooldown_seconds
        ),
        key=_age,
        reverse=True,
    )

    picked: list[TopicAngle] = []

    def _take_weighted(group: list[TopicAngle], limit: int) -> None:
        remaining = list(group)
        while remaining and len(picked) < limit:
            weights: list[float] = []
            for angle in remaining:
                age = _age(angle)
                if age == float("inf"):
                    weights.append(1.0)
                elif cooldown_seconds <= 0:
                    weights.append(0.5)
                else:
                    ratio = min(1.0, age / (cooldown_seconds * 3))
                    weights.append(0.35 + 0.65 * ratio)
            chosen = generator.choices(
                remaining, weights=[max(0.01, w) for w in weights], k=1
            )[0]
            picked.append(chosen)
            remaining.remove(chosen)

    # 1) 从未用过的角度优先（内部随机）。
    _take_weighted(never_used, target)
    # 2) 冷却期已过的角度，按「多久没用」加权随机。
    if len(picked) < target:
        _take_weighted(fresh, target)
    # 3) 还不够才允许补冷却期内的角度，且取最久没用的。
    for angle in stale:
        if len(picked) >= target:
            break
        picked.append(angle)
    return picked


def format_candidates_block(
    candidates: Sequence[TopicAngle],
    *,
    recent_labels: Sequence[str] = (),
    intent: str = "",
) -> str:
    """生成注入提示词的候选话题块。"""
    if not candidates:
        return ""
    lines = [
        "<topic_candidates>",
        "本轮可以从下面这些角度里挑一个（也可以自拟一个同类的具体角度），"
        "结合你自己的人设、此刻状态和最近聊到的东西，写成一条具体的消息：",
    ]
    for angle in candidates:
        lines.append(f"- 【{angle.label}】{angle.hint}")
    lines.append("硬性要求：")
    lines.append(
        "- 不要用「突然想起你…」「你之前说…」「昨晚那位…」这类回忆对方的句式开场；"
    )
    lines.append("- 不要写成「我刚做完 X，你那边在干嘛」这种固定两段式；")
    lines.append("- 最多一个问句，且不要问「在干嘛/吃了吗/睡了吗/最近怎么样」；")
    lines.append("- 只说一件具体的事，不要总结聊天记录，也不要像客服一样寒暄。")
    if recent_labels:
        lines.append(
            "最近已经用过的角度（本轮避开）：" + "、".join(recent_labels[:6])
        )
    if intent == "continue_topic":
        lines.append(
            "本轮意图是延续上次没聊完的话题：优先接住那个具体细节，"
            "候选角度只作为换表达方式的参考。"
        )
    lines.append("</topic_candidates>")
    return "\n".join(lines)


def _bigram_overlap(text: str, reference: str) -> float:
    """文本与参考串的字符二元组重合度（0–1），用于关键词没命中时的兜底归因。"""
    content = re.sub(r"[\s，,。.!！?？~～…、；;：:\"'“”‘’（）()\[\]【】<>《》\-—_/\\|]+", "", str(text or ""))
    target = re.sub(r"[\s，,。.!！?？~～…、；;：:\"'“”‘’（）()\[\]【】<>《》\-—_/\\|]+", "", str(reference or ""))
    if len(content) < 2 or len(target) < 2:
        return 0.0
    content_bigrams = {content[i : i + 2] for i in range(len(content) - 1)}
    target_bigrams = {target[i : i + 2] for i in range(len(target) - 1)}
    if not content_bigrams or not target_bigrams:
        return 0.0
    return len(content_bigrams & target_bigrams) / len(target_bigrams)


def match_angle(
    text: str, candidates: Sequence[TopicAngle]
) -> TopicAngle | None:
    """根据已发文本猜出本轮实际用了哪个候选角度（用于记录已用）。

    先按角度关键词命中数打分；关键词都没命中时按与「角度名+提示」的字符
    二元组重合度兜底。只要有候选就总会归因到最接近的一个——归因不准的代价
    只是某个角度被多冷却一轮，而漏记会让轮换失效。
    """
    content = str(text or "")
    if not _WORD_CHAR_RE.search(content) or not candidates:
        return None
    best: TopicAngle | None = None
    best_score = -1.0
    for angle in candidates:
        hits = sum(1 for keyword in angle.keywords if keyword and keyword in content)
        score = float(hits) + _bigram_overlap(content, f"{angle.label}{angle.hint}")
        if score > best_score:
            best_score = score
            best = angle
    return best


def prune_used(used: Mapping[str, float] | None, *, now: float, keep_seconds: float) -> dict[str, float]:
    """丢弃太久没用的角度记录，避免状态无限增长。"""
    result: dict[str, float] = {}
    for key, value in (used or {}).items():
        try:
            timestamp = float(value)
        except (TypeError, ValueError):
            continue
        if timestamp <= 0:
            continue
        if (now - timestamp) > keep_seconds:
            continue
        result[str(key)] = timestamp
    return result


__all__ = [
    "BUILTIN_ANGLES",
    "TopicAngle",
    "format_candidates_block",
    "match_angle",
    "merge_angles",
    "parse_custom_angles",
    "prune_used",
    "select_candidates",
]
