"""八股句式检测与守卫拦截测试。

样本全部来自生产 session_data.db 里的真实主动消息。
"""

from __future__ import annotations

import asyncio
import time

from astrbot_plugin_proactive_chat.core.domain.formula import (
    detect_formula_families,
    formula_families_in_order,
    is_recall_question,
    repeated_families,
    skeleton_similarity,
    text_skeleton,
)
from astrbot_plugin_proactive_chat.core.services.guard_service import GuardService

UMO = "qq_official:FriendMessage:FORMULA1"

# —— 生产里真实出现过的八股 ——
RECALL_QUESTION_SAMPLES = (
    "刚回到家歇了口气～突然又想起昨天那只流口水的小猫，你今晚这会儿在忙什么呀～",
    "……刚醒。说起来，昨晚还自称“小孩纸”讨零食的人，之前赌气说要送给司的巧克力，该不会真打算送出去吧？",
    "早——昨晚零点还自称伊泽枣的人，今早睡够缓过来了吗？",
    "呐呐——昨晚说要“活着”的那位，今天有顺利醒过来吗～？",
    "今天上午摸鱼看了一眼点单软件，突然想到你上次说的那碗很烫的汤面——后来没再把自己烫到吧？",
    "刚练完一段歇会儿。话说你之前念叨的那个烧卖，今天到底吃上没啊，笨蛋。",
)

CHECKIN_SAMPLES = (
    "刚从RiNG出来，新曲过门死活打不顺，手腕都有点酸了。顺手买了罐黑咖啡，你那边在干嘛？",
    "一早趁RiNG还没开门练了会儿鼓，顺便把昨晚那段谱子改顺了，结果罐装咖啡全凉了。你那边现在在干嘛？",
    "刚理完谱子歇会儿。你这会儿是窝在房间里还是出门晃悠了？",
)

HEALTHY_SAMPLES = (
    "午休晃到RiNG后巷，那只常来的三花又霸着鼓房窗台晒太阳，我顺手拍了一张。这家伙倒是比我还会挑地方偷懒。",
    "调色完工～那段镜头可爱度翻倍，我继续抠细节去，成品先攒着♪",
    "呵呵，说到视觉效果，那部把花屏和文件名错乱都做成机关才最妙呢，我都想偷来让舞台布景故意穿帮一次了哦。",
    "刚下班，路过那家店，排队的人比上周还多，最后只买到一份盐可颂。",
)


class TestFormulaDetection:
    def test_recall_question_samples_all_flagged(self):
        for sample in RECALL_QUESTION_SAMPLES:
            assert is_recall_question(sample), sample

    def test_checkin_samples_detected(self):
        for sample in CHECKIN_SAMPLES:
            assert "checkin" in detect_formula_families(sample), sample

    def test_healthy_samples_not_flagged(self):
        for sample in HEALTHY_SAMPLES:
            assert not is_recall_question(sample), sample
            assert not (detect_formula_families(sample) & {"recall", "checkin"}), sample

    def test_third_party_recall_not_flagged(self):
        # 「昨天那家店排队的人好多」不是回忆对方，不能误伤。
        assert not is_recall_question("昨天那家店排队的人好多")
        assert "recall" not in detect_formula_families("昨天那家店排队的人好多")

    def test_care_family(self):
        assert "care" in detect_formula_families(
            "刚到家没多久。你今天晚上有好好吃晚饭吗，别又光顾着吃零食。"
        )

    def test_families_are_ordered_and_stable(self):
        families = formula_families_in_order(RECALL_QUESTION_SAMPLES[0])
        assert families == ["recall", "checkin"]

    def test_repeated_families_respects_window(self):
        history = [(CHECKIN_SAMPLES[0], 1000.0)]
        assert repeated_families(
            CHECKIN_SAMPLES[1], history, now=1000 + 3600, window_seconds=12 * 3600
        ) == ["checkin"]
        assert (
            repeated_families(
                CHECKIN_SAMPLES[1], history, now=1000 + 13 * 3600, window_seconds=12 * 3600
            )
            == []
        )

    def test_repeated_families_ignores_healthy_history(self):
        history = [(HEALTHY_SAMPLES[0], 1000.0)]
        assert (
            repeated_families(
                CHECKIN_SAMPLES[0], history, now=1100.0, window_seconds=12 * 3600
            )
            == []
        )

    def test_skeleton_masks_content(self):
        skeleton = text_skeleton("刚从RiNG出来，新曲过门死活打不顺，你那边在干嘛？")
        assert "RiNG" not in skeleton
        assert "□" in skeleton
        assert "你那边在" in skeleton

    def test_skeleton_similarity_identical_shape(self):
        left = "早呀～我刚起床，你今天怎么样？"
        right = "早呀～我刚起来，你今天怎么样？"
        assert skeleton_similarity(left, right) >= 0.85
        assert skeleton_similarity(left, HEALTHY_SAMPLES[0]) < 0.85


class FakePlugin:
    def __init__(self, settings=None):
        self.session_data = {UMO: {}}
        self.config = {"private_settings": settings or {}}
        self.llm_service = None


def make_service(settings=None):
    plugin = FakePlugin(settings)
    return plugin, GuardService(plugin)


class TestGuardFormula:
    def test_recall_question_blocked(self):
        _, service = make_service()
        settings = service.get_settings()
        for sample in RECALL_QUESTION_SAMPLES:
            reasons = service.check_text(UMO, sample, settings=settings)
            assert "recall_question_template" in reasons, sample

    def test_healthy_text_passes(self):
        _, service = make_service()
        settings = service.get_settings()
        for sample in HEALTHY_SAMPLES:
            assert service.check_text(UMO, sample, settings=settings) == [], sample

    def test_repeated_formula_within_window_blocked(self):
        _, service = make_service()
        service.record_sent_text(UMO, CHECKIN_SAMPLES[0])
        reasons = service.check_text(
            UMO, CHECKIN_SAMPLES[1], settings=service.get_settings(), now=time.time()
        )
        assert "repeated_formula" in reasons

    def test_repeated_formula_outside_window_allowed(self):
        plugin, service = make_service()
        service.record_sent_text(UMO, CHECKIN_SAMPLES[0])
        # 把历史时间戳推到窗口之外。
        payload = plugin.session_data[UMO]
        payload["proactive_formula_history"][0]["at"] = time.time() - 13 * 3600
        reasons = service.check_text(
            UMO, CHECKIN_SAMPLES[1], settings=service.get_settings(), now=time.time()
        )
        assert "repeated_formula" not in reasons

    def test_formula_blocking_can_be_disabled(self):
        _, service = make_service(
            {
                "humanization_settings": {
                    "guard_settings": {
                        "enable": True,
                        "block_formula": False,
                        "max_message_chars": 300,
                    }
                }
            }
        )
        settings = service.get_settings()
        assert settings.block_formula is False
        assert "recall_question_template" not in service.check_text(
            UMO, RECALL_QUESTION_SAMPLES[0], settings=settings
        )

    def test_block_cooldown_uses_formula_minutes(self):
        _, service = make_service()
        settings = service.get_settings()
        assert settings.formula_cooldown_minutes == 240
        assert (
            service.block_cooldown_seconds(["recall_question_template"], settings)
            == 240 * 60
        )
        # 非八股问题沿用短冷却。
        assert service.block_cooldown_seconds(["too_long"], settings) == 900

    def test_record_sent_text_keeps_formula_history(self):
        plugin, service = make_service()
        service.record_sent_text(UMO, CHECKIN_SAMPLES[0])
        history = service.formula_history(UMO)
        assert len(history) == 1
        text, at = history[0]
        assert text == CHECKIN_SAMPLES[0]
        assert at > 0
        payload = plugin.session_data[UMO]
        assert payload["proactive_formula_history"][0]["families"] == ["checkin"]

    def test_safety_valve_allows_after_consecutive_blocks(self):
        """连续被拦达到上限后放行一次，避免会话彻底收不到主动消息。"""
        _, service = make_service()
        settings = service.get_settings()
        assert settings.formula_max_consecutive_blocks == 2

        for _ in range(2):
            result = asyncio.run(service.review(UMO, RECALL_QUESTION_SAMPLES[0]))
            assert result["allowed"] is False
            assert "recall_question_template" in result["reasons"]

        # 第三次放行。
        result = asyncio.run(service.review(UMO, RECALL_QUESTION_SAMPLES[0]))
        assert result["allowed"] is True

    def test_safety_valve_resets_after_successful_send(self):
        _, service = make_service()
        asyncio.run(service.review(UMO, RECALL_QUESTION_SAMPLES[0]))
        assert service.formula_block_streak(UMO) == 1
        service.record_sent_text(UMO, HEALTHY_SAMPLES[0])
        assert service.formula_block_streak(UMO) == 0
        result = asyncio.run(service.review(UMO, RECALL_QUESTION_SAMPLES[0]))
        assert result["allowed"] is False
