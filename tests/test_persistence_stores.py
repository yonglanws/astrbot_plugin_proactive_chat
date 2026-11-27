"""真实磁盘持久化测试：SessionStore、StorageService 与 OverrideStore。"""

from __future__ import annotations

import asyncio
import json

from astrbot_plugin_proactive_chat.core.store.override_store import OverrideStore
from astrbot_plugin_proactive_chat.core.store.session_store import SessionStore

UMO = "qq_official:FriendMessage:DISK1"


def test_session_store_save_and_load_roundtrip(tmp_path):
    async def scenario():
        store = SessionStore(tmp_path)
        payload = {
            UMO: {
                "unanswered_count": 3,
                "proactive_paused": True,
                "pause_reason": "max_unanswered",
                "last_sender_name": "测试用户",
            }
        }
        await store.save(payload)
        loaded = await store.load()
        assert loaded == payload
        assert not list(tmp_path.glob("session_data.json.*.tmp"))

    asyncio.run(scenario())


def test_session_store_save_concurrent_mutation_safe(tmp_path):
    async def scenario():
        store = SessionStore(tmp_path)
        live = {
            f"qq_official:FriendMessage:U{i}": {"unanswered_count": i}
            for i in range(40)
        }

        async def mutator():
            for i in range(40, 80):
                live[f"qq_official:FriendMessage:U{i}"] = {"unanswered_count": i}
                await asyncio.sleep(0)

        await asyncio.gather(store.save(live), mutator())
        loaded = await store.load()
        assert isinstance(loaded, dict)
        assert "qq_official:FriendMessage:U0" in loaded

    asyncio.run(scenario())


def test_session_store_merge_extended_fields():
    merged = SessionStore.merge_session_info(
        {
            "unanswered_count": 2,
            "last_sender_id": "old_id",
            "last_reply_quality": "perfunctory",
            "paused_at": 100.0,
            "pause_reason": "max_unanswered",
        },
        {
            "unanswered_count": 1,
            "last_sender_id": "new_id",
            "last_sender_name": "新昵称",
            "session_name": "备注名",
            "schedule_cancelled": True,
            "paused_at": 200.0,
            "pause_reason": "negative_feedback",
        },
    )
    assert merged["unanswered_count"] == 2
    assert merged["last_sender_id"] == "new_id"
    assert merged["last_sender_name"] == "新昵称"
    assert merged["session_name"] == "备注名"
    assert merged["schedule_cancelled"] is True
    assert merged["pause_reason"] == "negative_feedback"


def test_override_store_normalizes_keys_and_persists(tmp_path):
    async def scenario():
        store = OverrideStore(
            tmp_path,
            normalizer=lambda raw: raw.replace("raw_plat:", "qq_official:"),
        )
        await store.set_override("raw_plat:FriendMessage:U99", {"enable": True})
        assert store.list_sessions() == ["qq_official:FriendMessage:U99"]
        assert store.get_override("raw_plat:FriendMessage:U99") == {"enable": True}

        reloaded = OverrideStore(
            tmp_path,
            normalizer=lambda raw: raw.replace("raw_plat:", "qq_official:"),
        )
        assert reloaded.get_override("qq_official:FriendMessage:U99") == {
            "enable": True
        }

        await reloaded.delete_override("raw_plat:FriendMessage:U99")
        assert reloaded.list_sessions() == []
        saved = json.loads(
            (tmp_path / OverrideStore.OVERRIDES_FILE).read_text(encoding="utf-8")
        )
        assert saved == {}

    asyncio.run(scenario())


def test_session_store_migrates_legacy_json_zero_loss(tmp_path):
    legacy_payload = {
        UMO: {"unanswered_count": 2, "last_sender_name": "旧用户", "intensity": {"events": [1, 2]}},
        "qq_official:FriendMessage:DISK2": {"unanswered_count": 0, "proactive_paused": False},
    }
    legacy_file = tmp_path / "session_data.json"
    legacy_file.write_text(json.dumps(legacy_payload, ensure_ascii=False, indent=4), encoding="utf-8")

    store = SessionStore(tmp_path)
    loaded = asyncio.run(store.load())
    assert loaded == legacy_payload
    assert (tmp_path / "session_data.db").exists()
    assert not legacy_file.exists()
    assert (tmp_path / "session_data.json.migrated.bak").exists()

    # Subsequent load reads directly from SQLite with identical payload.
    reloaded = asyncio.run(SessionStore(tmp_path).load())
    assert reloaded == legacy_payload


def test_session_store_dirty_save_only_writes_changed_sessions(tmp_path):
    import sqlite3

    async def scenario():
        store = SessionStore(tmp_path)
        s1 = "qq_official:FriendMessage:S1"
        s2 = "qq_official:FriendMessage:S2"
        live = {s1: {"count": 1}, s2: {"count": 10}}
        assert await store.save(live) is True

        with sqlite3.connect(tmp_path / "session_data.db") as conn:
            ts_before = dict(conn.execute("SELECT session_id, updated_at FROM sessions").fetchall())

        await asyncio.sleep(0.02)
        live[s1]["count"] = 2
        assert await store.save(live, dirty_sessions=[s1]) is True

        with sqlite3.connect(tmp_path / "session_data.db") as conn:
            rows = dict(conn.execute("SELECT session_id, updated_at FROM sessions").fetchall())
        assert rows[s1] > ts_before[s1]
        assert rows[s2] == ts_before[s2]

        # Deleting a dirty session removes only that row.
        del live[s1]
        assert await store.save(live, dirty_sessions=[s1]) is True
        loaded = await SessionStore(tmp_path).load()
        assert loaded == {s2: {"count": 10}}

    asyncio.run(scenario())


def test_storage_service_attachment_retention_cleanup_is_strictly_scoped(tmp_path):
    import os
    from types import SimpleNamespace
    from astrbot_plugin_proactive_chat.core.services.storage_service import StorageService

    att_dir = tmp_path / "attachments"
    att_dir.mkdir()
    outside = tmp_path / "do_not_touch.dat"
    outside.write_bytes(b"x" * 2048)

    now = 1_750_000_000.0
    old_file = att_dir / "old.bin"
    old_file.write_bytes(b"a" * (512 * 1024))
    os.utime(old_file, (now - 40 * 86400, now - 40 * 86400))

    mid_file = att_dir / "mid.bin"
    mid_file.write_bytes(b"b" * (700 * 1024))
    os.utime(mid_file, (now - 5 * 86400, now - 5 * 86400))

    new_file = att_dir / "new.bin"
    new_file.write_bytes(b"c" * (700 * 1024))
    os.utime(new_file, (now - 1 * 86400, now - 1 * 86400))

    plugin = SimpleNamespace(
        data_dir=tmp_path,
        session_data_file=tmp_path / "session_data.json",
        session_data={},
        config={
            "private_settings": {
                "data_retention_settings": {
                    "attachment_retention_days": 30,
                    "attachment_max_total_mb": 1,  # 1 MiB cap -> forces mid.bin eviction
                }
            }
        },
    )
    svc = StorageService(plugin)
    stats = svc.cleanup_attachments_sync(now=now)
    assert stats["deleted_files"] == 2
    assert not old_file.exists()
    assert not mid_file.exists()
    assert new_file.exists()
    assert outside.exists()


def test_runtime_server_lazy_when_web_admin_disabled():
    from types import SimpleNamespace
    from astrbot_plugin_proactive_chat.core.console.runtime_server import WebConsoleServer

    plugin = SimpleNamespace(
        config={"web_admin": {"enabled": False, "password": ""}},
        session_data={},
    )
    server = WebConsoleServer(plugin)
    assert server.app is None
    assert server._web_admin_available is False


def test_storage_service_mixed_marked_and_unmarked_save_within_debounce(tmp_path):
    """Regression (#159): mark_dirty(s1)+save_data() followed by unmarked mutation to s2+save_data() must persist both."""
    from types import SimpleNamespace
    from astrbot_plugin_proactive_chat.core.services.storage_service import StorageService

    async def scenario():
        s1 = "qq_official:FriendMessage:MIX1"
        s2 = "qq_official:FriendMessage:MIX2"
        plugin = SimpleNamespace(
            data_dir=tmp_path,
            session_data_file=tmp_path / "session_data.json",
            session_data={s1: {"count": 1}, s2: {"count": 10}},
            config={},
        )
        svc = StorageService(plugin)
        await svc.save_data(immediate=True)

        # Caller A marks s1 dirty and enters debounce window
        plugin.session_data[s1]["count"] = 2
        svc.mark_dirty(s1)
        await svc.save_data()
        assert svc._full_sync_needed is False
        assert svc._explicit_dirty_pending is False

        # Caller B mutates s2 without mark_dirty() during active debounce
        plugin.session_data[s2]["count"] = 20
        await svc.save_data()
        assert svc._full_sync_needed is True

        await svc.flush()
        reloaded = await SessionStore(tmp_path).load()
        assert reloaded == {s1: {"count": 2}, s2: {"count": 20}}

    asyncio.run(scenario())


def test_runtime_server_stop_uses_graceful_exit_and_clears_state():
    from types import SimpleNamespace
    from astrbot_plugin_proactive_chat.core.console.runtime_server import WebConsoleServer

    async def scenario():
        plugin = SimpleNamespace(
            config={"web_admin": {"enabled": False, "password": ""}},
            session_data={},
        )
        ws = WebConsoleServer(plugin)
        exit_flags = {}

        class _FakeServer:
            def __init__(self):
                self.should_exit = False
                self.force_exit = False
                self.lifespan = SimpleNamespace(lifespan_task=None)

        fake_server = _FakeServer()
        ws.server = fake_server

        async def _fake_serve():
            while not fake_server.should_exit:
                await asyncio.sleep(0.01)
            exit_flags["should_exit"] = fake_server.should_exit
            exit_flags["force_exit"] = fake_server.force_exit

        ws.server_task = asyncio.create_task(_fake_serve())
        await asyncio.sleep(0.02)
        await ws.stop()

        assert exit_flags == {"should_exit": True, "force_exit": False}
        assert ws.server is None
        assert ws.server_task is None
        assert ws.app is None

    asyncio.run(scenario())


def test_notification_center_start_and_stop_cancels_cleanly(tmp_path):
    from types import SimpleNamespace
    from astrbot_plugin_proactive_chat.core.remote.notification_center import NotificationCenter

    async def scenario():
        plugin = SimpleNamespace(
            config={"notification_settings": {"enabled": True, "poll_interval_seconds": 300}},
            data_dir=tmp_path,
            version="1.0.0",
        )
        nc = NotificationCenter(plugin)
        await nc.start()
        assert nc._poll_task is not None
        assert not nc._poll_task.done()
        await nc.stop()
        assert nc._poll_task is None

    asyncio.run(scenario())
