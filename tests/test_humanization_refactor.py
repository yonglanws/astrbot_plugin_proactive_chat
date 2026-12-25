"""针对拟人化重构的回归测试：反散文小作文、开头词去重、Planner 上下文保留、气泡尊重换行、标签清洗。"""

from __future__ import annotations

import random
from types import SimpleNamespace

from astrbot_plugin_proactive_chat.core.domain.formula import (
    detect_ai_prose_issues,
    extract_opener_prefix,
)
from astrbot_plugin_proactive_chat.core.domain.humanization import (
    DeliveryPlanSettings,
    build_delivery_plan,
)
from astrbot_plugin_proactive_chat.core.features.plan_feature import (
    build_generation_context,
)
from astrbot_plugin_proactive_chat.core.services.conversation_memory_service import (
    ConversationMemoryService,
)
from astrbot_plugin_proactive_chat.core.services.conversation_state_service import (
    ConversationStateService,
)
from astrbot_plugin_proactive_chat.core.services.guard_service import GuardService
from astrbot_plugin_proactive_chat.core.services.llm_service import (
    DEFAULT_PROACTIVE_PROMPT,
    LlmService,
)

UMO = "qq_official:FriendMessage:REFACTOR1"


def _make_guard_plugin(extra_config=None):
    cfg = {"private_settings": extra_config or {}}
    return SimpleNamespace(config=cfg, session_data={})


def test_extract_opener_prefix_normalizes_habits():
    assert extract_opener_prefix("哼，那段旋律又改了一遍") == "哼"
    assert extract_opener_prefix("刚刚出门风好大") == "刚"
    assert extract_opener_prefix("呀吼～\n今天天气真不错") == "呀吼"
    assert extract_opener_prefix("对了，晚上想吃面") == "对了"
    assert extract_opener_prefix("我今天买了瓶汽水") == ""


def test_detect_ai_prose_issues_catches_real_prod_samples():
    em_dash_moral = (
        "窗台那盆便利店买的迷你薄荷，用剪完片剩的玻璃杯当花盆养着，"
        "今天居然冒了两片亮晶晶的新芽，一晒太阳满桌都是薄荷味——"
        "平安夜收到这种小惊喜，运气也太好了吧♪"
    )
    issues = detect_ai_prose_issues(em_dash_moral)
    assert "prose_em_dash" in issues
    assert "summary_moral_tail" in issues

    essay = "今天排练的时候我把后台那只老摇铃的铃舌重新系好了" * 4
    assert "essay_length" in detect_ai_prose_issues(essay, max_casual_chars=95)

    # 短消息、自然口语、短拟声破折号不能误伤
    assert detect_ai_prose_issues("刚下楼买水，风大得离谱") == []
    assert detect_ai_prose_issues("咻——水壶开了") == []
    assert detect_ai_prose_issues("两行很短的气泡\n刚到家先躺会儿") == []


def test_guard_blocks_repeated_habit_opener_and_strips_stickers():
    plugin = _make_guard_plugin()
    service = GuardService(plugin)
    service.record_sent_text(UMO, '哼，刚才弹琴手都冻僵了<sticker name="发呆"/>')
    assert "<sticker" not in service.recent_texts(UMO)[0]

    reasons = service.check_text(
        UMO,
        "哼，晚饭打算吃咖喱",
        settings=service.get_settings(),
    )
    assert "repetitive_opener" in reasons

    # 换掉开头词后正常放行
    ok_reasons = service.check_text(
        UMO,
        "晚饭打算吃咖喱，懒得做饭了",
        settings=service.get_settings(),
    )
    assert "repetitive_opener" not in ok_reasons


def test_guard_ai_prose_respects_safety_valve():
    plugin = _make_guard_plugin(
        {
            "humanization_settings": {
                "guard_settings": {
                    "enable": True,
                    "block_ai_prose": True,
                    "formula_max_consecutive_blocks": 2,
                    "max_message_chars": 300,
                }
            }
        }
    )
    service = GuardService(plugin)
    bad = (
        "窗台那盆薄荷晒了太阳满桌都是香味——"
        "平安夜收到这种小惊喜，运气也太好了吧♪"
    )
    assert "summary_moral_tail" in service.check_text(UMO, bad, settings=service.get_settings())
    service.record_formula_block(UMO)
    service.record_formula_block(UMO)
    # 达到连续拦截安全阀上限后放行，避免会话彻底静默
    assert "summary_moral_tail" not in service.check_text(UMO, bad, settings=service.get_settings())


def test_plan_context_keeps_recent_chat_first_even_with_huge_inputs():
    ctx = SimpleNamespace(
        extra={
            "system_prompt": "人设" * 500,
            "memory_context": "记忆" * 500,
            "topic_context": "账本" * 500,
            "topic_candidates": "候选" * 500,
            "history": [
                {"role": "user", "content": '刚刚面试完，超紧张<sticker name="哭"/>'},
                {"role": "assistant", "content": "辛苦了，结果什么时候出"},
            ],
            "humanization": {"intent_label": "延续话题"},
        }
    )
    built = build_generation_context(ctx)
    assert len(built) <= 1500
    assert "刚刚面试完，超紧张" in built
    assert "<sticker" not in built
    assert built.index("最近对话：") < built.index("本轮候选话题角度：")


def test_delivery_plan_preserves_explicit_newlines_above_threshold():
    settings = DeliveryPlanSettings(max_bubbles=3, bubble_length_threshold=38)
    text = "刚刚路过楼下看到一只超胖的橘猫\n蹲在电瓶车坐垫上死活不肯下去，车主都看傻了"
    plan = build_delivery_plan(text, settings, rng=random.Random(1))
    assert len(plan.bubbles) == 2
    assert "橘猫" in plan.bubbles[0].text
    assert "车主都看傻了" in plan.bubbles[1].text


def test_llm_dynamic_context_includes_opener_hint_and_strips_stickers():
    plugin = SimpleNamespace(config={}, timezone=None, session_data={})
    llm = LlmService(plugin)
    text = llm.build_dynamic_context_text(
        1,
        humanization={
            "recent_proactive_texts": [
                '哼，刚吃完晚饭<sticker name="日常"/>',
                "呀吼，出门吹风了",
            ]
        },
    )
    assert "<sticker" not in text
    assert "别再用这些词开头" in text
    assert "「哼」" in text
    assert "「呀吼」" in text
    assert "这一条节奏：" in text
    assert "35–65 字" in text
    assert "35–65 字" in DEFAULT_PROACTIVE_PROMPT


def test_texting_beat_scales_shorter_with_unanswered_and_avoids_repeat():
    from astrbot_plugin_proactive_chat.core.domain.texting_style import (
        choose_texting_beat,
        format_unanswered_calibration,
        should_skip_topic_pool,
    )

    assert "不提问" in format_unanswered_calibration(2)
    assert "20–35 字" in format_unanswered_calibration(3)
    assert should_skip_topic_pool(unanswered_count=2) is True
    assert should_skip_topic_pool(unanswered_count=0, user_open_loop_count=1, intent="continue_topic") is True
    assert should_skip_topic_pool(unanswered_count=0, user_open_loop_count=0, intent="new_topic") is False

    # 连着 2 条未回复时，绝不能抽到提问类或稍长类节奏
    rng = random.Random(7)
    for _ in range(30):
        beat = choose_texting_beat(unanswered_count=2, energy=0.9, rng=rng)
        assert beat.allow_question is False
        assert beat.id != "chatty_share"


def test_dense_prose_commas_and_question_while_unanswered():
    # 正常 45–60 字口语多逗号不应误伤（对齐真实被动回复）
    normal_passive = "还是桃香这张，笑着笑着突然瞪眼吐舌，可爱得不行。看你这么乐，松饼好好吃，下午放心补觉吧。"
    assert "prose_dense_clauses" not in detect_ai_prose_issues(normal_passive)
    # 真正超长密逗号书面句才拦（>85字且>=6个逗号）
    dense = (
        "今天排练结束之后，顺便去街角那家老咖啡店买了杯热拿铁，结果店员不小心给我多加了一大份厚奶泡，"
        "喝起来居然特别腻人，走回家的路上又吹了好大一阵冷风，整个人感觉更困更累了，早知道直接点杯冰美式清醒一下了"
    )
    assert "prose_dense_clauses" in detect_ai_prose_issues(dense)
    # 换行短气泡不能误伤
    assert "prose_dense_clauses" not in detect_ai_prose_issues("买了杯咖啡\n奶泡加多了有点腻")

    plugin = _make_guard_plugin()
    plugin.session_data[UMO] = {"unanswered_count": 2}
    service = GuardService(plugin)
    reasons = service.check_text(UMO, "今天天气还挺好的，你那儿呢？", settings=service.get_settings())
    assert "question_while_unanswered" in reasons


def test_platform_history_prompt_has_no_duplicate_meta_and_strips_stickers():
    from astrbot_plugin_proactive_chat.core.services.context_service import (
        DEFAULT_PLATFORM_HISTORY_PROMPT,
        ContextService,
    )

    assert "{{unanswered_count}}" not in DEFAULT_PLATFORM_HISTORY_PROMPT
    assert "{{current_time}}" not in DEFAULT_PLATFORM_HISTORY_PROMPT
    svc = ContextService(SimpleNamespace(timezone=None))
    cleaned = svc.sanitize_platform_context_text('晚安啦<sticker name="睡觉"/>')
    assert "<sticker" not in cleaned
    assert "晚安啦" in cleaned


def test_emotion_sensing_calibrates_beats_and_notes():
    from astrbot_plugin_proactive_chat.core.domain.texting_style import (
        choose_texting_beat,
        detect_user_emotion,
    )

    assert detect_user_emotion(["今天考试考砸了，好难过"]) == "low"
    assert detect_user_emotion(["熬大夜赶ddl，忙炸了"]) == "stressed"
    assert detect_user_emotion(["好累啊，有点感冒"]) == "tired"
    assert detect_user_emotion(["终于拿到offer太开心了"]) == "happy"
    assert detect_user_emotion(["嗯嗯知道了"]) == ""

    rng = random.Random(11)
    for _ in range(30):
        beat = choose_texting_beat(unanswered_count=0, user_emotion="low", rng=rng)
        assert beat.id not in {"tiny_reaction", "chatty_share", "light_ping"}

    plugin = SimpleNamespace(config={}, timezone=None, session_data={})
    llm = LlmService(plugin)
    note = llm.build_dynamic_context_text(
        0,
        humanization={"user_emotion": "low", "holiday_already_mentioned": True},
    )
    assert "有点难受/低落" in note
    assert "今天已经提过节日了" in note


def test_persona_archetype_energy_curve_and_fuzzy_time():
    from datetime import datetime
    from astrbot_plugin_proactive_chat.core.domain.texting_style import (
        detect_holiday_mention,
        format_fuzzy_time,
        infer_persona_archetype,
        persona_energy_curve_for,
    )

    assert infer_persona_archetype("她是25点Nightcord的作曲者，经常熬夜") == "night_owl"
    assert infer_persona_archetype("性格冷淡寡言、话少") == "cool_quiet"
    assert infer_persona_archetype("元气活泼、开朗热情") == "energetic"
    assert persona_energy_curve_for(23, "night_owl") > persona_energy_curve_for(9, "night_owl")
    assert format_fuzzy_time(datetime(2026, 12, 25, 2, 0)) == "周五凌晨"
    assert format_fuzzy_time(datetime(2026, 12, 26, 15, 0)) == "周六下午"
    assert detect_holiday_mention("平安夜快乐呀") == "平安夜"
    assert detect_holiday_mention("今天晚饭吃拉面") == ""


def test_agent_life_suppresses_generic_activity_text():
    from astrbot_plugin_proactive_chat.core.services.persona_state_service import (
        PersonaStateService,
    )

    star = SimpleNamespace(name="astrbot_plugin_agent_life", activated=True)
    plugin = SimpleNamespace(
        config={},
        timezone=None,
        session_data={},
        context=SimpleNamespace(get_all_stars=lambda: [star]),
    )
    svc = PersonaStateService(plugin)
    snap = svc.snapshot(UMO)
    assert snap["agent_life_active"] is True
    assert snap["activity"] == ""


def test_proactive_provider_id_override():
    import asyncio
    from unittest.mock import AsyncMock

    kimi_provider = SimpleNamespace(name="kimi")
    default_provider = SimpleNamespace(name="default")
    plugin = SimpleNamespace(
        config={
            "private_settings": {
                "humanization_settings": {
                    "generation_settings": {
                        "proactive_provider_id": "午睡/kimi-k3.2-flash"
                    }
                }
            }
        },
        context=SimpleNamespace(
            provider_manager=SimpleNamespace(
                get_provider_by_id=AsyncMock(
                    side_effect=lambda pid: kimi_provider if pid == "午睡/kimi-k3.2-flash" else None
                )
            ),
            get_current_chat_provider_id=AsyncMock(return_value="default_id"),
            get_using_provider=lambda umo=None: default_provider,
        ),
    )
    llm = LlmService(plugin)
    chosen = asyncio.run(llm.resolve_chat_provider(UMO))
    assert chosen is kimi_provider


def test_texting_beat_id_written_back_to_caller_dict(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    async def fake_invoke(provider, req):
        return SimpleNamespace(completion_text="刚下楼吹风，整个人都清醒了\n顺便买了杯热美式", result_chain=None)

    monkeypatch.setattr(
        "astrbot_plugin_proactive_chat.core.services.llm_service.invoke_provider",
        fake_invoke,
    )
    plugin = SimpleNamespace(
        config={},
        timezone=None,
        session_data={UMO: {"last_texting_beats": ["ultra_short"]}},
        context_service=SimpleNamespace(
            sanitize_history_content=lambda items: list(items),
            make_temp_text_part=lambda txt: txt,
        ),
        telemetry=None,
        intensity_service=None,
        context=SimpleNamespace(get_using_provider=lambda umo=None: object()),
    )
    llm = LlmService(plugin)
    llm.resolve_chat_provider = AsyncMock(return_value=object())
    hum = {}
    asyncio.run(
        llm.generate_llm_response(
            UMO,
            {"proactive_prompt": ""},
            [],
            "persona",
            0,
            humanization=hum,
        )
    )
    assert hum.get("texting_beat_id"), "texting_beat_id must be written back to caller dict"


def test_continuity_modes_follow_echo_bridge_fresh():
    from astrbot_plugin_proactive_chat.core.domain.continuity import (
        MODE_ECHO_PROACTIVE,
        MODE_FOLLOW_CHAT,
        MODE_FRESH_START,
        MODE_SOFT_BRIDGE,
        choose_continuity_mode,
    )

    now = 1_800_000_000.0

    # 1) 用户刚聊完不久且没说晚安 → 接住刚聊的话题，并跳过随机话题池
    d_chat = choose_continuity_mode(
        now=now,
        last_user_at=now - 1800,
        last_proactive_at=now - 7200,
        has_recent_proactive=True,
        recent_chat_texts=["用户: 今天剪片子卡住了"],
        unanswered_count=0,
    )
    assert d_chat.mode == MODE_FOLLOW_CHAT
    assert d_chat.skip_topic_pool is True
    assert d_chat.next_streak == 0

    # 2) 上一条主动消息 3 小时前发过、还没连跟太多次 → 顺着推进一小步
    d_echo = choose_continuity_mode(
        now=now,
        last_user_at=now - 18 * 3600,
        last_proactive_at=now - 3 * 3600,
        has_recent_proactive=True,
        continuity_streak=0,
        unanswered_count=1,
    )
    assert d_echo.mode == MODE_ECHO_PROACTIVE
    assert d_echo.skip_topic_pool is True
    assert d_echo.relax_last_motif is True
    assert d_echo.next_streak == 1

    # 3) 同一主动线已连跟 2 次 → 轻轻过渡，防止变成死循环连续剧
    d_bridge = choose_continuity_mode(
        now=now,
        last_user_at=now - 18 * 3600,
        last_proactive_at=now - 3 * 3600,
        has_recent_proactive=True,
        continuity_streak=2,
        unanswered_count=2,
    )
    assert d_bridge.mode == MODE_SOFT_BRIDGE
    assert d_bridge.skip_topic_pool is False
    assert d_bridge.next_streak == 0

    # 4) 沉默超过 24 小时 → 自然翻篇
    d_fresh = choose_continuity_mode(
        now=now,
        last_user_at=now - 48 * 3600,
        last_proactive_at=now - 36 * 3600,
        has_recent_proactive=True,
        continuity_streak=1,
    )
    assert d_fresh.mode == MODE_FRESH_START
    assert d_fresh.next_streak == 0


def test_plan_context_reads_platform_context_when_history_empty():
    from astrbot_plugin_proactive_chat.core.domain.continuity import (
        extract_recent_chat_excerpt,
    )

    platform_ctx = (
        "以下是你们最近在平台上的私聊记录（从旧到新）：\n"
        "<recent_chat>\n"
        "用户: 今晚去吃火锅啦\n"
        "我: 记得少放点辣，别又胃疼\n"
        "</recent_chat>"
    )
    lines = extract_recent_chat_excerpt(history=[], platform_context=platform_ctx, limit=5)
    assert lines == ["用户: 今晚去吃火锅啦", "我: 记得少放点辣，别又胃疼"]

    ctx = SimpleNamespace(
        extra={
            "history": [],
            "platform_context": platform_ctx,
            "humanization": {
                "intent_label": "延续话题",
                "continuity": {
                    "mode": "follow_chat",
                    "prompt_note": "衔接方式（顺着刚聊的内容）：自然接住最近聊天。",
                },
            },
        }
    )
    built = build_generation_context(ctx)
    assert "今晚去吃火锅啦" in built
    assert "顺着刚聊的内容" in built


def test_guard_relaxes_last_motif_in_echo_mode_and_blocks_duochuandian():
    plugin = _make_guard_plugin()
    service = GuardService(plugin)
    service.record_sent_text(UMO, "刚才在调副歌转场叠化，卡了好几遍")

    # 推进同一话题时（echo_proactive），复用紧邻上一条的话题词「转场叠化」不应被误拦
    followup = "早上那个转场叠化终于顺了，顺手导了预览版"
    reasons_echo = service.check_text(
        UMO, followup, settings=service.get_settings(), continuity_mode="echo_proactive"
    )
    assert "repeated_motif" not in reasons_echo

    # 但默认模式（fresh_start）仍严拦具体桥段重复
    reasons_fresh = service.check_text(
        UMO, followup, settings=service.get_settings(), continuity_mode="fresh_start"
    )
    assert "repeated_motif" in reasons_fresh

    # 「多穿点」套话拦截
    reasons_cliche = service.check_text(
        UMO, "今天降温了，出门多穿点", settings=service.get_settings()
    )
    assert "cliche_expression" in reasons_cliche


def test_topic_pool_skipped_for_echo_and_follow_chat():
    import asyncio
    from astrbot_plugin_proactive_chat.core.features.topic_pool_feature import (
        TopicPoolStage,
    )

    picked_calls = []
    plugin = SimpleNamespace(
        config={},
        session_data={UMO: {"continuity_streak": 0}},
        config_service=SimpleNamespace(get_session_config=lambda sid: {}),
        topic_pool_service=SimpleNamespace(
            pick=lambda *a, **kw: (picked_calls.append(1) or {"block": "<topic_candidates>", "ids": ["a"]}),
            recently_blocked=lambda sid: False,
        ),
        guard_service=None,
    )
    import time

    now = time.time()
    ctx = SimpleNamespace(
        session_id=UMO,
        unanswered_count=1,
        extra={
            "intent": "share_self",
            "history": [],
            "platform_context": "",
            "humanization": {
                "recent_proactive_texts": ["刚煮了汤圆结果粘成一坨"],
                "conversation_state": {"last_user_at": now - 18 * 3600, "last_proactive_at": now - 2 * 3600},
            },
        },
    )
    stage = TopicPoolStage(SimpleNamespace(plugin=plugin))
    asyncio.run(stage.handle(ctx))
    assert ctx.extra["continuity_mode"] == "echo_proactive"
    assert picked_calls == []
    assert ctx.extra["topic_candidates"] == ""


def test_topic_pool_clears_candidates_and_blocked_flag_on_send():
    from astrbot_plugin_proactive_chat.core.services.topic_pool_service import (
        TopicPoolService,
    )

    plugin = SimpleNamespace(config={}, session_data={})
    svc = TopicPoolService(plugin)
    svc.pick(UMO, intent="new_topic")
    assert svc.get_state(UMO)["last_candidates"]
    svc.record_blocked(UMO)
    assert svc.recently_blocked(UMO) is True

    svc.record_sent(UMO, "刚买了瓶汽水")
    state = svc.get_state(UMO)
    assert state["last_candidates"] == []
    assert state["last_blocked_at"] == 0.0
    assert svc.recently_blocked(UMO) is False

    svc.pick(UMO, intent="new_topic")
    assert svc.get_state(UMO)["last_candidates"]
    svc.clear_candidates(UMO)
    assert svc.get_state(UMO)["last_candidates"] == []


def test_extract_user_only_texts_skips_bot_and_persona():
    from astrbot_plugin_proactive_chat.core.domain.continuity import (
        extract_user_only_texts,
    )

    lines = [
        "小明: 今天好开心",
        "晓山瑞希: 我好累啊，想睡觉",
        "我: 好困",
        "assistant: 难受死了",
    ]
    assert extract_user_only_texts(lines, persona_name="晓山瑞希", limit=2) == [
        "今天好开心"
    ]


def test_recent_proactive_steering_aligns_timestamps_and_rewrite_respects_echo(monkeypatch):
    import asyncio
    import time
    from unittest.mock import AsyncMock
    from astrbot_plugin_proactive_chat.core.services.guard_service import (
        get_recent_proactive_steering,
    )
    from astrbot_plugin_proactive_chat.core.services.llm_service import LlmService

    now = time.time()
    captured = {}

    async def fake_invoke(provider, req):
        captured["prompt"] = req.prompt
        return SimpleNamespace(completion_text="贴纸贴手机壳上啦，一闪一闪超可爱")

    monkeypatch.setattr(
        "astrbot_plugin_proactive_chat.core.services.guard_service.invoke_provider",
        fake_invoke,
    )

    plugin = SimpleNamespace(
        config={"private_settings": {"humanization_settings": {"guard_settings": {"rewrite_on_fail": True}}}},
        timezone=None,
        session_data={
            UMO: {
                "last_proactive_texts": ["买了个发光蝴蝶结贴纸", "老消息"],
                "proactive_formula_history": [
                    {"text": "买了个发光蝴蝶结贴纸", "at": now - 10 * 86400},
                    {"text": "老消息", "at": now - 3600},
                ],
            }
        },
        llm_service=SimpleNamespace(resolve_chat_provider=AsyncMock(return_value=object())),
    )
    steering = get_recent_proactive_steering(plugin, UMO)
    assert len(steering["recent_proactive_timestamps"]) == 2
    assert steering["recent_proactive_timestamps"][1] > steering["recent_proactive_timestamps"][0]

    # Build dynamic context includes relative gap tags
    llm = LlmService(plugin)
    dyn = llm.build_dynamic_context_text(
        0,
        humanization={
            "recent_proactive_texts": steering["recent_proactive_texts"],
            "recent_proactive_timestamps": steering["recent_proactive_timestamps"],
            "continuity": {"mode": "echo_proactive", "prompt_note": "顺着推进"},
        },
    )
    assert "天前]" in dyn
    assert "小时前]" in dyn

    guard = GuardService(plugin)
    asyncio.run(
        guard._rewrite(
            UMO,
            "蝴蝶结贴纸——真的太好看了",
            ["prose_em_dash"],
            guard.get_settings(),
            continuity_mode="echo_proactive",
        )
    )
    assert "允许自然推进下面最新一条的话题" in captured["prompt"]


def test_user_open_loop_count_excludes_bot_questions():
    plugin = SimpleNamespace(config={}, session_data={})
    mem = ConversationMemoryService(plugin)
    mem.record_proactive(UMO, "今天吃什么呀？", intent="ask")
    assert mem.open_loop_count(UMO) == 1
    assert mem.user_open_loop_count(UMO) == 0

    from astrbot_plugin_proactive_chat.core.domain.humanization import ReplyQuality

    mem.record_user_message(UMO, "明天下午要去面试", ReplyQuality.SUBSTANTIVE)
    assert mem.user_open_loop_count(UMO) == 1


def test_intent_weights_penalize_repeating_last_intent():
    plugin = SimpleNamespace(config={}, session_data={})
    state_svc = ConversationStateService(plugin)
    d1 = state_svc.choose_intent(UMO, persona_energy=0.6, rng=random.Random(1))
    w_before = d1["weights"]["share_self"]
    state_svc.record_proactive_sent(UMO, "share_self")
    # Reset back to idle comparison by refreshing state with old timestamps
    st = state_svc.get_state(UMO)
    st["last_proactive_at"] = 0.0
    st["last_user_at"] = 0.0
    st["last_intent"] = "share_self"
    d2 = state_svc.choose_intent(UMO, persona_energy=0.6, rng=random.Random(1))
    assert d2["weights"]["share_self"] < w_before
