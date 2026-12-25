"""主动消息「八股句式」检测（纯函数，不依赖 AstrBot）。

生产里反复出现的两类固定骨架：

1. **回忆型**：``突然想起/突然想到/说起来/昨晚那位……`` + 反问
   （例：「刚回到家歇了口气～突然又想起昨天那只流口水的小猫，你今晚这会儿在忙什么呀～」）
2. **查岗型**：``我刚做完 X`` + ``你那边在干嘛 / 你这会儿在忙什么``
   （例：「刚从 RiNG 出来……你那边在干嘛？」）

字面相似度拦不住它们（内容词每次都换），所以这里按「句式族」判定：
- ``detect_formula_families`` 返回一条消息命中的句式族；
- 同一句式族在时间窗内重复出现即可拦截；
- ``recall + 问句`` 是用户点名的八股，直接硬拦。

另外提供 ``text_skeleton`` / ``skeleton_similarity``：把具体名词抹成 ``□``、
只保留虚词与标点，用于兜底识别「换了内容但句式一模一样」的消息。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from difflib import SequenceMatcher

from .humanization import has_question

# 参与「窗口内不得重复」的句式族。self_share / question 属于健康形态，不参与。
FORMULA_FAMILIES: tuple[str, ...] = ("recall", "checkin", "care", "greeting_q")

FORMULA_LABELS: dict[str, str] = {
    "recall": "回忆对方式开场",
    "checkin": "自述+问对方在干嘛",
    "care": "催喝水/吃饭/睡觉式关心",
    "greeting_q": "问候+反问",
}

_STICKER_RE = re.compile(r"<sticker[^>]*>", re.IGNORECASE)
_MEDIA_TAG_RE = re.compile(r"\[(?:Image|历史图片|图片|表情|语音)[^\]]*\]", re.IGNORECASE)
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F000-\U0001F0FF"
    "\U0001F900-\U0001F9FF"
    "]"
)

# ---------------------------------------------------------------------------
# 句式族规则
# ---------------------------------------------------------------------------
_RECALL_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p)
    for p in (
        # 突然想起 / 突然又想到 / 突然记起
        r"突然(又|再)?(想起|想到|记起|冒出)",
        r"(想起|想到|记起)了?你",
        # 说起来 / 说到你 / 说到上次（不含单独的「说到」，避免误伤「说到视觉效果」）
        r"说起(来|你|上次|之前|昨天|昨晚)",
        r"说到(你|这个|这件事|那件事|上次|之前|昨天|昨晚)",
        r"(还)?记得你(之前|上次|昨天|昨晚|前几天|说过|提过|讲过|问过|念叨|提到)",
        # 你之前/上次/昨天 说过的 X
        r"你(之前|上次|昨天|昨晚|前几天|前阵子)[^，。！？!?\n]{0,8}"
        r"(说|提|讲|问|发|念叨|提到|聊|答应|赌气|自称)",
        r"(上次|之前|昨天|昨晚|前几天|前阵子)[^，。！？!?\n]{0,10}"
        r"你(说|提|讲|问|发|念叨|提到|聊|答应|赌气|自称)",
        r"你(说|提|讲|问|念叨|提到|发)过(的|了)?",
    )
)

# 「昨晚说要"活着"的那位，今天有顺利醒过来吗？」这类省略了「你」的回忆句式：
# 只有在同一条消息里还带反问时才算八股，避免误伤「昨天那家店排队的人好多」。
_RECALL_IMPLICIT_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p)
    for p in (
        # 「昨晚说要"活着"的那位」「昨晚零点还自称伊泽枣的人」
        # 排除中间出现「我」的情况，避免误伤「昨天我在路上看到的人」。
        r"(昨晚|昨天|上次|之前|前几天|前阵子)(?![^，。！？!?\n]{0,16}我)"
        r"[^，。！？!?\n]{0,16}(的人|那位|那个人)",
        r"(那位|那个人)[^，。！？!?\n]{0,10}(今天|现在|这会儿|这会|今早|今晚|今明)",
    )
)

_CHECKIN_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p)
    for p in (
        r"你(那边|这边|这儿|那里)?[^，。！？!?\n]{0,8}"
        r"(在|正)(干嘛|干什么|做什么|忙什么|忙啥|干啥|做啥|弄什么|弄啥)",
        r"你(那边|这边|这儿)?[^，。！？!?\n]{0,8}"
        r"(干嘛呢|干什么呢|做什么呢|忙什么呢|在忙吗|忙不忙|忙完了?吗|忙完没)",
        r"你(那边|这边|这儿)[^，。！？!?\n]{0,6}(怎么样|如何|还好吗|没事吧|顺利吗)",
        r"你(这会儿|现在|此刻|今天|今晚|今早)[^，。！？!?\n]{0,6}"
        r"(在|正)?(忙|做|干|弄)(什么|啥|嘛|呢|呀)",
        # 「你这会儿是窝在房间里还是出门晃悠了？」
        r"你[^，。！？!?\n]{0,8}(是|在)[^，。！？!?\n]{0,14}(还是|或者)[^，。！？!?\n]{0,8}[?？吗呢]",
        r"(?:^|[，。！？!?\n])\s*你觉得呢[呀啊嘛呢]?\s*[?？]?",
    )
)

_CARE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p)
    for p in (
        r"(记得|别忘了|要|得)?(多)?喝(点|些|杯|口|瓶)?(温|热|开)?水",
        r"(记得|别忘了)?(按时|好好)?吃[^，。！？!?\n]{0,3}"
        r"(热乎|饭|东西|零食|早饭|午饭|晚饭|口热的|口热乎)",
        r"(注意|记得)保暖|别着凉|多穿(点|些|件)|穿厚(点|些)",
        r"(早点|快去|赶紧)(睡|休息)|别熬(夜|太晚|太久)|别硬撑|不许(再)?熬夜|早点休息",
    )
)

_GREETING_RE = re.compile(
    r"^[\s…~～，,。.！!？?哈嗯嘿嗨呀啊哦嗯呐]*"
    r"(早|早安|早上好|午安|中午好|下午好|晚上好|晚安|嗨|哈喽|呀吼|偶吼|嘿)"
    r"[^，。！？!?\n]{0,8}"
)

# 判定「反问」用的宽口径：比 has_question 更宽，覆盖「在忙什么呀」这类没有问号的反问。
_BROAD_QUESTION_RE = re.compile(
    r"[?？]|吗|呢|什么|啥|哪|谁|几|多少|怎么|为什么|为啥|是不是|好不好|"
    r"要不要|能不能|有没有|会不会|行不行|对不对|了没|没[啊呀呢嘛]|到底"
)


def _prepare(text: str) -> str:
    content = str(text or "")
    content = _STICKER_RE.sub(" ", content)
    content = _MEDIA_TAG_RE.sub(" ", content)
    return content.strip()


def _has_recall(content: str) -> bool:
    """是否命中「回忆对方」句式（显式指向对方，或省略主语但带反问）。"""
    if any(pattern.search(content) for pattern in _RECALL_PATTERNS):
        return True
    if not _BROAD_QUESTION_RE.search(content):
        return False
    return any(pattern.search(content) for pattern in _RECALL_IMPLICIT_PATTERNS)


def detect_formula_families(text: str) -> set[str]:
    """返回这条消息命中的八股句式族（空集合表示没有八股骨架）。"""
    content = _prepare(text)
    if not content:
        return set()

    families: set[str] = set()
    if _has_recall(content):
        families.add("recall")
    if any(pattern.search(content) for pattern in _CHECKIN_PATTERNS):
        families.add("checkin")
    if any(pattern.search(content) for pattern in _CARE_PATTERNS):
        families.add("care")
    if _GREETING_RE.match(content) and has_question(content):
        families.add("greeting_q")
    return families


def formula_families_in_order(text: str) -> list[str]:
    """按 FORMULA_FAMILIES 固定顺序返回命中的句式族，便于日志与持久化稳定。"""
    found = detect_formula_families(text)
    return [family for family in FORMULA_FAMILIES if family in found]


def is_recall_question(text: str) -> bool:
    """用户点名的八股：「回忆起你的 X，我 Y，你觉得呢？」。

    判定口径：命中「回忆对方」句式，且同一条消息里带反问或查岗式提问
    （``你那边在干嘛`` 这类没有问号的反问也算）。
    """
    content = _prepare(text)
    if not content:
        return False
    if not _has_recall(content):
        return False
    if _BROAD_QUESTION_RE.search(content):
        return True
    return any(pattern.search(content) for pattern in _CHECKIN_PATTERNS)


# ---------------------------------------------------------------------------
# 骨架相似度（兜底）
# ---------------------------------------------------------------------------
# 保留的虚词/结构词；其余中文内容一律抹成 □。
_STRUCTURAL_WORDS: tuple[str, ...] = tuple(
    sorted(
        {
            "我们", "你们", "他们", "自己", "什么", "怎么", "为什么", "哪", "哪儿",
            "哪里", "多少", "几", "这个", "那个", "这些", "那些", "这边", "那边",
            "这儿", "那儿", "这会儿", "现在", "刚才", "刚刚", "今天", "今晚",
            "今早", "昨天", "昨晚", "上次", "之前", "突然", "忽然", "顺便",
            "结果", "然后", "所以", "因为", "但是", "不过", "而且", "如果",
            "要是", "虽然", "还是", "还有", "就是", "不是", "没有", "别", "没",
            "不", "很", "太", "真", "最", "有点", "稍微", "一下", "一点", "一些",
            "一起", "一直", "已经", "正在", "正", "在", "了", "着", "过", "的",
            "地", "得", "吗", "呢", "吧", "啊", "呀", "哦", "噢", "嘛", "哟",
            "哈", "嘿", "嗯", "呜", "诶", "欸", "我", "你", "他", "她", "它",
            "是", "有", "会", "能", "要", "想", "还", "又", "也", "才",
            "刚", "再", "都", "只", "就", "给", "把", "被", "让", "和", "跟",
            "与", "或", "而", "却", "该", "可", "可以", "应该",
            "打算", "起来", "出来", "下去", "过来", "回去", "知道", "觉得",
            "感觉", "发现", "看到", "听到", "想起", "想到", "说到",
            "告诉", "问", "说", "做", "吃", "喝", "睡", "忙",
            "看", "听", "玩", "买", "去", "来", "回", "走", "跑", "写", "练",
            "学", "上班", "下班", "放学", "起床", "睡觉", "吃饭", "喝水",
        },
        key=len,
        reverse=True,
    )
)

_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_RUN_RE = re.compile(r"[A-Za-z0-9_]+")
_KEEP_PUNCT = set("，。！？；：、～~…—")


def _mask_cjk_run(run: str) -> str:
    """把一段中文里非结构词的部分抹成 □（连续 □ 折叠成一个）。"""
    out: list[str] = []
    i = 0
    length = len(run)
    while i < length:
        matched = ""
        for word in _STRUCTURAL_WORDS:
            if run.startswith(word, i):
                matched = word
                break
        if matched:
            out.append(matched)
            i += len(matched)
            continue
        if not out or out[-1] != "□":
            out.append("□")
        i += 1
    return "".join(out)


def text_skeleton(text: str) -> str:
    """把消息压成「句式骨架」：保留虚词与标点，具体内容统一抹成 □。"""
    content = _prepare(text)
    content = _EMOJI_RE.sub(" ", content)
    content = _ASCII_RUN_RE.sub("□", content)
    content = _CJK_RUN_RE.sub(lambda m: _mask_cjk_run(m.group(0)), content)
    # 折叠连续占位与空白，保留标点作为结构标记。
    content = re.sub(r"□+", "□", content)
    content = re.sub(r"\s+", "", content)
    return "".join(ch for ch in content if ch in _KEEP_PUNCT or ch == "□" or _CJK_RUN_RE.match(ch))


def skeleton_similarity(left: str, right: str) -> float:
    """两条消息的句式骨架相似度（0–1）。"""
    a = text_skeleton(left)
    b = text_skeleton(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def repeated_families(
    text: str,
    history: Iterable[tuple[str, float]],
    *,
    now: float,
    window_seconds: float,
) -> list[str]:
    """返回「本条消息命中、且时间窗内已经发过」的句式族。"""
    if window_seconds <= 0:
        return []
    current = detect_formula_families(text)
    if not current:
        return []
    seen: set[str] = set()
    for previous_text, previous_at in history:
        try:
            at = float(previous_at or 0)
        except (TypeError, ValueError):
            continue
        if at <= 0 or (now - at) > window_seconds:
            continue
        seen |= detect_formula_families(previous_text)
    return [family for family in FORMULA_FAMILIES if family in current and family in seen]


_MOTIF_FILLER_WORDS: tuple[str, ...] = tuple(
    sorted(
        set(_STRUCTURAL_WORDS)
        | {
            "早上", "早晨", "上午", "中午", "下午", "傍晚", "晚上", "半夜",
            "凌晨", "深夜", "明天", "前天", "后天", "周末", "上周", "这周",
            "下周", "最近", "待会儿", "回头", "顺手", "东西", "事情", "问题",
            "时候", "地方", "一会儿", "这么", "那么", "一下儿", "一点儿",
        },
        key=len,
        reverse=True,
    )
)


def _strip_motif_fillers(gram: str) -> str:
    """移除结构词与常见时间副词，只保留具体意象/行为汉字。"""
    out: list[str] = []
    i = 0
    length = len(gram)
    while i < length:
        matched = ""
        for word in _MOTIF_FILLER_WORDS:
            if gram.startswith(word, i):
                matched = word
                break
        if matched:
            i += len(matched)
            continue
        out.append(gram[i])
        i += 1
    return "".join(out)


def _concrete_motif_grams(text: str) -> dict[str, int]:
    """提取文本中的具体意象 4-gram，返回 ``{4-gram: 残留具体汉字数}``。"""
    content = _prepare(text)
    if not content:
        return {}
    grams: dict[str, int] = {}
    for run in _CJK_RUN_RE.findall(content):
        if len(run) < 4:
            continue
        for idx in range(len(run) - 3):
            gram = run[idx : idx + 4]
            concrete_len = len(_strip_motif_fillers(gram))
            if concrete_len >= 3:
                prev = grams.get(gram, 0)
                if concrete_len > prev:
                    grams[gram] = concrete_len
    return grams


def repeated_motifs(text: str, recent_texts: Iterable[str]) -> list[str]:
    """检查候选文本是否与最近主动消息复用了相同的具体意象/桥段。

    识别条件（避免日常虚词/时间词误伤）：
    - 存在单段 4 字全部为具体实词的重合片段（如「雪化泥水」），或
    - 与同一条历史消息共享至少 2 个具体 4-gram（如「踩歪了一个键」「循环一首歌」）。
    """
    current = _concrete_motif_grams(text)
    if not current:
        return []
    for previous_text in recent_texts:
        prev = _concrete_motif_grams(previous_text)
        if not prev:
            continue
        shared = [gram for gram in current if gram in prev]
        if not shared:
            continue
        if any(current[gram] >= 4 for gram in shared) or len(shared) >= 2:
            return shared
    return []


# ---------------------------------------------------------------------------
# 起手式 / 开头口癖提取 & AI 散文腔检测
# ---------------------------------------------------------------------------
_KNOWN_OPENER_RE = re.compile(
    r"^[\s…~～·]*"
    r"(?:"
    r"(报告报告|报个后续|突然想起|突然想到|顺便说|说起来|对了|话说|"
    r"呀吼|偶吼|呐呐|早安|早上好|午安|中午好|下午好|晚上好|晚安|"
    r"早啊|早呀|早|嗨|哈喽|嘿嘿|呵呵|哈哈|哇哇|哇|呼啊|"
    r"哼|唉|呜哇|呜|诶|欸|那个|其实|今天)"
    r"(?=[\s，,。.!！?？~～…、☆♪🎄：:]|$)"
    r"|(刚刚|刚才|刚)"
    r")"
)
_GENERIC_OPENER_STOPWORDS = frozenset(
    {"我", "你", "他", "她", "它", "这", "那", "在", "有", "没", "不", "是", "就", "也", "还"}
)
_EM_DASH_PROSE_RE = re.compile(r"——[^，。！？!?\n]{4,}")
_SUMMARY_MORAL_TAIL_RE = re.compile(
    r"(运气也太好了吧|倒也算意外之喜|真是意外的惊喜|意外之喜|"
    r"真是到处藏高手|不虚此行|也算没白费|也算值了|"
    r"这大概就是.{1,10}吧|生活就是要这样|小确幸|"
    r"感觉整个世界都|有被治愈到|瞬间就被治愈|心情一下子就好了|"
    r"像在偷偷.{1,8}(盯|看|笑|陪)|自己都不想缺席)"
)


def extract_opener_prefix(text: str) -> str:
    """提取消息开头的习惯性起手词/口癖（如「哼」「呀吼」「对了」「刚」）。

    返回空字符串表示无明显固定起手词。
    """
    content = _prepare(text)
    if not content:
        return ""
    match = _KNOWN_OPENER_RE.match(content)
    if match:
        token = (match.group(1) or match.group(2) or "").strip()
        if token in {"刚刚", "刚才", "刚"}:
            return "刚"
        if token in {"早啊", "早呀", "早安", "早上好"}:
            return "早"
        if token in {"哇哇", "哇"}:
            return "哇"
        return token
    # 兜底：若以 2–3 字短语 + 逗号/感叹号开头，且非代词/虚词，提取作起手式参考。
    lead = re.match(r"^([\u4e00-\u9fff]{2,3})[，,！!~～]", content)
    if lead:
        token = lead.group(1)
        if token[0] not in _GENERIC_OPENER_STOPWORDS and token not in {
            "如果", "因为", "所以", "但是", "不过", "然后", "而且", "虽然", "刚才", "现在",
        }:
            return token
    return ""


def detect_ai_prose_issues(
    text: str, *, max_casual_chars: int = 115
) -> list[str]:
    """检测明显破坏拟人感的「AI 散文/小作文」特征（对正常角色语气与感叹保持宽容）。"""
    content = _prepare(text)
    if not content:
        return []
    issues: list[str] = []
    # 1) 滥用破折号做抒情转折/升华（保留「呜哇——！」「咻——」及正常 1 次语气拉长）
    if content.count("——") >= 2 or (
        len(content) > 65 and _EM_DASH_PROSE_RE.search(content)
    ):
        issues.append("prose_em_dash")
    # 2) 典型 AI 结尾总结/升华腔
    if _SUMMARY_MORAL_TAIL_RE.search(content):
        issues.append("summary_moral_tail")
    # 3) 明显过长的单段散文（无换行且超阈值）
    non_empty_lines = [line.strip() for line in content.splitlines() if line.strip()]
    if len(non_empty_lines) == 1:
        single = non_empty_lines[0]
        if max_casual_chars > 0 and len(single) > max_casual_chars:
            issues.append("essay_length")
        # 4) 单气泡超高密度逗号书面长句（不对正常 40–70 字口语误伤）
        if len(single) > 85 and single.count("，") >= 6:
            issues.append("prose_dense_clauses")
    return issues


__all__ = [
    "FORMULA_FAMILIES",
    "FORMULA_LABELS",
    "detect_ai_prose_issues",
    "detect_formula_families",
    "extract_opener_prefix",
    "formula_families_in_order",
    "is_recall_question",
    "repeated_families",
    "repeated_motifs",
    "skeleton_similarity",
    "text_skeleton",
]
