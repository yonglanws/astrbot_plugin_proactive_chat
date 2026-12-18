"""Regression tests for proactive_chat audit fixes (P0.1, P1.5, P1.8)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain

from astrbot_plugin_proactive_chat.core.domain.formula import (
    detect_formula_families,
    repeated_motifs,
)
from astrbot_plugin_proactive_chat.core.features.plan_feature import (
    PlanStage,
    build_generation_context,
)
from astrbot_plugin_proactive_chat.core.services import (
    generation_service as gen_mod,
    guard_service as guard_mod,
    llm_service as llm_mod,
    sender_service as sender_mod,
    topic_judge as tj_mod,
)
from astrbot_plugin_proactive_chat.core.services.generation_service import (
    CriticService,
    PlannerService,
)
from astrbot_plugin_proactive_chat.core.services.guard_service import (
    GuardService,
    get_recent_proactive_steering,
)
from astrbot_plugin_proactive_chat.core.services.llm_service import LlmService
from astrbot_plugin_proactive_chat.core.services.sender_service import SenderService
from astrbot_plugin_proactive_chat.core.services.topic_judge import TopicJudgeService

UMO = "qq_official:FriendMessage:USER_AUDIT_1"


def test_persist_history_passes_keyword_only_session_id(monkeypatch, tmp_path: Path) -> None:
    seen_calls: list[dict] = []

    async def astrbot_430_to_parts(
        chain, *, session_id: str, insert_attachment, attachments_dir
    ):
        seen_calls.append(
            {
                "session_id": session_id,
                "attachments_dir": attachments_dir,
            }
        )
        return [{"type": "plain", "text": "刚才练鼓顺手买了一瓶麦茶"}]

    monkeypatch.setattr(
        sender_mod, "message_chain_to_storage_message_parts", astrbot_430_to_parts
    )
    inserted: list[dict] = []

    async def fake_insert(**kwargs):
        inserted.append(kwargs)

    plugin = SimpleNamespace(
        data_dir=tmp_path,
        session_service=SimpleNamespace(
            parse_session_id=lambda sid: ("qq_official", "FriendMessage", "USER_AUDIT_1")
        ),
        context=SimpleNamespace(
            message_history_manager=SimpleNamespace(
                db=SimpleNamespace(insert_attachment=AsyncMock()),
                insert=fake_insert,
            )
        ),
    )
    sender = SenderService(plugin)
    chain = MessageChain([Plain("刚才练鼓顺手买了一瓶麦茶")])

    asyncio.run(
        sender.persist_proactive_message_to_platform_history(
            UMO, chain, transcript="刚才练鼓顺手买了一瓶麦茶"
        )
    )

    assert len(seen_calls) == 1
    assert seen_calls[0]["session_id"] == UMO
    assert len(inserted) == 1
    assert inserted[0]["platform_id"] == "qq_official"


def test_stateless_utility_llm_calls_clear_session_id(monkeypatch) -> None:
    recorded_reqs: list[tuple[str, str, object]] = []

    async def fake_invoke_planner(provider, req):
        recorded_reqs.append(("planner", req.session_id, req.conversation))
        return SimpleNamespace(
            completion_text='{"topic": "换琴弦", "goal": "分享", "tone": "轻松", "avoid": "反问"}'
        )

    async def fake_invoke_critic(provider, req):
        recorded_reqs.append(("critic", req.session_id, req.conversation))
        return SimpleNamespace(completion_text='{"pass": true, "reason": "ok", "rewrite": ""}')

    async def fake_invoke_judge(provider, req):
        recorded_reqs.append(("judge", req.session_id, req.conversation))
        return SimpleNamespace(
            completion_text='{"closed": ["0"], "new_topic": "", "reply_quality": "substantive"}'
        )

    async def fake_invoke_rewrite(provider, req):
        recorded_reqs.append(("rewrite", req.session_id, req.conversation))
        return SimpleNamespace(completion_text="刚才把琴弦换好了，指尖有点麻。")

    monkeypatch.setattr(gen_mod, "invoke_provider", fake_invoke_planner)
    plugin = SimpleNamespace(
        config={},
        session_data={},
        context=SimpleNamespace(
            provider_manager=SimpleNamespace(get_provider_by_id=AsyncMock(return_value=None))
        ),
        llm_service=SimpleNamespace(
            resolve_chat_provider=AsyncMock(return_value=SimpleNamespace(name="aux"))
        ),
    )
    asyncio.run(
        PlannerService(plugin).plan(
            UMO,
            context_text="最近聊天",
            session_config={"humanization_settings": {"generation_settings": {"planner_enabled": True}}},
        )
    )

    monkeypatch.setattr(gen_mod, "invoke_provider", fake_invoke_critic)
    asyncio.run(
        CriticService(plugin).review(
            UMO,
            "刚才路过琴行顺手看了一圈。",
            context_text="最近聊天",
            session_config={"humanization_settings": {"generation_settings": {"critic_enabled": True}}},
        )
    )

    monkeypatch.setattr(tj_mod, "invoke_provider", fake_invoke_judge)
    plugin.config_service = SimpleNamespace(get_session_config=lambda sid: {})
    plugin.context.message_history_manager = None
    asyncio.run(
        TopicJudgeService(plugin).should_resume(
            UMO,
            "我今天刚去琴行试了一把新琴，音色特别亮。",
            session_config={"private_settings": {"pause_settings": {"resume_mode": "llm_topic"}}},
        )
    )

    monkeypatch.setattr(guard_mod, "invoke_provider", fake_invoke_rewrite)
    guard = GuardService(plugin)
    conv = SimpleNamespace(cid="conv-real-123")
    asyncio.run(
        guard.review(
            UMO,
            "作为一个AI，我突然好想你，在干嘛？",
            session_config={
                "humanization_settings": {
                    "guard_settings": {"enable": True, "rewrite_on_fail": True}
                }
            },
            conversation=conv,
        )
    )

    assert [name for name, _, _ in recorded_reqs] == ["planner", "critic", "judge", "rewrite"]
    assert all(sid == "" and conversation is None for _, sid, conversation in recorded_reqs)


def test_repeated_motifs_blocks_reused_vignettes_without_false_positives() -> None:
    assert repeated_motifs(
        "早上路过谱架差点又踩歪了一个键，自己站在那儿笑半天。",
        ["刚才排练时不小心踩歪了一个键，气得差点重来一遍。"],
    )
    assert repeated_motifs(
        "刚出门一脚踩进雪化泥水里，裤脚全溅湿了。",
        ["早上街头到处都是雪化泥水，走路得挑砖缝踩。"],
    )
    assert repeated_motifs(
        "这会儿窝在沙发里高把位循环一首歌，指尖都有点热了。",
        ["下午练完基本功就只剩高把位循环一首歌，越弹越顺。"],
    )
    assert (
        repeated_motifs(
            "今天下午顺手买了杯冰美式，结果吸管掉地上了。",
            ["今天下午整理完鼓谱，顺路去巷口喂了三花猫。"],
        )
        == []
    )
    assert "checkin" in detect_formula_families("刚下楼买了杯咖啡，你觉得呢？")


def test_guard_blocks_repeated_motif_even_with_low_total_similarity() -> None:
    plugin = SimpleNamespace(
        config={
            "humanization_settings": {
                "guard_settings": {
                    "enable": True,
                    "repeat_similarity": 0.9,
                    "block_formula": False,
                }
            }
        },
        session_data={
            UMO: {
                "last_proactive_texts": [
                    "昨晚在排练室整理效果器，结果收拾完才发现忘记带伞。"
                ]
            }
        },
    )
    guard = GuardService(plugin)
    reasons = guard.check_text(
        UMO,
        "刚下楼买宵夜，到便利店门口才想起上次排练踩歪了一个键的窘事。",
        settings=guard.get_settings(),
    )
    assert "repeated_motif" not in reasons

    reasons_dup = guard.check_text(
        UMO,
        "刚才下楼的时候忽然觉得自己真粗心，大清早出门在楼道里居然还又一次踩歪了一个键，明明昨天才摔过。",
        settings=guard.get_settings(),
    )
    # Only checks against recent_texts stored in session_data; add the exact prior motif first.
    plugin.session_data[UMO]["last_proactive_texts"].append(
        "排练刚结束没多久，刚才顺键踩歪了一个键，把大家都逗笑了。"
    )
    reasons_dup = guard.check_text(
        UMO,
        "大清早坐在电子琴前试音色居然又踩歪了一个键，今天手感真有点迷。",
        settings=guard.get_settings(),
    )
    assert "repeated_motif" in reasons_dup


def test_recent_proactive_and_question_steering_flow_to_plan_and_writer(monkeypatch) -> None:
    captured_reqs: list = []

    async def fake_invoke(provider, req):
        captured_reqs.append(req)
        return SimpleNamespace(completion_text="刚到巷口买到温豆浆，热乎得很。")

    monkeypatch.setattr(llm_mod, "invoke_provider", fake_invoke)

    plugin = SimpleNamespace(
        config={"proactive_prompt": ""},
        timezone=None,
        session_data={
            UMO: {
                "last_proactive_texts": [
                    "刚才收拾完鼓棒顺手拍了张夕阳，你那边还在忙吗？",
                ]
            }
        },
        config_service=SimpleNamespace(get_session_config=lambda sid: {}),
        context_service=SimpleNamespace(
            make_temp_text_part=lambda txt: {"text": txt},
            sanitize_history_content=lambda items: items,
        ),
        llm_service=None,
        guard_service=None,
        intensity_service=None,
        telemetry=SimpleNamespace(enabled=False),
    )

    steering = get_recent_proactive_steering(plugin, UMO)
    assert steering["last_proactive_had_question"] is True
    assert steering["recent_proactive_texts"] == [
        "刚才收拾完鼓棒顺手拍了张夕阳，你那边还在忙吗？"
    ]

    ctx = SimpleNamespace(
        session_id=UMO,
        extra={"humanization": {}},
    )
    stage = PlanStage(SimpleNamespace(plugin=plugin))
    asyncio.run(stage.handle(ctx))
    built = build_generation_context(ctx)
    assert "问句交替要求" in built
    assert "刚才收拾完鼓棒顺手拍了张夕阳" in built

    llm_service = LlmService(plugin)
    llm_service.resolve_chat_provider = AsyncMock(return_value=SimpleNamespace(name="main"))
    llm_service.dispatch_llm_request_hooks = AsyncMock(return_value=False)

    prefix_history = [{"role": "user", "content": "昨天那首曲子不错"}]
    asyncio.run(
        llm_service.generate_llm_response(
            event=SimpleNamespace(),
            session_id=UMO,
            history_messages=prefix_history,
            session_config={"proactive_prompt": ""},
            system_prompt="base persona",
            platform_context="",
            unanswered_count=1,
            humanization={},
        )
    )

    assert len(captured_reqs) == 1
    req = captured_reqs[0]
    assert req.session_id == UMO
    # Prefix history stays strictly untouched for KV cache hits.
    assert req.contexts == prefix_history
    dynamic_blob = "\n".join(part["text"] for part in req.extra_user_content_parts)
    assert "问句交替要求" in dynamic_blob
    assert "刚才收拾完鼓棒顺手拍了张夕阳" in dynamic_blob
