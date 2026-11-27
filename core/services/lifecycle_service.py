"""插件生命周期服务。

由旧 core/plugin_lifecycle.py 等价搬迁而来。
"""

from __future__ import annotations

import asyncio
import ctypes
import gc
import sys
import time
import traceback
import zoneinfo
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from astrbot.api import logger

from ..adapters.astrbot_platform import iter_active_platform_instances


def _try_malloc_trim() -> None:
    """Best-effort glibc malloc_trim(0) on Linux to return freed heap arenas."""
    if not sys.platform.startswith("linux"):
        return
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim(0)
    except Exception:
        pass


class LifecycleService:
    """插件初始化与终止清理服务。"""

    # 平台适配器就绪的最长等待时间与轮询间隔（秒）。
    STARTUP_PLATFORM_WAIT_TIMEOUT = 60.0
    STARTUP_PLATFORM_POLL_INTERVAL = 1.0
    ATTACHMENT_CLEANUP_INITIAL_DELAY = 60.0
    ATTACHMENT_CLEANUP_INTERVAL = 6 * 3600.0

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    async def initialize(self) -> None:
        """插件的异步初始化函数。

        流程：初始化锁与状态 -> 加载数据 -> 解析时区 -> 启动遥测与调度器 ->
        依赖平台的恢复流程（平台未就绪时推迟）-> 启动通知中心与 Web 端。
        """
        plugin = self.plugin
        # 复位容器的生命周期状态与并发锁。
        plugin._terminating = False
        plugin._startup_finalized = False
        plugin._startup_lock = asyncio.Lock()
        plugin._startup_task = None

        plugin.data_lock = asyncio.Lock()

        override_mgr = getattr(plugin, "session_override_manager", None)
        set_normalizer = getattr(override_mgr, "set_normalizer", None)
        if callable(set_normalizer):
            set_normalizer(plugin.session_service.normalize_session_id)

        try:
            await plugin.config_service.validate_config()
        except Exception as e:
            logger.warning(
                f"[主动消息] 配置验证发现问题喵: {e}，将继续使用默认设置喵。"
            )

        # 加载持久化的会话数据。
        async with plugin.data_lock:
            await plugin.storage_service.load_data()
        logger.info("[主动消息] 已成功从文件加载会话数据喵。")

        # 注册 AstrBot 原生插件页面后端 API（旧版 AstrBot 自动跳过）。
        page_api = getattr(plugin, "page_api", None)
        if page_api is not None:
            try:
                page_api.register()
            except Exception as e:
                logger.warning(f"[主动消息] 注册插件页面 API 失败喵: {e}")

        # 检查当前 bot 配置的 plugin_set 是否包含本插件。AstrBot 只会把
        # AdapterMessageEvent 分发给白名单内插件，但 OnAstrBotLoadedEvent
        # 不受限制，因此漏选时插件看似“运行中”，私聊消息监听器却完全不执行。
        plugin.plugin_set_warning = self.detect_plugin_set_warning()
        if plugin.plugin_set_warning:
            logger.warning(f"[主动消息] {plugin.plugin_set_warning}")

        # 解析时区；无效配置回退为服务器系统时区（None）。
        try:
            plugin.timezone = zoneinfo.ZoneInfo(
                plugin.context.get_config().get("timezone")
            )
        except (zoneinfo.ZoneInfoNotFoundError, TypeError, KeyError, ValueError) as e:
            logger.warning(
                f"[主动消息] 时区配置无效或未配置喵 ({e})，将使用服务器系统时区作为备用喵。"
            )
            plugin.timezone = None

        # 遥测启用时安装全局异常处理器与心跳任务。
        if plugin.telemetry and plugin.telemetry.enabled:
            loop = asyncio.get_running_loop()
            plugin._original_exception_handler = loop.get_exception_handler()
            loop.set_exception_handler(plugin._handle_asyncio_exception)
            plugin._exception_handler_installed = True
            plugin._start_time = time.monotonic()
            plugin._track_task(
                asyncio.create_task(plugin._deferred_startup_telemetry())
            )
            plugin._heartbeat_task = asyncio.create_task(plugin._heartbeat_loop())
            logger.debug("[主动消息] 已启动遥测心跳任务喵。")

        plugin.scheduler = AsyncIOScheduler(timezone=plugin.timezone)
        plugin.scheduler.start()

        # 平台就绪则立即恢复定时任务，否则推迟到 AstrBot 加载完成。
        if self.are_platforms_available():
            logger.debug("[主动消息] 平台适配器已就绪，立即恢复定时任务喵。")
            try:
                await self.finalize_startup()
            except Exception:
                logger.error(
                    f"[主动消息] 立即恢复定时任务失败喵，将转为延迟重试喵:\n"
                    f"{traceback.format_exc()}"
                )
                plugin._startup_task = asyncio.create_task(
                    self.wait_for_platforms_then_finalize()
                )
        else:
            logger.info(
                "[主动消息] 平台适配器尚未加载，定时任务恢复将推迟至 AstrBot 加载完成后执行喵。"
            )
            plugin._startup_task = asyncio.create_task(
                self.wait_for_platforms_then_finalize()
            )

        try:
            if plugin.notification_center:
                await plugin.notification_center.start()
        except Exception as e:
            logger.error(f"[主动消息] 通知系统启动失败喵: {e}")
            if plugin.telemetry and plugin.telemetry.enabled:
                plugin._track_task(
                    asyncio.create_task(
                        plugin.telemetry.track_error(
                            e,
                            module="core.plugin_lifecycle.initialize.notification_center",
                        )
                    )
                )

        try:
            web_admin_enabled = bool(
                (plugin.config.get("web_admin") or {}).get("enabled", False)
            )
            if web_admin_enabled and not getattr(plugin, "web_admin_server", None):
                from ..console.runtime_server import WebConsoleServer

                plugin.web_admin_server = WebConsoleServer(plugin)
            if plugin.web_admin_server:
                await plugin.web_admin_server.start()
        except Exception as e:
            logger.error(f"[主动消息] Web 管理端启动失败喵: {e}")
            if plugin.telemetry and plugin.telemetry.enabled:
                plugin._track_task(
                    asyncio.create_task(
                        plugin.telemetry.track_error(
                            e,
                            module="core.plugin_lifecycle.initialize.web_admin_server",
                        )
                    )
                )

        # 延迟并周期性执行 attachments/ 保留清理（不阻塞启动期）
        plugin._attachment_cleanup_task = asyncio.create_task(
            self._attachment_cleanup_loop()
        )

        # 提前探测外部长期记忆插件，便于管理端状态页展示是否已连接。
        memory_bridge = getattr(plugin, "memory_bridge", None)
        if memory_bridge is not None:
            try:
                await memory_bridge.is_available()
            except Exception as e:
                logger.debug(f"[主动消息] 探测长期记忆插件失败喵: {e}")

    def detect_plugin_set_warning(self) -> str:
        """检测 bot 级 plugin_set 是否漏选本插件。"""
        plugin = self.plugin
        try:
            astrbot_config = plugin.context.get_config()
            plugin_set = astrbot_config.get("plugin_set", ["*"])
        except Exception:
            return ""

        if not isinstance(plugin_set, list) or "*" in plugin_set:
            return ""
        plugin_name = "astrbot_plugin_proactive_chat"
        if plugin_name in {str(item) for item in plugin_set}:
            return ""

        return (
            "当前 bot 配置的 plugin_set 未包含 astrbot_plugin_proactive_chat，"
            "AstrBot 会过滤本插件的私聊消息监听器：插件仍能启动并发送主动消息，"
            "但用户的回复不会被记录。请到 AstrBot 管理面板的 bot 配置中勾选本插件后重载。"
        )

    def are_platforms_available(self) -> bool:
        """判断是否已有可用的 IM 平台适配器实例。"""
        try:
            insts = iter_active_platform_instances(self.plugin.context.platform_manager)
        except Exception:
            return False
        return bool(insts)

    async def finalize_startup(self, *, allow_retry: bool = False) -> None:
        """在平台适配器就绪后完成依赖平台的启动流程。

        使用双重检查加锁，保证初始化的重活只执行一次；
        allow_retry 为 True（超时兜底）时仅在当前确实无可用平台时允许后续
        平台就绪后重试一次，避免同一状态下重复初始化。
        """
        plugin = self.plugin
        if plugin._startup_finalized or getattr(plugin, "_terminating", False):
            return

        async with plugin._startup_lock:
            if plugin._startup_finalized or getattr(plugin, "_terminating", False):
                return

            platforms_ready = self.are_platforms_available()
            if (
                allow_retry
                and not platforms_ready
                and getattr(plugin, "_startup_attempted_without_platforms", False)
            ):
                return
            if (
                not platforms_ready
                and getattr(plugin, "_startup_attempted_without_platforms", False)
            ):
                return

            # 先规范化历史会话键，再恢复消息时间与调度任务。
            async with plugin.data_lock:
                if plugin.storage_service.normalize_session_data():
                    await plugin.storage_service.save_data()
                self.restore_last_message_times()

            if getattr(plugin, "_terminating", False):
                return

            await plugin.scheduler_service.init_jobs_from_data()
            logger.info("[主动消息] 调度器已初始化喵。")

            if getattr(plugin, "_terminating", False):
                return

            await plugin.scheduler_service.setup_auto_triggers_for_enabled_sessions()
            logger.info("[主动消息] 自动主动消息触发器初始化完成喵。")

            if platforms_ready or not allow_retry:
                plugin._startup_finalized = True
            else:
                plugin._startup_attempted_without_platforms = True

    def restore_last_message_times(self) -> None:
        """从持久化数据恢复近期会话消息时间（用于自动触发与重启衔接）。"""
        plugin = self.plugin
        restored_count = 0
        for session_id, session_info in list(plugin.session_data.items()):
            if not isinstance(session_info, dict):
                continue
            last_time = session_info.get("last_message_time")
            if not isinstance(last_time, (int, float)) or last_time <= 0:
                continue

            # 保留启动后以及启动前近期（默认 1 小时或会话配置的自动触发窗口）内的消息时间，
            # 防止重启/重载前刚刚聊过天的用户被误判为“一直未发言”。
            recent_window = 3600.0
            try:
                cfg = plugin.config_service.get_session_config(session_id) or {}
                auto_minutes = int(
                    (cfg.get("auto_trigger_settings") or {}).get(
                        "auto_trigger_after_minutes", 5
                    )
                    or 5
                )
                recent_window = max(recent_window, auto_minutes * 60.0)
            except Exception:
                pass

            if last_time < (plugin.plugin_start_time - recent_window):
                logger.debug(
                    f"[主动消息] 忽略过早的历史消息时间用于自动主动消息任务喵: "
                    f"{plugin.session_service.get_session_log_str(session_id)} -> {last_time}"
                )
                continue

            normalized_session_id = plugin.session_service.normalize_session_id(
                session_id
            )
            plugin.last_message_times[normalized_session_id] = float(last_time)
            restored_count += 1
            logger.debug(
                f"[主动消息] 已恢复 {plugin.session_service.get_session_log_str(session_id)} "
                f"的近期消息时间喵 -> {last_time}"
            )

        if restored_count > 0:
            logger.info(
                f"[主动消息] 已从持久化数据恢复 {restored_count} 个会话的近期消息时间喵。"
            )

    async def on_astrbot_loaded(self) -> None:
        """AstrBot 加载完成回调：平台已加载，恢复持久化定时任务。"""

        try:
            warning = self.detect_plugin_set_warning()
            self.plugin.plugin_set_warning = warning
            if warning:
                logger.warning(f"[主动消息] {warning}")
            await self.finalize_startup()
        except Exception:
            logger.error(
                f"[主动消息] AstrBot 加载完成钩子处理失败喵:\n{traceback.format_exc()}"
            )

    async def wait_for_platforms_then_finalize(self) -> None:
        """兜底等待平台加载后再完成任务恢复。

        超时后按当前可用平台尽力恢复（allow_retry），避免永久卡在等待态。
        """
        deadline = time.monotonic() + self.STARTUP_PLATFORM_WAIT_TIMEOUT
        try:
            while not self.are_platforms_available():
                if time.monotonic() >= deadline:
                    logger.warning(
                        "[主动消息] 等待平台适配器加载超时喵，将按当前可用平台尝试恢复定时任务喵。"
                    )
                    await self.finalize_startup(allow_retry=True)
                    return
                await asyncio.sleep(self.STARTUP_PLATFORM_POLL_INTERVAL)
            await self.finalize_startup()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error(
                f"[主动消息] 延迟恢复定时任务失败喵:\n{traceback.format_exc()}"
            )

    async def _attachment_cleanup_loop(self) -> None:
        """延迟启动并周期性清理 data_dir/attachments/ 过期或超额文件。"""
        plugin = self.plugin
        try:
            await asyncio.sleep(self.ATTACHMENT_CLEANUP_INITIAL_DELAY)
            while not getattr(plugin, "_terminating", False):
                storage = getattr(plugin, "storage_service", None)
                cleanup = getattr(storage, "cleanup_attachments", None)
                if callable(cleanup):
                    try:
                        await cleanup()
                    except Exception as exc:
                        logger.warning(f"[主动消息] 附件保留清理异常喵: {exc}")
                await asyncio.sleep(self.ATTACHMENT_CLEANUP_INTERVAL)
        except asyncio.CancelledError:
            raise

    async def terminate(self) -> None:
        """插件被卸载或停用时调用的清理函数。

        顺序：置终止标记 -> 取消启动与清理任务 -> 关闭调度器 -> 取消各类计时器 ->
        上报遥测与保存数据 -> 卸载异常处理器 -> 停止 Web 端与通知中心 -> 清空内存状态。
        """
        plugin = self.plugin
        logger.info("[主动消息] 收到插件终止指令，开始清理资源喵。")

        # 先置位终止标记，后续流程据此提前退出。
        plugin._terminating = True

        # 移除注册到 AstrBot 的页面 API，避免旧实例路由残留。
        page_api = getattr(plugin, "page_api", None)
        unregister = getattr(page_api, "unregister", None)
        if callable(unregister):
            try:
                unregister()
            except Exception as e:
                logger.warning(f"[主动消息] 移除插件页面 API 失败喵: {e}")

        startup_task = getattr(plugin, "_startup_task", None)
        plugin._startup_task = None
        if startup_task and not startup_task.done():
            startup_task.cancel()

        attach_task = getattr(plugin, "_attachment_cleanup_task", None)
        plugin._attachment_cleanup_task = None
        if attach_task and not attach_task.done():
            attach_task.cancel()

        # 关闭 APScheduler 并清理其注册的任务。
        if getattr(plugin, "scheduler", None) and plugin.scheduler.running:
            try:
                jobs = plugin.scheduler.get_jobs()
                plugin.scheduler.remove_all_jobs()
                logger.info(f"[主动消息] 已清理 {len(jobs)} 个调度器任务喵。")
                plugin.scheduler.shutdown(wait=False)
                logger.info("[主动消息] 调度器已关闭喵。")
            except Exception as e:
                logger.error(f"[主动消息] 关闭调度器时出错喵: {e}")

        # 取消所有私聊自动触发计时器。
        auto_trigger_count = len(plugin.auto_trigger_timers)
        for session_id, timer in list(plugin.auto_trigger_timers.items()):
            try:
                timer.cancel()
            except Exception as e:
                logger.warning(f"[主动消息] 取消自动触发计时器时出错喵: {e}")
        plugin.auto_trigger_timers.clear()
        logger.info(f"[主动消息] 已取消 {auto_trigger_count} 个自动触发计时器喵。")

        # 按下述顺序收尾：等待启动任务 -> 遥测 -> 保存数据 -> 停止外部组件。
        try:
            if startup_task:
                try:
                    await startup_task
                except asyncio.CancelledError:
                    pass

            if attach_task:
                try:
                    await attach_task
                except asyncio.CancelledError:
                    pass

            cancel_page_tasks = getattr(page_api, "cancel_fallback_tasks", None)
            if callable(cancel_page_tasks):
                await cancel_page_tasks()

            if plugin._heartbeat_task:
                plugin._heartbeat_task.cancel()
                try:
                    await plugin._heartbeat_task
                except asyncio.CancelledError:
                    pass
                plugin._heartbeat_task = None

            if plugin.telemetry and plugin.telemetry.enabled and plugin._start_time > 0:
                runtime_seconds = time.monotonic() - plugin._start_time
                try:
                    await plugin.telemetry.track_shutdown(
                        exit_code=0, runtime_seconds=runtime_seconds
                    )
                except Exception as e:
                    logger.debug(f"[主动消息] shutdown 遥测上报失败喵: {e}")

            # 无论遥测是否启用，都必须清理并等待通过 _track_task 登记的后台任务
            # （含手动触发、自动触发回调等），防止卸载/重载后游离任务继续修改状态。
            cleanup_tasks = getattr(plugin, "_cleanup_telemetry_tasks", None)
            if callable(cleanup_tasks):
                await cleanup_tasks()

            if plugin.web_admin_server:
                try:
                    await plugin.web_admin_server.stop()
                except Exception as e:
                    logger.warning(f"[主动消息] 停止 Web 管理端时出错喵: {e}")

            if plugin.notification_center:
                try:
                    await plugin.notification_center.stop()
                except Exception as e:
                    logger.warning(f"[主动消息] 停止通知系统时出错喵: {e}")

            if plugin._exception_handler_installed:
                loop = asyncio.get_running_loop()
                loop.set_exception_handler(plugin._original_exception_handler)
                plugin._original_exception_handler = None
                plugin._exception_handler_installed = False

            if plugin.data_lock:
                try:
                    async with plugin.data_lock:
                        # 卸载/重载前必须跳过防抖立即落盘，否则内存中的
                        # 最新会话状态会随插件实例一起丢失。
                        await plugin.storage_service.save_data(immediate=True)
                    logger.info("[主动消息] 会话数据已保存喵。")
                except Exception as e:
                    logger.error(f"[主动消息] 保存数据时出错喵: {e}")
        except Exception as e:
            logger.error(f"[主动消息] 生命周期终止阶段发生异常喵: {e}")
            if plugin.telemetry and plugin.telemetry.enabled:
                try:
                    await plugin.telemetry.track_error(
                        e, module="core.plugin_lifecycle.terminate"
                    )
                except Exception:
                    pass
        finally:
            if plugin.notification_center:
                close_notif = getattr(plugin.notification_center, "close", None)
                if callable(close_notif):
                    try:
                        await close_notif()
                    except Exception as e:
                        logger.debug(f"[主动消息] 通知中心 HTTP 会话关闭失败喵: {e}")

            if plugin.telemetry:
                try:
                    await plugin.telemetry.close()
                except Exception as e:
                    logger.debug(f"[主动消息] 遥测会话关闭失败喵: {e}")

            # 释放内存中的会话大字典与辅助状态，便于 GC 与 Linux malloc_trim 回收 RSS。
            storage = getattr(plugin, "storage_service", None)
            clear_storage = getattr(storage, "clear_cache", None)
            if callable(clear_storage):
                clear_storage()
            for attr in (
                "session_data",
                "last_message_times",
                "first_message_logged",
                "manual_trigger_sessions",
                "active_trigger_sessions",
            ):
                container = getattr(plugin, attr, None)
                if hasattr(container, "clear"):
                    container.clear()
            gc.collect()
            _try_malloc_trim()

            logger.info("[主动消息] 主动消息插件已终止喵。")
