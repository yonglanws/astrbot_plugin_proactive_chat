"""节奏控制（降频）测试：最小间隔、每日上限、未回应退避与八股冷却。"""

from __future__ import annotations

from datetime import timezone

from astrbot_plugin_proactive_chat.core.services.pacing_service import PacingService

UMO = "qq_official:FriendMessage:PACING1"
NOW = 1_800_000_000.0
HOUR = 3600.0


class FakePlugin:
    timezone = timezone.utc

    def __init__(self, settings=None, session_data=None):
        self.session_data = session_data if session_data is not None else {UMO: {}}
        self.config = {"private_settings": settings or {}}


def make_service(settings=None, session_data=None):
    plugin = FakePlugin(settings, session_data)
    return plugin, PacingService(plugin)


class TestSettings:
    def test_defaults_are_stricter_than_legacy_rhythm(self):
        _, service = make_service()
        settings = service.get_settings()
        assert settings.enabled is True
        assert settings.min_gap_minutes == 90
        assert settings.daily_limit == 4
        assert settings.no_reply_backoff_factor == 1.5
        assert settings.no_reply_backoff_max == 3.0

    def test_reads_session_override(self):
        _, service = make_service()
        settings = service.get_settings(
            {
                "humanization_settings": {
                    "pacing_settings": {"min_gap_minutes": 45, "daily_limit": 2}
                }
            }
        )
        assert settings.min_gap_minutes == 45
        assert settings.daily_limit == 2


class TestMinGap:
    def test_blocks_within_min_gap(self):
        _, service = make_service()
        service.record_sent(UMO, now=NOW)
        allowed, reason, delay = service.can_send_now(UMO, now=NOW + 30 * 60)
        assert allowed is False
        assert reason == "pacing_min_gap"
        assert abs(delay - 60 * 60) < 2

    def test_allows_after_min_gap(self):
        _, service = make_service()
        service.record_sent(UMO, now=NOW)
        allowed, reason, _ = service.can_send_now(UMO, now=NOW + 95 * 60)
        assert allowed is True
        assert reason == "ok"

    def test_falls_back_to_conversation_state(self):
        session_data = {UMO: {"conversation_state": {"last_proactive_at": NOW}}}
        _, service = make_service(session_data=session_data)
        allowed, reason, _ = service.can_send_now(UMO, now=NOW + 10 * 60)
        assert allowed is False
        assert reason == "pacing_min_gap"

    def test_disabled_never_blocks(self):
        _, service = make_service(
            {"humanization_settings": {"pacing_settings": {"enable": False}}}
        )
        service.record_sent(UMO, now=NOW)
        allowed, reason, _ = service.can_send_now(UMO, now=NOW + 60)
        assert allowed is True
        assert reason == "disabled"


class TestDailyLimit:
    def test_blocks_after_daily_limit(self):
        _, service = make_service()
        for i in range(4):
            service.record_sent(UMO, now=NOW + i * 2 * HOUR)
        allowed, reason, delay = service.can_send_now(UMO, now=NOW + 9 * HOUR)
        assert allowed is False
        assert reason == "pacing_daily_limit"
        assert delay > 0

    def test_counter_resets_next_day(self):
        _, service = make_service()
        for i in range(4):
            service.record_sent(UMO, now=NOW + i * 2 * HOUR)
        allowed, _, _ = service.can_send_now(UMO, now=NOW + 30 * HOUR)
        assert allowed is True


class TestBackoff:
    def test_multiplier_grows_with_unanswered(self):
        plugin, service = make_service()
        plugin.session_data[UMO]["unanswered_count"] = 0
        assert service.interval_multiplier(UMO) == 1.0
        plugin.session_data[UMO]["unanswered_count"] = 1
        assert service.interval_multiplier(UMO) == 1.5
        plugin.session_data[UMO]["unanswered_count"] = 2
        assert service.interval_multiplier(UMO) == 2.25

    def test_multiplier_is_capped(self):
        plugin, service = make_service()
        plugin.session_data[UMO]["unanswered_count"] = 10
        assert service.interval_multiplier(UMO) == 3.0

    def test_backoff_can_be_disabled(self):
        plugin, service = make_service(
            {
                "humanization_settings": {
                    "pacing_settings": {"no_reply_backoff_enabled": False}
                }
            }
        )
        plugin.session_data[UMO]["unanswered_count"] = 3
        assert service.interval_multiplier(UMO) == 1.0


class TestCooldown:
    def test_block_sets_cooldown(self):
        _, service = make_service()
        service.record_blocked(UMO, cooldown_seconds=4 * HOUR, now=NOW)
        allowed, reason, delay = service.can_send_now(UMO, now=NOW + HOUR)
        assert allowed is False
        assert reason == "pacing_cooldown"
        assert abs(delay - 3 * HOUR) < 2
        allowed, _, _ = service.can_send_now(UMO, now=NOW + 4 * HOUR + 60)
        assert allowed is True

    def test_cooldown_never_shortens(self):
        _, service = make_service()
        service.record_blocked(UMO, cooldown_seconds=4 * HOUR, now=NOW)
        service.record_blocked(UMO, cooldown_seconds=HOUR, now=NOW + 60)
        _, reason, delay = service.can_send_now(UMO, now=NOW + 2 * HOUR)
        assert reason == "pacing_cooldown"
        # 第二次拦截只有 1 小时冷却，但不能把已有的 4 小时冷却缩短。
        assert abs(delay - 2 * HOUR) < 2

    def test_reset_cooldown(self):
        _, service = make_service()
        service.record_blocked(UMO, cooldown_seconds=4 * HOUR, now=NOW)
        service.reset_cooldown(UMO)
        assert service.can_send_now(UMO, now=NOW + 60)[0] is True


class TestEarliestNext:
    def test_earliest_respects_min_gap(self):
        _, service = make_service()
        service.record_sent(UMO, now=NOW)
        earliest = service.earliest_next_at(UMO, now=NOW + 60)
        assert abs(earliest - (NOW + 90 * 60)) < 2

    def test_earliest_zero_when_disabled(self):
        _, service = make_service(
            {"humanization_settings": {"pacing_settings": {"enable": False}}}
        )
        service.record_sent(UMO, now=NOW)
        assert service.earliest_next_at(UMO, now=NOW + 60) == 0.0


class TestSnapshot:
    def test_snapshot_fields(self):
        _, service = make_service()
        service.record_sent(UMO, now=NOW)
        snapshot = service.snapshot(UMO, {}, now=NOW + 60)
        assert snapshot["enabled"] is True
        assert snapshot["daily_count"] == 1
        assert snapshot["can_send_now"] is False
        assert snapshot["reason"] == "pacing_min_gap"
