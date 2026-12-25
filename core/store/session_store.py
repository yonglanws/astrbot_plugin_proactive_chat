"""会话数据持久化与键规范化。

由旧 core/data_storage.py 等价搬迁而来。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from astrbot.api import logger


_SNAPSHOT_CHUNK_SIZE = 64
_MISSING = object()
_SQLITE_BUSY_TIMEOUT_MS = 5000
_SQLITE_CACHE_SIZE_KB = -2048  # 2 MiB max page cache
_SQLITE_JOURNAL_SIZE_LIMIT_BYTES = 67108864  # 64 MiB WAL size cap


def _clone_json_value(value: Any) -> Any:
    """快速浅树拷贝 JSON 值，避免全量 copy.deepcopy 的 dispatch/memo 开销。"""
    value_type = type(value)
    if value_type is dict:
        return {k: _clone_json_value(v) for k, v in value.items()}
    if value_type is list:
        return [_clone_json_value(item) for item in value]
    if value_type in (str, int, float, bool) or value is None:
        return value
    return copy.deepcopy(value)


def _serialize_session_payload(value: Any) -> str:
    """将单条会话状态序列化为紧凑 JSON（无多余缩进空格，节省 I/O 与内存）。"""
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _digest_payload(serialized: str) -> bytes:
    """对紧凑 JSON 文本做 16 字节 blake2b 摘要，用于跳过未变更会话的重复写盘。"""
    return hashlib.blake2b(serialized.encode("utf-8"), digest_size=16).digest()


def _open_sqlite(
    db_path: Path, *, check_same_thread: bool = False
) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(db_path),
        timeout=_SQLITE_BUSY_TIMEOUT_MS / 1000.0,
        check_same_thread=check_same_thread,
    )
    conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(f"PRAGMA journal_size_limit={_SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
    conn.execute(f"PRAGMA cache_size={_SQLITE_CACHE_SIZE_KB}")
    conn.execute("PRAGMA mmap_size=0")
    conn.execute("PRAGMA temp_store=FILE")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_sessions_updated_at
        ON sessions(updated_at DESC)
        """
    )
    return conn


class SessionStore:
    """负责会话状态的持久化（SQLite KV + 增量脏写 + 旧 session_data.json 零丢失迁移）。"""

    def __init__(self, data_dir: Any, filename: str = "session_data.json") -> None:
        self.data_dir = Path(data_dir)
        self.session_data_file = self.data_dir / filename
        self._persisted_digests: dict[str, bytes] = {}
        self._db_initialized: bool = False
        self._conn_lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._conn_db_path: Path | None = None

    @property
    def session_db_file(self) -> Path:
        """与 session_data_file 同目录同前缀的 SQLite KV 库路径。"""
        return Path(self.session_data_file).with_suffix(".db")

    def _get_conn_locked(self, db_path: Path) -> sqlite3.Connection:
        """在持锁状态下复用持久 SQLite 连接；仅在初始化/路径变更时执行 PRAGMA 与 DDL。"""
        if (
            self._conn is not None
            and self._conn_db_path == db_path
            and db_path.exists()
        ):
            return self._conn
        self._close_conn_locked()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = _open_sqlite(db_path, check_same_thread=False)
        self._conn = conn
        self._conn_db_path = db_path
        return conn

    def _close_conn_locked(self) -> None:
        conn = self._conn
        self._conn = None
        self._conn_db_path = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        """显式关闭持久 SQLite 连接。"""
        with self._conn_lock:
            self._close_conn_locked()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _migrate_legacy_json_sync(self, db_path: Path, json_path: Path) -> dict:
        """一次性将历史 session_data.json 原子导入 SQLite KV，原文件备份不丢失。"""
        raw_text = json_path.read_text(encoding="utf-8")
        loaded_data = json.loads(raw_text)
        if not isinstance(loaded_data, dict):
            logger.warning(
                "[主动消息] 会话数据文件结构无效喵，根节点应为对象，将使用空数据启动喵。"
            )
            return {}

        now = time.time()
        rows: list[tuple[str, str, float]] = []
        digests: dict[str, bytes] = {}
        for session_id, payload in loaded_data.items():
            sid = str(session_id)
            serialized = _serialize_session_payload(payload)
            rows.append((sid, serialized, now))
            digests[sid] = _digest_payload(serialized)

        with self._conn_lock:
            conn = self._get_conn_locked(db_path)
            with conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO sessions(session_id, payload, updated_at) "
                    "VALUES (?, ?, ?)",
                    rows,
                )

        self._persisted_digests = digests
        self._db_initialized = True

        backup_path = json_path.with_name(f"{json_path.name}.migrated.bak")
        try:
            if not backup_path.exists():
                os.replace(json_path, backup_path)
            else:
                os.replace(
                    json_path,
                    json_path.with_name(f"{json_path.name}.migrated.{int(now)}.bak"),
                )
        except OSError as exc:
            logger.warning(
                f"[主动消息] 迁移完成后备份旧 session_data.json 失败喵（数据已安全入库）: {exc}"
            )
        logger.info(
            f"[主动消息] 已将 {len(rows)} 个历史会话从 {json_path.name} 无损迁移至 SQLite ({db_path.name}) 喵。"
        )
        return loaded_data

    def _load_sync(self) -> dict:
        db_path = self.session_db_file
        json_path = Path(self.session_data_file)

        if db_path.exists():
            try:
                with self._conn_lock:
                    conn = self._get_conn_locked(db_path)
                    rows = conn.execute(
                        "SELECT session_id, payload FROM sessions"
                    ).fetchall()
                if rows or not json_path.exists():
                    loaded: dict[str, Any] = {}
                    digests: dict[str, bytes] = {}
                    for sid, payload_text in rows:
                        try:
                            loaded[sid] = json.loads(payload_text)
                            digests[sid] = _digest_payload(payload_text)
                        except json.JSONDecodeError as exc:
                            logger.warning(
                                f"[主动消息] 跳过损坏的会话记录 {sid}: {exc}"
                            )
                    self._persisted_digests = digests
                    self._db_initialized = True
                    return loaded
            except sqlite3.Error as exc:
                with self._conn_lock:
                    self._close_conn_locked()
                logger.error(
                    f"[主动消息] 读取 SQLite 会话库失败喵: {exc}，尝试回退读取 JSON 喵。"
                )

        if json_path.exists():
            try:
                return self._migrate_legacy_json_sync(db_path, json_path)
            except (OSError, json.JSONDecodeError, sqlite3.Error) as exc:
                logger.error(
                    f"[主动消息] 加载/迁移会话数据失败喵: {exc}，将使用空数据启动喵。"
                )
                return {}

        return {}

    async def load(self) -> dict:
        """从 SQLite KV（或首次自动迁移旧 session_data.json）加载会话数据。"""
        return await asyncio.to_thread(self._load_sync)

    async def save(
        self,
        session_data: dict,
        *,
        dirty_sessions: Iterable[str] | None = None,
    ) -> bool:
        """将变更的会话增量原子保存到 SQLite KV，返回是否成功。

        所有 JSON 序列化、blake2b 摘要与 SQLite 写入均在工作线程内执行，
        避免大 session_data 在主事件循环上造成百毫秒级卡顿；复用的持久
        SQLite 连接仅在首次初始化时执行 WAL PRAGMA 与 DDL。
        """
        if not isinstance(session_data, dict):
            return False

        # 在事件循环上仅做极轻量的顶层引用快照（微秒级），不做 JSON 序列化。
        is_dirty_mode = dirty_sessions is not None
        if is_dirty_mode:
            target_keys = list(dict.fromkeys(str(k) for k in dirty_sessions))
            snapshot_items: list[tuple[str, Any]] = [
                (key, session_data.get(key, _MISSING)) for key in target_keys
            ]
            live_keys: set[str] | None = None
        else:
            keys = list(session_data.keys())
            snapshot_items = []
            live_keys = set()
            for key in keys:
                value = session_data.get(key, _MISSING)
                if value is _MISSING:
                    continue
                snapshot_items.append((str(key), value))
                live_keys.add(str(key))

        known_digests = dict(self._persisted_digests)
        db_path = self.session_db_file
        already_initialized = self._db_initialized

        def _serialize_batch(
            items: list[tuple[str, Any]],
        ) -> tuple[list[tuple[str, str, bytes]], list[str], list[str]]:
            upserts_local: list[tuple[str, str, bytes]] = []
            deletes_local: list[str] = []
            retry_keys_local: list[str] = []
            for key, value in items:
                if value is _MISSING:
                    if key in known_digests:
                        deletes_local.append(key)
                    continue
                try:
                    serialized = _serialize_session_payload(value)
                except RuntimeError:
                    # 主循环并发修改嵌套 dict/list 时退回主循环克隆后重试单条。
                    retry_keys_local.append(key)
                    continue
                digest = _digest_payload(serialized)
                if known_digests.get(key) != digest:
                    upserts_local.append((key, serialized, digest))
            if not is_dirty_mode and live_keys is not None:
                for stale_key in known_digests:
                    if stale_key not in live_keys:
                        deletes_local.append(stale_key)
            return upserts_local, deletes_local, retry_keys_local

        def _commit_sync(
            upserts_to_write: list[tuple[str, str, bytes]],
            deletes_to_write: list[str],
        ) -> None:
            now = time.time()
            with self._conn_lock:
                conn = self._get_conn_locked(db_path)
                try:
                    with conn:
                        if upserts_to_write:
                            conn.executemany(
                                "INSERT OR REPLACE INTO sessions(session_id, payload, updated_at) "
                                "VALUES (?, ?, ?)",
                                [
                                    (sid, payload, now)
                                    for sid, payload, _ in upserts_to_write
                                ],
                            )
                        if deletes_to_write:
                            conn.executemany(
                                "DELETE FROM sessions WHERE session_id = ?",
                                [(sid,) for sid in deletes_to_write],
                            )
                except sqlite3.Error:
                    self._close_conn_locked()
                    raise

        try:
            upserts, deletes, retry_keys = await asyncio.to_thread(
                _serialize_batch, snapshot_items
            )
            if retry_keys:
                cloned_items: list[tuple[str, Any]] = []
                for key in retry_keys:
                    val = session_data.get(key, _MISSING)
                    cloned_items.append(
                        (key, _MISSING if val is _MISSING else _clone_json_value(val))
                    )
                for key, cloned_val in cloned_items:
                    if cloned_val is _MISSING:
                        if key in known_digests:
                            deletes.append(key)
                        continue
                    serialized = await asyncio.to_thread(
                        _serialize_session_payload, cloned_val
                    )
                    digest = _digest_payload(serialized)
                    if known_digests.get(key) != digest:
                        upserts.append((key, serialized, digest))

            if (
                not upserts
                and not deletes
                and already_initialized
                and db_path.exists()
            ):
                return True

            await asyncio.to_thread(_commit_sync, upserts, deletes)
            for sid, _, digest in upserts:
                self._persisted_digests[sid] = digest
            for sid in deletes:
                self._persisted_digests.pop(sid, None)
            self._db_initialized = True
            return True
        except (OSError, sqlite3.Error) as exc:
            logger.error(f"[主动消息] 保存会话数据到 SQLite 失败喵: {exc}")
            return False

    def clear_cache(self) -> None:
        """卸载时清空内存摘要缓存并关闭持久 SQLite 连接。"""
        self._persisted_digests.clear()
        self._db_initialized = False
        self.close()

    # ------------------------------------------------------------------
    # 合并与规范化（保留旧逻辑以兼容历史数据）
    # ------------------------------------------------------------------
    @staticmethod
    def merge_session_info(base: dict, incoming: dict) -> dict:
        """合并两份会话数据，避免重复任务与计数错乱。

        不同字段采用不同合并策略。计数类字段取较大值，避免已发送次数被回退。
        时间类字段取较晚值，保证调度语义向前推进。
        间隔三元组以 last_scheduled_at 较晚的一方为准。
        """
        merged = base.copy()
        base_paused_at = (
            float(base.get("paused_at", 0) or 0)
            if isinstance(base.get("paused_at"), (int, float))
            else 0.0
        )
        incoming_paused_at = (
            float(incoming.get("paused_at", 0) or 0)
            if isinstance(incoming.get("paused_at"), (int, float))
            else 0.0
        )
        base_msg_ts = (
            float(base.get("last_message_time", 0) or 0)
            if isinstance(base.get("last_message_time"), (int, float))
            else 0.0
        )
        incoming_msg_ts = (
            float(incoming.get("last_message_time", 0) or 0)
            if isinstance(incoming.get("last_message_time"), (int, float))
            else 0.0
        )
        base_scheduled_at = base.get("last_scheduled_at")
        incoming_scheduled_at = incoming.get("last_scheduled_at")
        base_sched_ts = (
            float(base_scheduled_at)
            if isinstance(base_scheduled_at, (int, float))
            else 0.0
        )
        incoming_sched_ts = (
            float(incoming_scheduled_at)
            if isinstance(incoming_scheduled_at, (int, float))
            else 0.0
        )

        for key in [
            "self_id",
            "last_sender_id",
            "last_sender_name",
            "session_name",
            "last_message_time",
            "unanswered_count",
            "next_trigger_time",
            "last_scheduled_at",
            "last_schedule_min_interval_seconds",
            "last_schedule_max_interval_seconds",
            "last_schedule_random_interval_seconds",
            "last_schedule_intensity_score",
            "schedule_cancelled",
            "intensity",
            "rhythm",
            "conversation_state",
            "conversation_memory",
            "persona_state",
            "cooldown_until",
            "last_proactive_texts",
            "last_texting_beats",
            "continuity_streak",
            "last_continuity_mode",
            "persona_archetype",
            "last_holiday_mentioned_date",
            "last_reply_quality",
            "last_guard",
            "last_critic",
            "proactive_paused",
            "paused_at",
            "pause_reason",
            "paused_unanswered_count",
            "paused_threshold",
            "last_topic_judge",
            "topic_pool",
            "pacing",
            "proactive_formula_history",
        ]:
            if key not in incoming:
                continue
            if key not in merged:
                merged[key] = incoming[key]
                continue

            # 暂停状态只要任一侧存在就保持暂停，避免合并旧键时意外恢复。
            if key == "proactive_paused":
                merged[key] = bool(merged.get(key) or incoming.get(key))
                continue

            if key in {"paused_at"}:
                if isinstance(merged[key], (int, float)) and isinstance(
                    incoming[key], (int, float)
                ):
                    merged[key] = max(merged[key], incoming[key])
                continue

            if key == "pause_reason":
                if incoming.get(key) and (
                    not merged.get(key) or incoming_paused_at >= base_paused_at
                ):
                    merged[key] = incoming[key]
                continue

            if key in {"paused_unanswered_count", "paused_threshold"}:
                if isinstance(merged[key], (int, float)) and isinstance(
                    incoming[key], (int, float)
                ):
                    merged[key] = max(merged[key], incoming[key])
                continue

            if key == "schedule_cancelled":
                if incoming_sched_ts > base_sched_ts and not incoming.get(key):
                    merged[key] = False
                elif base_sched_ts > incoming_sched_ts and not merged.get(key):
                    merged[key] = False
                else:
                    merged[key] = bool(merged.get(key) or incoming.get(key))
                continue

            if key in {"last_sender_id", "last_sender_name"}:
                if incoming.get(key) and (
                    not merged.get(key) or incoming_msg_ts >= base_msg_ts
                ):
                    merged[key] = incoming[key]
                continue

            if key == "session_name":
                if incoming.get(key) and not merged.get(key):
                    merged[key] = incoming[key]
                continue

            if key == "last_topic_judge":
                base_at = (
                    merged[key].get("at", 0)
                    if isinstance(merged[key], dict)
                    else 0
                )
                incoming_at = (
                    incoming[key].get("at", 0)
                    if isinstance(incoming[key], dict)
                    else 0
                )
                if not isinstance(merged[key], dict) or incoming_at >= base_at:
                    merged[key] = incoming[key]
                continue

            # 未回复计数取较大值，防止计数被历史数据覆盖变小。
            if key == "unanswered_count":
                if isinstance(merged[key], (int, float)) and isinstance(
                    incoming[key], (int, float)
                ):
                    merged[key] = max(merged[key], incoming[key])
                continue

            # 时间字段取较晚者，确保调度时序单调向前。
            if key in {"last_message_time", "next_trigger_time", "last_scheduled_at"}:
                if isinstance(merged[key], (int, float)) and isinstance(
                    incoming[key], (int, float)
                ):
                    merged[key] = max(merged[key], incoming[key])
                continue

            # 强度状态以 last_user_ts 较晚的一方为准，避免合并旧键时丢失最新样本。
            if key == "intensity":
                base_intensity = merged.get("intensity")
                incoming_intensity = incoming.get("intensity")
                if not isinstance(base_intensity, dict):
                    merged["intensity"] = incoming_intensity
                    continue
                if not isinstance(incoming_intensity, dict):
                    continue
                base_ts = float(base_intensity.get("last_user_ts", 0) or 0)
                incoming_ts = float(incoming_intensity.get("last_user_ts", 0) or 0)
                if incoming_ts >= base_ts:
                    merged["intensity"] = incoming_intensity
                continue

            # 作息状态以最近更新时间较晚的一方为准。
            if key == "rhythm":
                base_rhythm = merged.get("rhythm")
                incoming_rhythm = incoming.get("rhythm")
                if not isinstance(base_rhythm, dict):
                    merged["rhythm"] = incoming_rhythm
                    continue
                if not isinstance(incoming_rhythm, dict):
                    continue
                if float(incoming_rhythm.get("last_update_ts", 0) or 0) >= float(
                    base_rhythm.get("last_update_ts", 0) or 0
                ):
                    merged["rhythm"] = incoming_rhythm
                continue

            # 关系状态取最近事件更晚的一方。
            if key == "conversation_state":
                base_state = merged.get("conversation_state")
                incoming_state = incoming.get("conversation_state")
                if not isinstance(base_state, dict):
                    merged["conversation_state"] = incoming_state
                    continue
                if not isinstance(incoming_state, dict):
                    continue
                base_ts = max(
                    float(base_state.get("last_user_at", 0) or 0),
                    float(base_state.get("last_proactive_at", 0) or 0),
                )
                incoming_ts = max(
                    float(incoming_state.get("last_user_at", 0) or 0),
                    float(incoming_state.get("last_proactive_at", 0) or 0),
                )
                if incoming_ts >= base_ts:
                    merged["conversation_state"] = incoming_state
                continue

            # 人格状态以 updated_at 较晚的一方为准。
            if key == "persona_state":
                base_persona = merged.get("persona_state")
                incoming_persona = incoming.get("persona_state")
                if not isinstance(base_persona, dict):
                    merged["persona_state"] = incoming_persona
                    continue
                if not isinstance(incoming_persona, dict):
                    continue
                if float(incoming_persona.get("updated_at", 0) or 0) >= float(
                    base_persona.get("updated_at", 0) or 0
                ):
                    merged["persona_state"] = incoming_persona
                continue

            # 短期工作记忆取最近更新时间更晚的一方。
            if key == "conversation_memory":
                base_memory = merged.get("conversation_memory")
                incoming_memory = incoming.get("conversation_memory")
                if not isinstance(base_memory, dict):
                    merged["conversation_memory"] = incoming_memory
                    continue
                if not isinstance(incoming_memory, dict):
                    continue
                if float(incoming_memory.get("last_updated", 0) or 0) >= float(
                    base_memory.get("last_updated", 0) or 0
                ):
                    merged["conversation_memory"] = incoming_memory
                continue

            # 负反馈冷却取更晚的截止时间，避免合并时被旧值缩短。
            if key == "cooldown_until":
                if not isinstance(merged[key], (int, float)):
                    merged[key] = incoming[key]
                elif isinstance(incoming[key], (int, float)):
                    merged[key] = max(merged[key], incoming[key])
                continue

            if key == "last_guard":
                base_guard = merged.get("last_guard")
                incoming_guard = incoming.get("last_guard")
                if not isinstance(base_guard, dict):
                    merged["last_guard"] = incoming_guard
                    continue
                if not isinstance(incoming_guard, dict):
                    continue
                if float(incoming_guard.get("at", 0) or 0) >= float(
                    base_guard.get("at", 0) or 0
                ):
                    merged["last_guard"] = incoming_guard
                continue

            if key == "last_critic":
                base_critic = merged.get("last_critic")
                incoming_critic = incoming.get("last_critic")
                if not isinstance(base_critic, dict):
                    merged["last_critic"] = incoming_critic
                    continue
                if not isinstance(incoming_critic, dict):
                    continue
                if float(incoming_critic.get("at", 0) or 0) >= float(
                    base_critic.get("at", 0) or 0
                ):
                    merged["last_critic"] = incoming_critic
                continue

            # 最近主动文本保留更长的一份，避免合并时丢失去重历史。
            if key == "last_proactive_texts":
                base_texts = merged.get("last_proactive_texts")
                incoming_texts = incoming.get("last_proactive_texts")
                if not isinstance(base_texts, list):
                    merged["last_proactive_texts"] = incoming_texts
                elif isinstance(incoming_texts, list) and len(incoming_texts) >= len(
                    base_texts
                ):
                    merged["last_proactive_texts"] = incoming_texts
                continue

            # 带时间戳的句式历史同样保留更长的一份。
            if key == "proactive_formula_history":
                base_history = merged.get("proactive_formula_history")
                incoming_history = incoming.get("proactive_formula_history")
                if not isinstance(base_history, list):
                    merged["proactive_formula_history"] = incoming_history
                elif isinstance(incoming_history, list) and len(
                    incoming_history
                ) >= len(base_history):
                    merged["proactive_formula_history"] = incoming_history
                continue

            # 话题池 / 节奏状态按 updated_at 取较新的一侧。
            if key in {"topic_pool", "pacing"}:
                base_state = merged.get(key)
                incoming_state = incoming.get(key)
                if not isinstance(base_state, dict):
                    merged[key] = incoming_state
                    continue
                if not isinstance(incoming_state, dict):
                    continue
                if float(incoming_state.get("updated_at", 0) or 0) >= float(
                    base_state.get("updated_at", 0) or 0
                ):
                    merged[key] = incoming_state
                continue

            if key == "last_reply_quality":
                if incoming.get(key) not in (None, "") and (
                    merged.get(key) in (None, "") or incoming_msg_ts >= base_msg_ts
                ):
                    merged[key] = incoming[key]
                continue

            # 间隔三元组与 last_scheduled_at 绑定，采用调度时间较晚的一方。
            if key in {
                "last_schedule_min_interval_seconds",
                "last_schedule_max_interval_seconds",
                "last_schedule_random_interval_seconds",
                "last_schedule_intensity_score",
            }:
                if isinstance(base_scheduled_at, (int, float)) and isinstance(
                    incoming_scheduled_at, (int, float)
                ):
                    if incoming_scheduled_at >= base_scheduled_at:
                        merged[key] = incoming[key]
                elif key not in merged or not merged.get(key):
                    merged[key] = incoming[key]
                continue

            if merged[key] is None:
                merged[key] = incoming[key]
        return merged
