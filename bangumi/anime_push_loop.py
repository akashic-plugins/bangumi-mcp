"""放送提醒的后台刷新循环。

在 ``RUNTIME_STARTED`` 启动、``RUNTIME_STOPPING`` 收束，用宿主
``timers.v1`` 做一次性等待。到期事件先写入本地库，再由可选告警桥同步。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Protocol

from ._host_contract import PluginContext, TimerHandle
from .anime_updates import DUE_INTERVAL_SECONDS, AnimeUpdateCoordinator

KINDS = ("catalog", "schedule", "due")
logger = logging.getLogger(__name__)


class PluginTimersPort(Protocol):
    """宿主 ``timers.v1`` 的窄读取面。"""

    def schedule(self, deadline: datetime) -> TimerHandle: ...


@dataclass
class AnimeUpdateLoop:
    """用宿主 timer 驱动协调器的三轮询循环。"""

    coordinator: AnimeUpdateCoordinator
    timers: PluginTimersPort | None = None
    # 在 due 后同步本地 pending，远程复核长时间退避时仍每分钟同步。
    alert_sync: Callable[[], Awaitable[object]] | None = field(default=None, repr=False)
    _task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _handle: TimerHandle | None = field(default=None, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)

    async def start(self, ctx: PluginContext | None = None) -> None:
        """宿主管理刷新任务的启动、异常报告和卸载，独立运行时由 stop 收束。"""

        if self._closed:
            raise RuntimeError("放送刷新循环已关闭")
        if self._task is not None:
            return
        if ctx is None:
            self._task = asyncio.create_task(self._run())
        else:
            self._task = await ctx.spawn(self._run(), name="bangumi-anime-updates")

    async def stop(self) -> None:
        """取消定时等待并等待刷新任务退出。"""

        self._closed = True
        handle = self._handle
        task = self._task
        self._handle = None
        self._task = None
        if handle is not None:
            await handle.cancel()
        if task is not None and task is not asyncio.current_task():
            if handle is None:
                # 正在刷新时通知工作线程在下一次 HTTP 请求之前停止。
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        deadlines = {
            kind: loop.time() + self.coordinator.next_poll_delay(kind)
            for kind in KINDS
        }
        if self.alert_sync is not None:
            deadlines["alerts"] = loop.time() + DUE_INTERVAL_SECONDS
        while not self._closed:
            kind = min(deadlines, key=lambda item: deadlines[item])
            delay = deadlines[kind] - loop.time()
            if delay > 0:
                await self._wait(delay)
                continue
            # 两个期限都已到时只同步一次，先让 due 生成本轮的新事件。
            if kind == "alerts" and deadlines["due"] <= loop.time():
                kind = "due"
            if kind != "alerts":
                delay = await self.coordinator.run_step(kind)
                deadlines[kind] = loop.time() + delay
            if kind in {"due", "alerts"} and self.alert_sync is not None:
                try:
                    await self.alert_sync()
                except Exception as error:  # noqa: BLE001 - 下一轮重试未确认事件
                    logger.warning(
                        "[anime_push.alert] 告警同步失败 error=%s", type(error).__name__
                    )
                deadlines["alerts"] = loop.time() + DUE_INTERVAL_SECONDS

    async def _wait(self, delay: float) -> None:
        if self.timers is None:
            raise RuntimeError("放送刷新循环缺少 timers.v1")
        deadline = datetime.now(timezone.utc) + timedelta(seconds=delay)
        handle = self.timers.schedule(deadline)
        self._handle = handle
        try:
            _ = await handle.result()
        finally:
            try:
                await handle.cleanup()
            finally:
                self._handle = None


__all__ = ["AnimeUpdateLoop", "PluginTimersPort"]
