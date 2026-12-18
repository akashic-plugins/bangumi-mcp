"""将本地放送提醒交给值班，兼容旧版 eventmail。

值班收到事件并返回编号后，插件即可确认本地事件。是否通知用户由值班决定。
旧版 ``eventmail`` 则由 ``wake`` 插件消费，需要等到投递终态再确认。

关键约束（已核实）：Wake 的 alert 阶段只把 ``Request.alert_ref``（三个标识）
放进上下文，**告警 payload 本身不渲染**；模型能看到的是
``active_context()`` 返回的 ``context_events``，其 payload 原样进提示词。
所以本桥对同一个 ``event_id`` 同时上报：

- ``Alert``：只当“到点了”的触发器，驱动 wake 启动 alert 流程；
- ``Context``：承载标题、集数、计划放送时刻等事实，供模型写正文。

本地 ``anime_updates.db`` 仍是插件自己的真相源；邮箱只负责投递。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

from ._host_contract import BoundAlertSource, BoundContextSource, WatchEvents

SOURCE_ID = "bangumi"

# 投递终态：见到这些状态就可以从本地 pending 队列确认掉。
TERMINAL_STATUSES = frozenset({"delivered", "skipped", "expired"})

# 上下文在告警后保留的窗口；到期后 active_context 自行忽略，无需手动清理。
CONTEXT_TTL = timedelta(hours=24)


class _EventStore(Protocol):
    def fetch_pending(self, offset: int, limit: int) -> list[dict[str, object]]: ...

    def fetch_recent_pending(
        self, now: datetime, limit: int
    ) -> list[dict[str, object]]: ...

    def acknowledge(self, event_ids: list[str], now: datetime) -> int: ...


@dataclass
class WatchAlertBridge:
    """用稳定的章节事件 ID 投递。若回执或本地确认失败，下一轮用相同 key 重交。"""

    store: _EventStore
    events: WatchEvents
    batch_size: int = 50

    async def tick(self, now: datetime) -> dict[str, int]:
        acknowledged = 0
        pending = self.store.fetch_recent_pending(now, self.batch_size)
        for payload in _pending(pending):
            event_id = _event_id(payload)
            title = payload.get("title", "")
            text = payload.get("content", "")
            if not isinstance(title, str) or not isinstance(text, str) or not (
                title.strip() or text.strip()
            ):
                raise RuntimeError("放送事件标题或正文无效")
            receipt = await self.events.emit(
                SOURCE_ID, title=title, text=text, key=event_id, at=now
            )
            if not isinstance(receipt, str) or not receipt.strip():
                raise RuntimeError("值班未返回事件编号")
            _acknowledge(self.store, event_id, now)
            acknowledged += 1
        return {"reported": acknowledged, "acknowledged": acknowledged}


@dataclass
class AlertBinding:
    """一次绑定：告警触发器与上下文材料指向同一个来源与事件。"""

    alerts: BoundAlertSource
    contexts: BoundContextSource
    source_id: str = SOURCE_ID

    async def report(
        self,
        payload: Mapping[str, object],
        *,
        now: datetime,
        expires_at: datetime | None = None,
    ) -> None:
        """对同一个 event_id 先上报 Context（承载事实），再上报 Alert（触发器）。"""

        event_id = _event_id(payload)
        context = _context_payload(payload)
        _ = await self.contexts.report(
            event_id=event_id,
            payload=context,
            observed_at=now,
            expires_at=now + CONTEXT_TTL,
        )
        _ = await self.alerts.report(
            event_id=event_id,
            payload=context,
            observed_at=now,
            expires_at=expires_at,
        )

    async def is_terminal(self, payload: Mapping[str, object]) -> bool:
        status = await self.alerts.status(event_id=_event_id(payload))
        return status in TERMINAL_STATUSES

    def close(self) -> None:
        """释放两个 source_id 的所有权；不调用会让下一次装载报「已有 owner」。"""

        self.alerts.close()
        self.contexts.close()


@dataclass
class BangumiAlertBridge:
    """把本地 pending 事件同步进 eventmail，并确认已投递的事件。"""

    store: _EventStore
    binding: AlertBinding
    batch_size: int = 50
    _reported: set[str] = field(default_factory=set, repr=False)

    async def tick(self, now: datetime) -> dict[str, int]:
        """上报尚未上报的事件，确认已到终态的事件。"""

        pending = _pending(self.store.fetch_pending(0, self.batch_size))
        reported = 0
        acknowledged = 0
        for payload in pending:
            event_id = _event_id(payload)
            if await self.binding.is_terminal(payload):
                _acknowledge(self.store, event_id, now)
                self._reported.discard(event_id)
                acknowledged += 1
                continue
            if event_id in self._reported:
                continue
            await self.binding.report(payload, now=now)
            self._reported.add(event_id)
            reported += 1
        return {"reported": reported, "acknowledged": acknowledged}


def _acknowledge(store: _EventStore, event_id: str, now: datetime) -> None:
    count = store.acknowledge([event_id], now)
    if count != 1:
        raise RuntimeError(f"放送事件确认失败: {event_id}")


def _pending(rows: object) -> Sequence[Mapping[str, object]]:
    if not isinstance(rows, list):
        raise TypeError("放送事件库返回了非列表快照")
    for row in rows:
        if not isinstance(row, Mapping):
            raise TypeError("放送事件不是对象")
    return rows


def _event_id(payload: Mapping[str, object]) -> str:
    value = payload.get("event_id")
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError("放送事件缺少 event_id")
    return value.strip()


def _context_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """只保留可渲染给模型的事实字段，并补上稳定的来源身份。"""

    context: dict[str, object] = {"source_name": "Bangumi × AniList"}
    for key in (
        "event_id",
        "kind",
        "source_type",
        "title",
        "content",
        "severity",
        "scheduled_at",
    ):
        value = payload.get(key)
        if value is not None:
            context[key] = value
    return context


__all__ = [
    "CONTEXT_TTL",
    "SOURCE_ID",
    "TERMINAL_STATUSES",
    "AlertBinding",
    "BangumiAlertBridge",
    "WatchAlertBridge",
]
