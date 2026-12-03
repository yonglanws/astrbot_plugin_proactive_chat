"""话题角度池测试：候选抽取、冷却轮换、提示词块与发送后记账。"""

from __future__ import annotations

import random

from astrbot_plugin_proactive_chat.core.domain.topic_pool import (
    BUILTIN_ANGLES,
    format_candidates_block,
    match_angle,
    merge_angles,
    parse_custom_angles,
    prune_used,
    select_candidates,
)
from astrbot_plugin_proactive_chat.core.services.topic_pool_service import (
    TopicPoolService,
)

UMO = "qq_official:FriendMessage:TOPIC1"
NOW = 1_800_000_000.0


class TestSelection:
    def test_returns_requested_count(self):
        picked = select_candidates(
            BUILTIN_ANGLES, {}, now=NOW, count=3, cooldown_hours=12, rng=random.Random(1)
        )
        assert len(picked) == 3
        assert len({angle.id for angle in picked}) == 3

    def test_respects_cooldown(self):
        used = {angle.id: NOW - 3600 for angle in BUILTIN_ANGLES[:14]}
        picked = select_candidates(
            BUILTIN_ANGLES, used, now=NOW, count=2, cooldown_hours=12, rng=random.Random(2)
        )
        picked_ids = {angle.id for angle in picked}
        assert not (picked_ids & set(used))

    def test_fills_with_least_recently_used_when_short(self):
        # 14 个角度都在冷却期，只剩 2 个新鲜；补位必须取最久没用的那个。
        used = {angle.id: NOW - 3600 for angle in BUILTIN_ANGLES[:14]}
        used[BUILTIN_ANGLES[0].id] = NOW - 11 * 3600
        picked = select_candidates(
            BUILTIN_ANGLES, used, now=NOW, count=3, cooldown_hours=12, rng=random.Random(2)
        )
        assert len(picked) == 3
        assert BUILTIN_ANGLES[0].id in {angle.id for angle in picked}

    def test_falls_back_when_everything_in_cooldown(self):
        used = {angle.id: NOW - 60 for angle in BUILTIN_ANGLES}
        picked = select_candidates(
            BUILTIN_ANGLES, used, now=NOW, count=3, cooldown_hours=12, rng=random.Random(3)
        )
        assert len(picked) == 3

    def test_prefers_never_used_angles(self):
        used = {angle.id: NOW - 30 * 86400 for angle in BUILTIN_ANGLES[:-2]}
        picked = select_candidates(
            BUILTIN_ANGLES, used, now=NOW, count=2, cooldown_hours=0, rng=random.Random(4)
        )
        assert {angle.id for angle in picked} == {
            BUILTIN_ANGLES[-1].id,
            BUILTIN_ANGLES[-2].id,
        }

    def test_rotation_covers_many_angles_over_time(self):
        rng = random.Random(7)
        used: dict[str, float] = {}
        seen: set[str] = set()
        for step in range(8):
            now = NOW + step * 13 * 3600
            picked = select_candidates(
                BUILTIN_ANGLES, used, now=now, count=3, cooldown_hours=12, rng=rng
            )
            seen |= {angle.id for angle in picked}
            for angle in picked:
                used[angle.id] = now
        # 8 轮 × 3 个候选，冷却 12h、每 13h 一轮：应当覆盖到相当多的角度。
        assert len(seen) >= 12

    def test_empty_pool(self):
        assert select_candidates([], {}, now=NOW) == []


class TestFormatting:
    def test_block_contains_hard_rules(self):
        picked = select_candidates(BUILTIN_ANGLES, {}, now=NOW, count=2, rng=random.Random(5))
        block = format_candidates_block(picked, recent_labels=["催睡"])
        assert "<topic_candidates>" in block
        assert "突然想起你" in block
        assert "你那边在干嘛" in block
        assert "最近已经用过的角度" in block
        for angle in picked:
            assert angle.label in block

    def test_block_marks_continue_topic_intent(self):
        picked = select_candidates(BUILTIN_ANGLES, {}, now=NOW, count=1, rng=random.Random(6))
        block = format_candidates_block(picked, intent="continue_topic")
        assert "延续上次没聊完的话题" in block

    def test_empty_candidates_returns_empty_block(self):
        assert format_candidates_block([]) == ""


class TestCustomAngles:
    def test_parse_label_and_hint(self):
        angles = parse_custom_angles("练琴｜说今天练琴卡在哪一小节\n# 注释\n只写名字")
        assert [angle.label for angle in angles] == ["练琴", "只写名字"]
        assert angles[0].hint.startswith("说今天练琴")
        assert angles[1].id.startswith("custom:")

    def test_custom_angles_take_priority(self):
        custom = parse_custom_angles("练琴")
        merged = merge_angles(custom, BUILTIN_ANGLES)
        assert merged[0].label == "练琴"
        assert len(merged) == len(BUILTIN_ANGLES) + 1

    def test_prune_used_drops_stale(self):
        used = {"a": NOW - 40 * 86400, "b": NOW - 3600, "c": 0}
        assert prune_used(used, now=NOW, keep_seconds=30 * 86400) == {"b": NOW - 3600}


class TestMatchAngle:
    def test_matches_by_keywords(self):
        candidates = [
            angle for angle in BUILTIN_ANGLES if angle.id in {"now_doing", "food_self"}
        ]
        matched = match_angle("刚吃完一碗热汤面，汤头意外地鲜。", candidates)
        assert matched is not None and matched.id == "food_self"

    def test_no_match_returns_none(self):
        candidates = [BUILTIN_ANGLES[0]]
        assert match_angle("……", candidates) is None


class FakePlugin:
    def __init__(self, settings=None):
        self.session_data = {UMO: {}}
        self.config = {"private_settings": settings or {}}


class TestService:
    def test_pick_returns_block_and_persists_candidates(self):
        plugin = FakePlugin()
        service = TopicPoolService(plugin)
        result = service.pick(UMO, {}, now=NOW, rng=random.Random(1))
        assert result["enabled"] is True
        assert len(result["ids"]) == 3
        assert "<topic_candidates>" in result["block"]
        state = plugin.session_data[UMO]["topic_pool"]
        assert state["last_candidates"] == result["ids"]

    def test_disabled_returns_empty(self):
        plugin = FakePlugin(
            {"humanization_settings": {"topic_pool_settings": {"enable": False}}}
        )
        service = TopicPoolService(plugin)
        result = service.pick(UMO, {}, now=NOW)
        assert result["enabled"] is False
        assert result["block"] == ""

    def test_record_sent_marks_angle_used(self):
        plugin = FakePlugin()
        service = TopicPoolService(plugin)
        result = service.pick(UMO, {}, now=NOW, rng=random.Random(1))
        picked_id = service.record_sent(
            UMO, "刚吃完一碗热汤面，汤头意外地鲜。", session_config={}, now=NOW
        )
        used = plugin.session_data[UMO]["topic_pool"]["used"]
        assert picked_id in result["ids"] or picked_id == ""
        if picked_id:
            assert used[picked_id] == NOW

    def test_used_angles_are_avoided_next_round(self):
        plugin = FakePlugin()
        service = TopicPoolService(plugin)
        first = service.pick(UMO, {}, now=NOW, rng=random.Random(11))
        for angle_id in first["ids"]:
            plugin.session_data[UMO]["topic_pool"]["used"][angle_id] = NOW
        second = service.pick(UMO, {}, now=NOW + 3600, rng=random.Random(11))
        assert not (set(second["ids"]) & set(first["ids"]))

    def test_blocked_flag_round_trip(self):
        plugin = FakePlugin()
        service = TopicPoolService(plugin)
        assert service.recently_blocked(UMO, now=NOW) is False
        service.record_blocked(UMO, now=NOW)
        assert service.recently_blocked(UMO, now=NOW + 3600) is True
        assert service.recently_blocked(UMO, now=NOW + 13 * 3600) is False

    def test_snapshot_shape(self):
        plugin = FakePlugin()
        service = TopicPoolService(plugin)
        service.pick(UMO, {}, now=NOW, rng=random.Random(3))
        snapshot = service.snapshot(UMO, {}, now=NOW + 60)
        assert snapshot["enabled"] is True
        assert snapshot["angle_total"] == len(BUILTIN_ANGLES)
        assert isinstance(snapshot["recent_used"], list)
