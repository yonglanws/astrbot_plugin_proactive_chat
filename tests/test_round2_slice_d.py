"""Round 2 Slice D optimization & regression tests for proactive_chat."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot.core.message.components import Plain, Record
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform import PlatformStatus

from astrbot_plugin_proactive_chat.core.adapters.astrbot_conversation import (
    add_assistant_message,
)
from astrbot_plugin_proactive_chat.core.adapters.astrbot_event import (
    ProactiveMessageEvent,
)
from astrbot_plugin_proactive_chat.core.domain.delivery_report import (
    is_media_download_error,
    is_non_retryable_platform_error,
    is_permanent_delivery_error,
)
from astrbot_plugin_proactive_chat.core.domain.humanization import GenerationSettings
from astrbot_plugin_proactive_chat.core.features.plan_feature import (
    build_generation_context,
)
from astrbot_plugin_proactive_chat.core.remote.notification_center import (
    NotificationCenter,
)
from astrbot_plugin_proactive_chat.core.services import (
    generation_service as gen_mod,
    guard_service as guard_mod,
    sender_service as sender_mod,
    topic_judge as tj_mod,
)
from astrbot_plugin_proactive_chat.core.services.generation_service import (
    CriticService,
    PlannerService,
)
from astrbot_plugin_proactive_chat.core.services.guard_service import GuardService
from astrbot_plugin_proactive_chat.core.services.sender_service import SenderService
from astrbot_plugin_proactive_chat.core.services.storage_service import (
    DEFAULT_ATTACHMENT_MAX_TOTAL_MB,
    DEFAULT_ATTACHMENT_RETENTION_DAYS,
)
from astrbot_plugin_proactive_chat.core.services.topic_judge import TopicJudgeService
from astrbot_plugin_proactive_chat.core.store.session_store import SessionStore

UMO = "qq_official:FriendMessage:USER_D1"


def test_attachment_retention_defaults_lowered() -> None:
    assert DEFAULT_ATTACHMENT_RETENTION_DAYS == 7
    assert DEFAULT_ATTACHMENT_MAX_TOTAL_MB == 256


def _parts(chain: MessageChain) -> list:
    raw = getattr(chain, "chain", None)
    return list(raw) if raw is not None else list(chain)


def test_persist_history_replaces_raw_audio_by_default(tmp_path: Path, monkeypatch) -> None:
    captured_chains: list[MessageChain] = []

    async def fake_to_parts(chain, *, insert_attachment, attachments_dir):
        captured_chains.append(chain)
        return [{"type": "plain", "text": str(c)} for c in _parts(chain)]

    monkeypatch.setattr(sender_mod, "message_chain_to_storage_message_parts", fake_to_parts)

    history_mgr = SimpleNamespace(
        db=SimpleNamespace(insert_attachment=AsyncMock()),
        insert=AsyncMock(),
    )
    plugin = SimpleNamespace(
        data_dir=tmp_path,
        config={},
        session_service=SimpleNamespace(
            parse_session_id=lambda s: ("qq_official", "FriendMessage", "USER_D1")
        ),
        context=SimpleNamespace(message_history_manager=history_mgr),
    )
    sender = SenderService(plugin)

    async def scenario():
        await sender.persist_proactive_message_to_platform_history(
            UMO,
            MessageChain([Record(file=str(tmp_path / "voice.wav"))]),
            transcript="晚上好呀",
        )

    asyncio.run(scenario())
    assert len(captured_chains) == 1
    parts = _parts(captured_chains[0])
    assert all(not isinstance(c, Record) for c in parts)
    assert any(isinstance(c, Plain) and "[语音消息]" in c.text and "晚上好呀" in c.text for c in parts)
    # attachments dir should not even be created when chain was sanitized to Plain-only
    assert not (tmp_path / "attachments").exists()


def test_persist_history_can_opt_in_raw_audio(tmp_path: Path, monkeypatch) -> None:
    captured_chains: list[MessageChain] = []

    async def fake_to_parts(chain, *, insert_attachment, attachments_dir):
        captured_chains.append(chain)
        return [{"type": "record"}]

    monkeypatch.setattr(sender_mod, "message_chain_to_storage_message_parts", fake_to_parts)
    history_mgr = SimpleNamespace(
        db=SimpleNamespace(insert_attachment=AsyncMock()),
        insert=AsyncMock(),
    )
    plugin = SimpleNamespace(
        data_dir=tmp_path,
        config={
            "private_settings": {
                "data_retention_settings": {"persist_audio_attachments": True}
            }
        },
        session_service=SimpleNamespace(
            parse_session_id=lambda s: ("qq_official", "FriendMessage", "USER_D1")
        ),
        context=SimpleNamespace(message_history_manager=history_mgr),
    )
    sender = SenderService(plugin)
    asyncio.run(
        sender.persist_proactive_message_to_platform_history(
            UMO, MessageChain([Record(file=str(tmp_path / "voice.wav"))])
        )
    )
    assert any(isinstance(c, Record) for c in _parts(captured_chains[0]))


def test_add_assistant_message_prefers_append_only_conversation_store() -> None:
    append_mock = AsyncMock(return_value=[])
    get_mock = AsyncMock()
    update_mock = AsyncMock()
    conv_mgr = SimpleNamespace(
        db=SimpleNamespace(
            conversation_store=SimpleNamespace(append=append_mock),
            get_conversation_by_id=get_mock,
            update_conversation=update_mock,
        )
    )

    asyncio.run(add_assistant_message(conv_mgr, "cid-430", "早安呀"))
    append_mock.assert_awaited_once()
    cid_arg, events_arg = append_mock.call_args.args
    assert cid_arg == "cid-430"
    assert len(events_arg) == 1
    assert events_arg[0]["type"] == "message.appended"
    assert events_arg[0]["payload"]["message"]["role"] == "assistant"
    # Must NOT fall back to legacy_replace full rewrite!
    get_mock.assert_not_awaited()
    update_mock.assert_not_awaited()


def test_delivery_error_classification_qq_official_codes() -> None:
    assert is_permanent_delivery_error("qq error code 40054004")
    assert is_permanent_delivery_error("errcode: 40034105")
    assert is_media_download_error("40093007 富媒体文件下载失败")
    assert is_non_retryable_platform_error("40034128 quota")
    assert is_non_retryable_platform_error("40093007")


def test_event_send_no_double_send_on_platform_failure_and_silk_downgrade(monkeypatch) -> None:
    from astrbot_plugin_proactive_chat.core.adapters import astrbot_event as ev_mod

    monkeypatch.setattr(
        ev_mod,
        "MessageSession",
        lambda **kwargs: SimpleNamespace(**kwargs),
    )
    send_by_session = AsyncMock(side_effect=RuntimeError("40054004 no permission"))
    core_send = AsyncMock(return_value=True)
    platform = SimpleNamespace(
        status=PlatformStatus.RUNNING,
        meta=lambda: SimpleNamespace(id="qq_official", name="qq_official"),
        send_by_session=send_by_session,
    )
    plugin = SimpleNamespace(
        context=SimpleNamespace(
            platform_manager=SimpleNamespace(get_insts=lambda: [platform]),
            send_message=core_send,
        ),
        session_data={},
    )
    ev = ProactiveMessageEvent.__new__(ProactiveMessageEvent)
    ev._proactive_plugin = plugin
    ev._proactive_target_id = "USER_D1"
    ev._proactive_umo = UMO
    ev._proactive_persist_history = None
    ev.platform_meta = SimpleNamespace(id="qq_official", name="qq_official")
    ev.proactive_sent_chains = []
    ev.proactive_send_failed = False
    ev.proactive_last_error = ""
    ev._has_send_oper = False

    ok = asyncio.run(ev.send(MessageChain([Plain(text="hello")])))
    assert ok is False
    assert send_by_session.await_count == 1
    # Must NOT double-send via core API after running platform already attempted!
    core_send.assert_not_awaited()

    # Now test 40093007 silk downgrade on mixed [Record, Plain] chain
    calls: list[MessageChain] = []

    async def silk_then_text(sess_obj, msg_chain):
        calls.append(msg_chain)
        if any(isinstance(c, Record) for c in _parts(msg_chain)):
            raise RuntimeError("40093007 富媒体文件下载失败")

    platform.send_by_session = AsyncMock(side_effect=silk_then_text)
    ok2 = asyncio.run(
        ev.send(MessageChain([Record(file="x.silk"), Plain(text="备用文本")]))
    )
    assert ok2 is True
    assert len(calls) == 2
    assert all(not isinstance(c, Record) for c in _parts(calls[1]))
    core_send.assert_not_awaited()


def test_session_store_reuses_persistent_conn_and_creates_updated_at_index(
    tmp_path: Path, monkeypatch
) -> None:
    open_calls = 0
    real_open = SessionStore._get_conn_locked

    from astrbot_plugin_proactive_chat.core.store import session_store as ss_mod

    orig_open_sqlite = ss_mod._open_sqlite

    def counting_open(db_path, *, check_same_thread=False):
        nonlocal open_calls
        open_calls += 1
        return orig_open_sqlite(db_path, check_same_thread=check_same_thread)

    monkeypatch.setattr(ss_mod, "_open_sqlite", counting_open)

    async def scenario():
        store = SessionStore(tmp_path)
        data = {UMO: {"count": 1}}
        assert await store.save(data) is True
        data[UMO]["count"] = 2
        assert await store.save(data, dirty_sessions=[UMO]) is True
        data[UMO]["count"] = 3
        assert await store.save(data, dirty_sessions=[UMO]) is True
        assert open_calls == 1  # WAL PRAGMA & DDL executed only ONCE!
        store.close()

    asyncio.run(scenario())

    with sqlite3.connect(tmp_path / "session_data.db") as conn:
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        journal_limit = conn.execute("PRAGMA journal_size_limit").fetchone()[0]
    assert "idx_sessions_updated_at" in indexes
    assert journal_limit is not None


def test_topic_judge_heuristic_prefilter_and_fallback_provider(monkeypatch) -> None:
    invoke_calls: list[str] = []

    async def fake_invoke(provider, req):
        invoke_calls.append(provider.name)
        if provider.name == "primary":
            raise RuntimeError("503 overloaded")
        return SimpleNamespace(
            completion_text='{"new_topic": true, "reason": "backup ok"}'
        )

    monkeypatch.setattr(tj_mod, "invoke_provider", fake_invoke)

    p1 = SimpleNamespace(name="primary")
    p2 = SimpleNamespace(name="backup")
    providers_by_id = {"p1": p1, "p2": p2}

    async def get_provider_by_id(pid):
        return providers_by_id.get(pid)

    plugin = SimpleNamespace(
        session_data={
            UMO: {
                "unanswered_count": 4,
                "last_topic_judge": {"new_topic": False, "message": "旧抱怨"},
                "last_proactive_texts": ["早点睡"],
                "conversation_state": {"last_proactive_at": time.time() - 5.0},
            }
        },
        config={},
        context=SimpleNamespace(
            provider_manager=SimpleNamespace(get_provider_by_id=get_provider_by_id),
            conversation_manager=None,
        ),
        llm_service=SimpleNamespace(resolve_chat_provider=AsyncMock(return_value=p2)),
    )
    svc = TopicJudgeService(plugin)
    cfg = {
        "pause_settings": {
            "resume_mode": "llm_topic",
            "topic_judge_provider_id": "p1",
            "topic_judge_fallback_provider_ids": ["p2"],
        }
    }

    # 1. Trivial filler skipped without LLM
    res_filler, info_filler = asyncio.run(svc.should_resume(UMO, "嗯嗯", cfg))
    assert res_filler is False
    assert info_filler["mode"] == "heuristic"
    assert invoke_calls == []

    # 2. Duplicate rejected message skipped without LLM
    res_dup, info_dup = asyncio.run(svc.should_resume(UMO, "旧抱怨", cfg))
    assert res_dup is False
    assert info_dup["reason"] == "heuristic_duplicate_message"
    assert invoke_calls == []

    # 3. Genuine new topic calls primary -> falls back to p2 on error
    res_real, info_real = asyncio.run(
        svc.should_resume(UMO, "今天去看了新电影超级好看", cfg)
    )
    assert res_real is True
    assert invoke_calls == ["primary", "backup"]
    assert info_real["fallback"] is False


def test_plan_context_capped_to_1500_and_planner_fallback(monkeypatch) -> None:
    ctx = SimpleNamespace(
        extra={
            "system_prompt": "人" * 2000,
            "memory_context": "记" * 2000,
            "topic_context": "话" * 2000,
            "history": [{"role": "user", "content": "聊" * 500} for _ in range(10)],
            "humanization": {"intent_label": "share"},
        }
    )
    built = build_generation_context(ctx)
    assert len(built) <= 1500

    settings = GenerationSettings.from_dict(
        {
            "planner_enabled": True,
            "planner_provider_id": "p1",
            "planner_fallback_provider_ids": "p2, p3",
        }
    )
    assert settings.planner_fallback_provider_ids == ("p2", "p3")

    calls: list[str] = []

    async def fake_invoke(provider, req):
        calls.append(provider.name)
        assert len(req.prompt) < 1800
        if provider.name == "p1":
            raise asyncio.TimeoutError()
        return SimpleNamespace(
            completion_text='{"topic": "晚饭", "goal": "关心", "tone": "轻松", "avoid": "催促"}'
        )

    monkeypatch.setattr(gen_mod, "invoke_provider", fake_invoke)

    provs = {"p1": SimpleNamespace(name="p1"), "p2": SimpleNamespace(name="p2")}
    plugin = SimpleNamespace(
        config={},
        context=SimpleNamespace(
            provider_manager=SimpleNamespace(
                get_provider_by_id=AsyncMock(side_effect=lambda pid: provs.get(pid))
            )
        ),
        llm_service=SimpleNamespace(resolve_chat_provider=AsyncMock(return_value=None)),
    )
    planner = PlannerService(plugin)
    plan = asyncio.run(
        planner.plan(
            UMO,
            context_text="x" * 5000,
            session_config={
                "humanization_settings": {
                    "generation_settings": {
                        "planner_enabled": True,
                        "planner_provider_id": "p1",
                        "planner_fallback_provider_ids": ["p2"],
                    }
                }
            },
        )
    )
    assert plan is not None and plan["topic"] == "晚饭"
    assert calls == ["p1", "p2"]


def test_compiled_regex_caches_and_atomic_notification_save(tmp_path: Path) -> None:
    guard_mod._compile_custom_blocked_re.cache_clear()
    p1 = guard_mod._compile_custom_blocked_re(r"禁词\d+")
    p2 = guard_mod._compile_custom_blocked_re(r"禁词\d+")
    assert p1 is p2

    sender_mod._compile_words_re.cache_clear()
    w1 = sender_mod._compile_words_re(("。", "！"))
    w2 = sender_mod._compile_words_re(("。", "！"))
    assert w1 is w2

    plugin = SimpleNamespace(config={}, data_dir=tmp_path)
    nc = NotificationCenter(plugin)
    nc._cache = {"last_sync_at": "2026-11-28T00:00:00Z", "items": [{"id": 1}], "read_map": {}}
    asyncio.run(nc.save_cache())
    assert json.loads(nc.cache_file.read_text(encoding="utf-8"))["items"] == [{"id": 1}]
    # No leftover temp files after atomic replace
    assert not list(tmp_path.glob("*.tmp"))


def test_notification_center_reuses_pooled_http_session_and_closes_on_stop(
    tmp_path: Path, monkeypatch
) -> None:
    from astrbot_plugin_proactive_chat.core.remote import notification_center as nc_mod

    created_sessions: list[object] = []

    class FakeResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def text(self, encoding="utf-8"):
            return json.dumps(
                [
                    {
                        "id": 42,
                        "title": "Test",
                        "content": "Body",
                        "type": "INFO",
                        "created_at": "2026-11-28T00:00:00Z",
                        "is_active": True,
                    }
                ]
            )

    class FakeClientSession:
        def __init__(self, *, timeout=None):
            self.timeout = timeout
            self.closed = False
            self.get_calls = 0
            created_sessions.append(self)

        def get(self, url, headers=None):
            self.get_calls += 1
            return FakeResp()

        async def close(self):
            self.closed = True

    monkeypatch.setattr(nc_mod.aiohttp, "ClientSession", FakeClientSession)

    async def scenario():
        plugin = SimpleNamespace(config={}, data_dir=tmp_path, version="1.0.0")
        nc = NotificationCenter(plugin)
        items1 = await nc._fetch_remote_items()
        items2 = await nc._fetch_remote_items()
        assert len(items1) == 1 and len(items2) == 1
        assert len(created_sessions) == 1
        assert created_sessions[0].get_calls == 2
        assert created_sessions[0].closed is False

        await nc.stop()
        assert created_sessions[0].closed is True
        assert nc._http_session is None

    asyncio.run(scenario())
