from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

import pytest
from bangumi_test_plugin import plugin
from bangumi_test_plugin.bangumi._host_contract import (
    CREDENTIALS,
    INSTALLED_ASSETS,
    TIMERS,
    TOOLS,
    CredentialRef,
)
from bangumi_test_plugin.bangumi.anime_push_loop import AnimeUpdateLoop
from bangumi_test_plugin.bangumi.anime_updates import (
    AnimeUpdateCoordinator,
    AnimeUpdateStore,
)
from bangumi_test_plugin.bangumi.settings import AnimePushSettings
from bangumi_test_plugin.bangumi.transport import cancellation

from tests.test_anime_updates import FakeAniList
from tests.test_apply_registration import (
    _CONFIG,
    _AssetServiceRecorder,
    _CredentialServiceRecorder,
    _FakeContext,
    _ToolServiceRecorder,
)
from tests.test_client import FakeResponse, FakeSession, client


def _record_sync(syncs: list[int]) -> Callable[[], Awaitable[None]]:
    """返回一个 async 回调：v2 告警桥是 async，循环必须 await 它而不是丢进线程池。"""

    async def sync() -> None:
        syncs.append(1)

    return sync


class _BlockingTimerHandle:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._future: asyncio.Future[None] = loop.create_future()
        self.cancelled = False
        self.cleaned = False

    async def result(self) -> object:
        await self._future
        return object()

    async def cancel(self) -> object:
        self.cancelled = True
        if not self._future.done():
            self._future.cancel()
        return object()

    async def cleanup(self) -> None:
        self.cleaned = True


class _BlockingTimers:
    def __init__(self) -> None:
        self.handles: list[_BlockingTimerHandle] = []

    def schedule(self, deadline: object) -> _BlockingTimerHandle:
        del deadline
        handle = _BlockingTimerHandle(asyncio.get_running_loop())
        self.handles.append(handle)
        return handle


def _stub_api(path: str) -> object:
    if path == "/v0/me":
        return {"username": "tester"}
    return {"total": 0, "limit": 50, "offset": 0, "data": []}


class _FakeCoordinator:
    def __init__(self, delays: Mapping[str, float] | None = None) -> None:
        self._delays = dict(delays or {})
        self.calls: list[str] = []

    def next_poll_delay(self, kind: str) -> float:
        return self._delays.get(kind, 0.0)

    async def run_step(self, kind: str) -> float:
        self.calls.append(kind)
        return 60.0


def test_loop_runs_alert_sync_after_each_due_step() -> None:
    coordinator = _FakeCoordinator({"catalog": 3600.0, "schedule": 3600.0, "due": 0.0})
    syncs: list[int] = []
    loop = AnimeUpdateLoop(
        coordinator=coordinator,  # type: ignore[arg-type]
        timers=_BlockingTimers(),  # type: ignore[arg-type]
        alert_sync=_record_sync(syncs),
    )

    async def exercise() -> None:
        await loop.start()
        for _ in range(50):
            await asyncio.sleep(0)
            if syncs:
                break
        await loop.stop()

    asyncio.run(exercise())

    assert coordinator.calls == ["due"]
    assert syncs == [1], "due 轮询后必须同步一次告警邮箱"


@pytest.mark.parametrize("initial_due_delay", [0.0, 86_400.0])
def test_local_alert_sync_continues_during_due_backoff(
    initial_due_delay: float, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BackoffCoordinator(_FakeCoordinator):
        async def run_step(self, kind: str) -> float:
            self.calls.append(kind)
            return 86_400.0

    coordinator = BackoffCoordinator(
        {"catalog": 3600.0, "schedule": 3600.0, "due": initial_due_delay}
    )
    timers = _BlockingTimers()
    syncs: list[int] = []
    loop = AnimeUpdateLoop(
        coordinator=coordinator,  # type: ignore[arg-type]
        timers=timers,  # type: ignore[arg-type]
        alert_sync=_record_sync(syncs),
    )

    async def exercise() -> None:
        event_loop = asyncio.get_running_loop()
        now = event_loop.time()
        with monkeypatch.context() as patch:
            patch.setattr(event_loop, "time", lambda: now)
            await loop.start()
            try:
                await asyncio.sleep(0)
                initial = 1 if initial_due_delay == 0 else 0
                assert len(syncs) == initial
                for minute in (1, 2):
                    assert len(timers.handles) == minute
                    now += 60
                    timers.handles[-1]._future.set_result(None)
                    await asyncio.sleep(0)
                    assert len(syncs) == initial + minute
            finally:
                await loop.stop()

    asyncio.run(exercise())
    assert coordinator.calls == (["due"] if initial_due_delay == 0 else [])
    assert all(handle.cleaned for handle in timers.handles)


def test_alert_sync_error_does_not_kill_refresh_loop(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class TwoDueSteps(_FakeCoordinator):
        async def run_step(self, kind: str) -> float:
            self.calls.append(kind)
            return 0.0 if len(self.calls) == 1 else 60.0

    coordinator = TwoDueSteps({"catalog": 3600.0, "schedule": 3600.0})
    attempts = 0

    async def exercise() -> None:
        synced = asyncio.Event()

        async def sync() -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("private error details")
            synced.set()

        loop = AnimeUpdateLoop(
            coordinator=coordinator,  # type: ignore[arg-type]
            timers=_BlockingTimers(),  # type: ignore[arg-type]
            alert_sync=sync,
        )
        await loop.start()
        try:
            await asyncio.wait_for(synced.wait(), timeout=2)
        finally:
            await loop.stop()

    asyncio.run(exercise())
    assert coordinator.calls == ["due", "due"]
    assert "RuntimeError" in caplog.text
    assert "private error details" not in caplog.text


def test_stop_waits_for_current_request_and_skips_next_request(tmp_path: Path) -> None:
    store = AnimeUpdateStore(tmp_path / "anime_updates.db")
    stopped: list[bool] = []

    async def exercise() -> None:
        started = asyncio.Event()
        event_loop = asyncio.get_running_loop()

        class BlockingSession(FakeSession):
            def request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
                signal = cancellation.get()
                event_loop.call_soon_threadsafe(started.set)
                stopped.append(signal is not None and signal.wait(timeout=2))
                return super().request(method, url, **kwargs)

        session = BlockingSession(FakeResponse(200, {"username": "tester"}))
        coordinator = AnimeUpdateCoordinator(
            store, client(session), FakeAniList(), AnimePushSettings(enabled=True)
        )
        loop = AnimeUpdateLoop(coordinator=coordinator)
        await loop.start()
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
        finally:
            await loop.stop()
        assert stopped == [True]
        assert len(session.calls) == 1
        assert store.poll_next_run_at("catalog") == 0
        assert cancellation.get() is None

    asyncio.run(exercise())


def test_loop_skips_alert_sync_without_bridge() -> None:
    coordinator = _FakeCoordinator({"catalog": 3600.0, "schedule": 3600.0, "due": 0.0})
    loop = AnimeUpdateLoop(
        coordinator=coordinator,  # type: ignore[arg-type]
        timers=_BlockingTimers(),  # type: ignore[arg-type]
    )

    async def exercise() -> None:
        await loop.start()
        for _ in range(30):
            await asyncio.sleep(0)
        await loop.stop()

    asyncio.run(exercise())

    assert coordinator.calls == ["due"]


def test_loop_runs_steps_and_schedules_timer_waits() -> None:
    coordinator = _FakeCoordinator({"catalog": 0.0, "schedule": 3600.0, "due": 0.0})
    timers = _BlockingTimers()
    loop = AnimeUpdateLoop(coordinator=coordinator, timers=timers)  # type: ignore[arg-type]

    async def exercise() -> None:
        await loop.start()
        for _ in range(50):
            await asyncio.sleep(0)
            if coordinator.calls.count("catalog") >= 1 and timers.handles:
                break
        await loop.stop()

    asyncio.run(exercise())

    assert "catalog" in coordinator.calls
    assert "due" in coordinator.calls
    assert timers.handles, "loop 必须用 timers.v1 的一次等待而不是自己 sleep"
    assert timers.handles[0].cancelled is True


def test_loop_stop_is_idempotent() -> None:
    coordinator = _FakeCoordinator({"catalog": 60.0, "schedule": 60.0, "due": 60.0})
    loop = AnimeUpdateLoop(coordinator=coordinator, timers=_BlockingTimers())  # type: ignore[arg-type]

    async def exercise() -> None:
        await loop.start()
        await loop.stop()
        await loop.stop()

    asyncio.run(exercise())

    assert coordinator.calls == []


def test_unmounting_host_cancels_refresh_and_cleans_timer() -> None:
    from agent.plugin_composition import RUNTIME_STARTED, CompositionRoot, Context

    timers = _BlockingTimers()
    coordinator = _FakeCoordinator({"catalog": 60.0, "schedule": 60.0, "due": 60.0})
    loop = AnimeUpdateLoop(coordinator=coordinator, timers=timers)  # type: ignore[arg-type]

    async def mount(ctx: Context) -> None:
        await ctx.on(RUNTIME_STARTED, lambda _event: loop.start(ctx))

    async def exercise() -> None:
        root = CompositionRoot("bangumi-refresh-test")
        try:
            await root.mount(mount, name="bangumi")
            await asyncio.sleep(0)
            assert len(timers.handles) == 1
        finally:
            # 即使插件未注册 runtime.stopping，Fiber 卸载也能独立收束任务。
            await root.dispose()
        assert timers.handles[0].cleaned
        await loop.stop()

    asyncio.run(exercise())


def test_loop_refuses_to_start_without_timers() -> None:
    loop = AnimeUpdateLoop(coordinator=_FakeCoordinator())  # type: ignore[arg-type]

    async def exercise() -> None:
        await loop.start()
        for _ in range(10):
            await asyncio.sleep(0)
        await loop.stop()

    asyncio.run(exercise())


def test_coordinator_exposes_public_step_api(tmp_path: Path) -> None:
    store = AnimeUpdateStore(tmp_path / "anime_updates.db")

    class _Bangumi:
        def get_me(self) -> dict[str, object]:
            return {"username": "tester"}

        def list_collections(self, *args: object, **kwargs: object) -> dict[str, object]:
            return {"total": 0, "limit": 50, "offset": 0, "data": []}

    class _AniList:
        pass

    coordinator = AnimeUpdateCoordinator(
        store,
        _Bangumi(),  # type: ignore[arg-type]
        _AniList(),  # type: ignore[arg-type]
        AnimePushSettings(enabled=True),
    )

    assert coordinator.next_poll_delay("catalog") == 0.0
    delay = asyncio.run(coordinator.run_step("catalog"))
    assert delay > 0
    assert coordinator.next_poll_delay("catalog") > 0

    with pytest.raises(ValueError, match="未知轮询类型"):
        asyncio.run(coordinator.run_step("nope"))


def _run_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    config: Mapping[str, object],
) -> tuple[_FakeContext, _CredentialServiceRecorder]:
    tools = _ToolServiceRecorder()
    assets = _AssetServiceRecorder()
    credentials = _CredentialServiceRecorder(
        {"bangumi-token": "secret", "anilist-token": "anilist"}
    )
    timers = _BlockingTimers()
    ctx = _FakeContext(
        config=config,
        data_root=tmp_path,
        services={
            TOOLS: tools,
            INSTALLED_ASSETS: assets,
            CREDENTIALS: credentials,
            TIMERS: timers,
        },
    )
    monkeypatch.setattr(
        "bangumi_test_plugin.bangumi.client.BangumiClient._request_json",
        lambda self, method, path, **kwargs: _stub_api(path),
    )
    asyncio.run(plugin.apply(ctx))  # type: ignore[arg-type]
    return ctx, credentials


def test_apply_registers_refresh_lifecycle_only_when_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disabled, _ = _run_apply(tmp_path, monkeypatch, config=_CONFIG)

    assert disabled.listeners == []
    optional = {
        "bangumi-settings": ["plugin_settings.forms.v1", "core.plugin_config.v1"],
        "bangumi-onboarding": [
            "plugin_settings.forms.v1", "core.plugin_config.v1", "onboarding.steps.v1",
        ],
        "bangumi-watch-bridge": ["watch.events.v1"],
        "bangumi-alert-bridge": ["eventmail.alert_source.v2", "eventmail.context_source.v2"],
    }
    assert "bangumi-runtime" in disabled.cleanups

    enabled, _ = _run_apply(
        tmp_path,
        monkeypatch,
        config={
            "access_token": _CONFIG["access_token"],
            "user_agent": "test-agent/1.0",
            "anime_push": {
                "enabled": True,
                "anilist_token": CredentialRef(("anilist-token", "rev")),
            },
        },
    )

    names = [getattr(key, "name", "") for key, _ in enabled.listeners]
    assert names == ["runtime.started", "runtime.stopping"]

    for ctx in (disabled, enabled):
        assert {
            name: [key.name for key in keys] for keys, _, name in ctx.optional
        } == optional


def test_lifecycle_start_and_stop_open_and_close_background_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, credentials = _run_apply(
        tmp_path,
        monkeypatch,
        config={
            "access_token": _CONFIG["access_token"],
            "anime_push": {
                "enabled": True,
                "anilist_token": CredentialRef(("anilist-token", "rev")),
            },
        },
    )
    listeners = {
        getattr(key, "name", ""): listener for key, listener in ctx.listeners
    }
    started = listeners["runtime.started"]
    stopping = listeners["runtime.stopping"]

    # 用纯假协调器替换真实实现，只验证生命周期与租约接线。
    from bangumi_test_plugin.bangumi import runtime as runtime_module

    coordinator = _FakeCoordinator(
        {"catalog": 3600.0, "schedule": 3600.0, "due": 3600.0}
    )
    monkeypatch.setattr(
        runtime_module.BangumiRuntime,
        "_coordinator",
        lambda self: coordinator,
    )

    timers = ctx.services[TIMERS]
    assert isinstance(timers, _BlockingTimers)

    async def exercise() -> None:
        assert ctx.spawned == []
        assert credentials.opened == []
        await started(object())
        await started(object())
        assert [task.get_name() for task in ctx.spawned] == ["bangumi-anime-updates"]
        await asyncio.sleep(0)
        assert not ctx.spawned[0].done()
        await stopping(object())
        assert ctx.spawned[0].done()
        assert timers.handles[0].cleaned
        await ctx.cleanups["bangumi-runtime"]()

    asyncio.run(exercise())

    assert len(credentials.opened) == 1, "后台刷新必须只开一份凭据租约"
    assert credentials.leases[-1].closed is True
