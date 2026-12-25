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


# 内置角度池：只给「从哪切入」，强调短、随手、不写小作文、不演连续剧。
BUILTIN_ANGLES: tuple[TopicAngle, ...] = (
    TopicAngle(
        "now_doing",
        "此刻手头的小事",
        "随口提一句你此刻正在做的事，一两句话说完，别铺陈细节也别问对方在干嘛。",
        ("刚", "正在", "在练", "在写", "在忙", "刚做完", "收工", "完工"),
    ),
    TopicAngle(
        "just_saw",
        "刚看到/听到的小事",
        "随手提一句刚撞见或听到的好玩画面，像顺嘴发个槽点，别写成环境描写。",
        ("看到", "听到", "路过", "窗外", "便利店", "猫", "地铁", "屏幕"),
    ),
    TopicAngle(
        "small_progress",
        "刚搞定一个小事",
        "一句话报个小进展或刚弄完什么，语气轻，不用写过程也不求夸。",
        ("终于", "搞定", "顺了", "进步", "完成", "改完", "练会"),
    ),
    TopicAngle(
        "small_rant",
        "一句无恶意吐槽",
        "随口吐槽一句刚遇到的小倒霉或离谱事，短而干脆，别总结也别反问。",
        ("烦", "离谱", "服了", "崩溃", "又", "结果", "居然"),
    ),
    TopicAngle(
        "new_thing",
        "新发现的小玩意",
        "一句话提个刚发现或刚试到的东西，点出哪里好玩就行。",
        ("发现", "新", "学会", "买了", "第一次", "原来"),
    ),
    TopicAngle(
        "food_self",
        "嘴馋/在吃的东西",
        "随口说一句你正在吃什么或突然想吃什么，别写美食散文，也别问对方吃了没。",
        ("吃", "喝", "面", "饭", "面包", "咖啡", "奶茶", "薯条", "味道"),
    ),
    TopicAngle(
        "plan_ahead",
        "接下来的小打算",
        "一句大白话说等会/明天打算干嘛，别列行程单。",
        ("打算", "准备", "明天", "周末", "下次", "想去", "要"),
    ),
    TopicAngle(
        "body_state",
        "犯困/饿了等小状态",
        "一两句说说自己此刻困、饿、发呆或刚醒的小感觉，别催对方。",
        ("困", "饿", "眼睛", "腰", "刚醒", "累", "打哈欠"),
    ),
    TopicAngle(
        "weather_scene",
        "顺口提天气变化",
        "一句话吐槽降温、风大、下雨或闷热，别写抒情天气日记。",
        ("风", "降温", "下雨", "太阳", "冷", "热", "天气", "换季"),
    ),
    TopicAngle(
        "media_detail",
        "刚听/看到的一句槽点",
        "提一句你刚听的歌、看的番或打的游戏里的一个具体槽点，别写观后感。",
        ("歌", "曲", "番", "剧", "电影", "游戏", "谱", "MV", "打"),
    ),
    TopicAngle(
        "object_pet",
        "身边小物件/宠物",
        "一句话提下身边某个东西或小动物刚才的搞笑瞬间，别给它写特写。",
        ("猫", "狗", "龟", "娃娃", "植物", "书桌", "杯子", "键盘"),
    ),
    TopicAngle(
        "random_thought",
        "突然冒出的念头",
        "丢一个突然冒出来的无厘头念头或冷知识，自言自语式短句，点到为止。",
        ("突然", "忽然", "想到", "好奇", "原来", "话说"),
    ),
    TopicAngle(
        "open_question",
        "随口问个具体小问题",
        "只问一个轻松容易答的小问题（别问在干嘛/吃了吗/睡了吗，上一条问过就换角度）。",
        ("你觉得", "你会", "有没有", "哪个", "为什么", "怎么"),
    ),
    TopicAngle(
        "pure_vibe",
        "轻松冒个泡",
        "随手发一两句感叹、笑点或小碎碎念，自然点，不加问号。",
        ("啊", "唉", "呜", "哈哈", "嗯", "好", "爽"),
    ),
    TopicAngle(
        "show_something",
        "想甩给对方看的东西",
        "一句话提你想发个图/截图/片段，顺嘴说句为什么好玩，别编长篇细节。",
        ("给你看", "拍", "录", "成品", "截图", "素材", "图"),
    ),
    TopicAngle(
        "self_memory",
        "突然想起自己的糗事",
        "一两句讲个自己以前的小糗事或小习惯——是说自己，不是盘问对方。",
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
        "本轮可选的轻量切入角度（挑一个按你平时聊天的方式自然说 1–3 句、35–65 字左右，也可以借前面的氛围轻轻过渡过来）：",
    ]
    for angle in candidates:
        lines.append(f"- 【{angle.label}】{angle.hint}")
    lines.append(
        "不要用「突然想起你…」「你之前说…」开场，不要写「我刚做完X，你那边在干嘛」两段式，"
        "也别用「——」升华收尾。"
    )
    if recent_labels:
        lines.append(
            "最近已经用过的角度（本轮避开）：" + "、".join(recent_labels[:6])
        )
    if intent == "continue_topic":
        lines.append(
            "本轮意图是延续上次没聊完的话题：优先顺着真实聊天接一句，"
            "候选角度仅作备选。"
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
