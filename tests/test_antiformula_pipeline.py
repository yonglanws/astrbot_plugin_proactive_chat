"""反八股端到端集成：话题池注入 + 守卫拦截 + 节奏冷却协同工作。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from astrbot_plugin_proactive_chat.core.domain.domain_enums import TriggerSource
from astrbot_plugin_proactive_chat.core.domain.session_key import SessionKey
from astrbot_plugin_proactive_chat.core.pipeline.flow_orchestrator import (
    FlowOrchestrator,
)
from astrbot_plugin_proactive_chat.core.services.conversation_state_service import (
    ConversationStateService,
)
from astrbot_plugin_proactive_chat.core.services.guard_service import GuardService
from astrbot_plugin_proactive_chat.core.services.intensity_service import (
    IntensityService,
)
from astrbot_plugin_proactive_chat.core.services.llm_service import LlmService
from astrbot_plugin_proactive_chat.core.services.pacing_service import PacingService
from astrbot_plugin_proactive_chat.core.services.persona_state_service import (
    PersonaStateService,
)
from astrbot_plugin_proactive_chat.core.services.rhythm_service import RhythmService
from astrbot_plugin_proactive_chat.core.services.topic_pool_service import (
    TopicPoolService,
)

UMO = "qq_official:FriendMessage:ANTIFORMULA"
# 生产里真实出现过的八股。
FORMULA_TEXT = "刚回到家歇了口气～突然又想起昨天那只流口水的小猫，你今晚这会儿在忙什么呀～"
HEALTHY_TEXT = "午休晃到RiNG后巷，那只常来的三花又霸着鼓房窗台晒太阳，我顺手拍了一张。"

SETTINGS = {
    "enable": True,
    "proactive_prompt": "请自然地主动说一句话。当前时间 {{current_time}}。",
    "schedule_settings": {
        "min_interval_minutes": 30,
        "max_interval_minutes": 120,
        "quiet_hours": "0-0",
        "max_unanswered_times": 4,
    },
    "intensity_settings": {
        "enable": True,
        "probability_min": 100,
        "probability_max": 100,
    },
    "tts_settings": {"enable_tts": False},
    "segmented_reply_settings": {"enable": False},
    "humanization_settings": {
        "state_settings": {"enable": True, "silent_intent_enabled": False},
        "feedback_settings": {"enable": True},
        "guard_settings": {"enable": True, "rewrite_on_fail": False},
        "delivery_plan_settings": {
            "enable": True,
            "max_bubbles": 2,
            "bubble_length_threshold": 20,
        },
        "persona_settings": {"enable": True, "low_energy_probability_reduction": 0},
        "rhythm_settings": {
            "enable": True,
            "learn_active_hours": False,
            "min_gap_minutes": 0,
            "daily_proactive_limit": 6,
        },
        "memory_integration_settings": {"enable": False},
        "topic_pool_settings": {"enable": True, "candidate_count": 3},
        "pacing_settings": {"enable": True, "min_gap_minutes": 90, "daily_limit": 4},
    },
}


class FakeSessionService:
    def parse_session_id(self, umo):
        key = SessionKey.parse(umo)
        return (key.platform, key.message_type, key.target_id) if key else None

    def normalize_session_id(self, umo):
        return umo

    def build_session_key(self, umo):
        return SessionKey.parse(umo)

    def get_session_log_str(self, umo, config=None):
        return umo


class FakeConfigService:
    def get_session_config(self, umo):
        return {**SETTINGS, "_session_type": "friend"}


class FakeStorage:
    def __init__(self):
        self.saves = 0

    async def save_data(self):
        self.saves += 1


class FakeSchedulerService:
    def __init__(self, plugin):
        self.plugin = plugin
        self.jobs = []
        self.reschedules = []

    def is_session_paused(self, session_id):
        return False

    def compute_next_trigger(
        self, schedule_conf, session_id=None, forced_interval_seconds=None, **kwargs
    ):
        now = datetime.now(timezone.utc).timestamp()
        return (
            datetime.fromtimestamp(now + 1800, timezone.utc),
            now,
            1800,
            3600,
            1800,
            now + 1800,
            50.0,
        )

    def add_chat_job(self, session_id, run_date, trigger=None):
        self.jobs.append((session_id, run_date, trigger))

    async def schedule_next_chat_and_save(
        self, session_id, reset_counter=False, forced_interval_seconds=None
    ):
        self.reschedules.append(forced_interval_seconds)

    async def pause_session(self, *args, **kwargs):
        return True

    def clear_session_schedule_state(self, *args, **kwargs):
        return False


class FakeContextService:
    async def prepare_llm_request(self, session_id, **kwargs):
        return {
            "conv_id": "conv1",
            "history": [
                {"role": "user", "content": "我最近在准备面试"},
                {"role": "assistant", "content": "那你准备得怎么样"},
            ],
            "system_prompt": "你是一个自然、有边界感的人。",
            "platform_context": "",
            "session_id": session_id,
            "conversation": SimpleNamespace(persona_id="p1"),
        }

    @staticmethod
    def sanitize_history_content(history):
        return history

    @staticmethod
    def make_temp_text_part(text):
        return text


class FakeSender:
    def __init__(self):
        self.sent = []

    def build_proactive_event(self, session_id):
        return SimpleNamespace(session_id=session_id)

    async def send_proactive_message(
        self,
        session_id,
        text,
        event=None,
        initial_chain=None,
        delivery_plan=None,
        abort_check=None,
    ):
        self.sent.append({"session_id": session_id, "text": text})
        return True


class FakePlugin:
    timezone = timezone.utc

    def __init__(self):
        self.config = {"private_settings": SETTINGS}
        self.session_data = {UMO: {"unanswered_count": 0}}
        self.data_lock = asyncio.Lock()
        self.last_message_times = {}
        self.plugin_start_time = 0
        self.manual_trigger_sessions = set()
        self.web_admin_server = None
        self._terminating = False
        self.telemetry = None
        self.session_service = FakeSessionService()
        self.config_service = FakeConfigService()
        self.storage_service = FakeStorage()
        self.context = SimpleNamespace(conversation_manager=SimpleNamespace())
        self.scheduler_service = FakeSchedulerService(self)
        self.context_service = FakeContextService()
        self.sender_service = FakeSender()
        self.memory_bridge = None
        self.intensity_service = IntensityService(self)
        self.rhythm_service = RhythmService(self)
        self.conversation_state_service = ConversationStateService(self)
        self.persona_state_service = PersonaStateService(self)
        self.guard_service = GuardService(self)
        self.topic_pool_service = TopicPoolService(self)
        self.pacing_service = PacingService(self)
        self.llm_service = LlmService(self)
        self.orchestrator = FlowOrchestrator(self)


def _patch(monkeypatch, text):
    captured: dict = {}

    async def _fake_invoke_provider(provider, req):
        captured["req"] = req
        return SimpleNamespace(completion_text=text, result_chain=None)

    async def _fake_resolve_provider(self, session_id):
        return SimpleNamespace(name="fake")

    async def _noop_add_assistant_message(*args, **kwargs):
        return None

    async def _true_verify(*args, **kwargs):
        return True

    monkeypatch.setattr(
        "astrbot_plugin_proactive_chat.core.services.llm_service.invoke_provider",
        _fake_invoke_provider,
    )
    monkeypatch.setattr(LlmService, "resolve_chat_provider", _fake_resolve_provider)
    monkeypatch.setattr(
        "astrbot_plugin_proactive_chat.core.pipeline.flow_orchestrator.add_assistant_message",
        _noop_add_assistant_message,
    )
    monkeypatch.setattr(
        "astrbot_plugin_proactive_chat.core.pipeline.flow_orchestrator.verify_message_persisted",
        _true_verify,
    )
    return captured


def test_topic_candidates_injected_into_request(monkeypatch):
    captured = _patch(monkeypatch, HEALTHY_TEXT)
    plugin = FakePlugin()
    asyncio.run(plugin.orchestrator.run(UMO, TriggerSource.MANUAL))

    assert plugin.sender_service.sent, "健康文本应当正常发送"
    req = captured["req"]
    parts = list(getattr(req, "extra_user_content_parts", []) or [])
    joined = "\n".join(str(part) for part in parts)
    assert "<topic_candidates>" in joined
    assert "不要用「突然想起你…" in joined
    # 发送后应当记下已用角度与节奏状态。
    assert plugin.session_data[UMO]["topic_pool"]["used"]
    assert plugin.session_data[UMO]["pacing"]["last_sent_at"] > 0


def test_formula_text_is_blocked_and_cooled_down(monkeypatch):
    _patch(monkeypatch, FORMULA_TEXT)
    plugin = FakePlugin()
    asyncio.run(plugin.orchestrator.run(UMO, TriggerSource.MANUAL))

    assert not plugin.sender_service.sent, "八股文本必须被拦下，不能发出去"
    payload = plugin.session_data[UMO]
    assert payload["last_guard"]["allowed"] is False
    assert "recall_question_template" in payload["last_guard"]["reasons"]
    # 冷却：命中八股后至少 240 分钟不再发。
    cooldown_until = payload["pacing"]["cooldown_until"]
    assert cooldown_until > 0
    assert plugin.scheduler_service.reschedules
    assert max(plugin.scheduler_service.reschedules) >= 240 * 60
    # 话题池记住「上一轮被拦」，下一轮提示词会追加换角度约束。
    assert plugin.topic_pool_service.recently_blocked(UMO) is True


def test_second_formula_within_window_is_blocked(monkeypatch):
    """几小时内两条同款句式：第二条必须被拦。"""
    _patch(monkeypatch, "刚从RiNG出来，新曲过门死活打不顺。你那边在干嘛？")
    plugin = FakePlugin()
    asyncio.run(plugin.orchestrator.run(UMO, TriggerSource.MANUAL))
    assert plugin.sender_service.sent, "第一条 checkin 允许发出"

    # 用户没回，紧接着又来一条同款句式。
    plugin.pacing_service.reset_cooldown(UMO)
    plugin.session_data[UMO]["pacing"]["last_sent_at"] = 0
    plugin.session_data[UMO]["pacing"]["daily"] = {}
    plugin.session_data[UMO]["conversation_state"]["last_proactive_at"] = 0
    _patch(
        monkeypatch,
        "一早趁RiNG还没开门练了会儿鼓，结果罐装咖啡全凉了。你那边现在在干嘛？",
    )
    plugin.sender_service.sent.clear()
    asyncio.run(plugin.orchestrator.run(UMO, TriggerSource.MANUAL))

    assert not plugin.sender_service.sent, "窗口内同款句式必须被拦"
    reasons = plugin.session_data[UMO]["last_guard"]["reasons"]
    assert "repeated_formula" in reasons


def test_pacing_blocks_second_message_within_min_gap(monkeypatch):
    _patch(monkeypatch, HEALTHY_TEXT)
    plugin = FakePlugin()
    asyncio.run(plugin.orchestrator.run(UMO, TriggerSource.MANUAL))
    assert plugin.sender_service.sent

    # 刚发完一条，30 分钟后又触发：节奏控制应当拦下（最小间隔 90 分钟）。
    plugin.sender_service.sent.clear()
    asyncio.run(plugin.orchestrator.run(UMO, TriggerSource.SCHEDULE))
    assert not plugin.sender_service.sent
    assert plugin.scheduler_service.reschedules
