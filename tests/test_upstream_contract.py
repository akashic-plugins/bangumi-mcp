"""使用真实 Akashic Core 和官方插件校验制品、服务、工具结果与告警桥生命周期。"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock

import pytest

from tests._host import REPO, ROOTS, host_roots, import_host, provider_contract

PLUGIN = REPO / "plugin.py"

NOW = datetime(2026, 9, 16, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _isolate_host_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AKASHIC_PLUGIN_HOME", str(tmp_path / "plugin-home"))


@pytest.mark.parametrize("variable", ["AKASHIC_AGENT_ROOT", "AKASHIC_PLUGINS_ROOT"])
def test_invalid_checkout_never_falls_back(
    variable: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(variable, str(tmp_path))
    with pytest.raises(ImportError, match=variable):
        host_roots()


def test_host_accepts_runtime_sources_and_dependencies(tmp_path: Path) -> None:
    """只复制发布所需文件，隔离开发虚拟环境及 CI 检出的上游源码。"""

    source = tmp_path / "source"
    source.mkdir()
    for path in (PLUGIN, REPO / "configure.py", *REPO.glob("requirements*.txt")):
        shutil.copyfile(path, source / path.name)
    for directory in ("bangumi", "skills"):
        shutil.copytree(
            REPO / directory,
            source / directory,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
        )

    check_source = import_host("agent.plugins.input_preparation").check_plugin_source
    if "enforce_drain_safety" in inspect.signature(check_source).parameters:
        check_source(source, enforce_drain_safety=True)
    else:
        check_source(source)  # 旧版 Core 只有编译检查。
    manifest = import_host("agent.plugins.static_manifest").load_static_plugin_manifest(
        source
    )
    assert manifest.name == "bangumi" and manifest.api_version == 3
    assert manifest.entrypoints == (("bangumi-configure", "configure.main"),)
    assert manifest.python == ()
    runtime = import_host("agent.plugins.python_environment").inprocess_runtime(source)
    assert runtime is not None and runtime.requirements == "requirements.inprocess.txt"


# ---------------------------------------------------------------------------
# 加载：宿主 loader 以 `_akashic_input_<hex>` 身份 exec plugin.py
# ---------------------------------------------------------------------------


_LOADED: dict[str, object] = {}


def _load_plugin_as_host_module(module_name: str = "_akashic_input_contract") -> object:
    """用宿主自己的 FreshPluginImporter 加载，复刻 manager._import_plugin 的行为。"""

    if module_name in _LOADED:
        return _LOADED[module_name]
    importer_module = import_host("agent.plugins.importer")
    importer = importer_module.FreshPluginImporter()
    importer.register(module_name, REPO)
    spec = importer.root_spec(module_name, PLUGIN)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        importer.unregister(module_name)
    _LOADED[module_name] = module
    return module


def test_plugin_imports_under_the_host_loader() -> None:
    """文档 3.1：宿主不把插件根加进 sys.path，绝对自导入会 ModuleNotFoundError。"""

    module = _load_plugin_as_host_module()

    assert module.api_version == 3
    assert module.name == "bangumi"
    assert callable(module.apply)


def test_plugin_inject_uses_keys_the_host_actually_provides() -> None:
    """文档 3.2 / 4.2：key 身份就是 name 字符串，必须与提供方的 ServiceKey 相等。"""

    module = _load_plugin_as_host_module()
    composition = import_host("agent.plugin_composition")
    tools_contract = import_host("plugins.tools.contract")
    assets_contract = import_host("plugins.assets.contract")
    timer_contract = provider_contract("timer")
    if timer_contract is None:
        # 仅旧版合仓 Core 单独检出时，允许通过发行清单校验 timer。
        (root,) = ROOTS
        bundles = import_host("agent.plugins.bundles")
        base = bundles.load_bundle(root / "bundles" / "base.toml")
        assert any(row.plugin == "timer@release" and not row.disabled for row in base)
        timer_key = composition.ServiceKey("timers.v1")
    else:
        timer_key = timer_contract.TIMERS

    host_keys = {
        "tools.v1": tools_contract.TOOLS,
        "assets.installed.v1": assets_contract.INSTALLED_ASSETS,
        "core.credentials": composition.CREDENTIALS,
        "timers.v1": timer_key,
    }
    injected = {key.name: key for key in module.__dict__["inject"]}  # type: ignore[index]

    assert injected == host_keys


# ---------------------------------------------------------------------------
# 工具结果：宿主执行边界的真实校验
# ---------------------------------------------------------------------------


def test_host_accepts_our_tool_results() -> None:
    """文档 4.3 + 3.4：`coerce_result` 会重新构造 Result 并逐块 isinstance 校验。"""

    api = import_host("plugins.tools.api")
    from bangumi_test_plugin.bangumi.tools import tool_error, tool_success

    accepted = api.coerce_result(tool_success({"total": 2}))
    rejected = api.coerce_result(tool_error("boom"))

    assert accepted.outcome == "success"
    assert '"total":2' in cast(str, accepted.parts[0].value)
    assert rejected.outcome == "error"

    ledger = import_host("plugins.ledger.contract")
    for part in (*accepted.parts, *rejected.parts):
        assert isinstance(part, ledger.ContentPart)


def test_host_rejects_the_old_stub_result() -> None:
    """回归保护：结构模仿的旧 `_TextPart` 必须仍被宿主拒绝。

    如果哪天宿主放宽到接受鸭子类型，这个测试会失败，提示我们可以简化实现。
    """

    from dataclasses import dataclass

    api = import_host("plugins.tools.api")

    @dataclass(frozen=True)
    class _LegacyTextPart:
        text: str
        type: str = "text"

    @dataclass(frozen=True)
    class _LegacyResult:
        outcome: str
        parts: tuple[object, ...]

    part = _LegacyTextPart("hi")
    with pytest.raises((TypeError, AttributeError)) as rejected:
        api.coerce_result(_LegacyResult("success", (part,)))
    if isinstance(rejected.value, AttributeError):
        # 新版在构造 Result 前先按 kind 规范化文本。
        assert rejected.value.obj is part and rejected.value.name == "kind"


# ---------------------------------------------------------------------------
# 工具注册：宿主的 register 必须接受我们传的全部关键字
# ---------------------------------------------------------------------------


def test_host_register_accepts_every_keyword_the_plugin_passes() -> None:
    """文档 3.3 / 4.4：宿主删了 risk，我们不能再传，也不能少传必需项。"""

    contract = import_host("plugins.tools.contract")
    parameters = set(inspect.signature(contract.ToolCatalog.register).parameters)

    assert "risk" not in parameters
    assert "search_hint" not in parameters
    for name in ("name", "description", "parameters", "open", "idempotent", "parallel"):
        assert name in parameters, f"宿主 register 不再接受 {name}"


def test_declared_tools_can_be_registered_against_the_host_validator() -> None:
    """文档 4.4：工具名 / schema / 描述必须过宿主的注册校验规则。"""

    import re

    from tests._catalog import discovery_catalog

    catalog = discovery_catalog()
    for entry in catalog.entries:
        assert re.fullmatch(r"[a-z][a-z0-9_]{0,63}", entry.name), entry.name
        assert entry.description.strip(), entry.name
        assert entry.parameters.get("type") == "object", entry.name


# ---------------------------------------------------------------------------
# 值班和旧版 eventmail 的真实接口
# ---------------------------------------------------------------------------


def test_watch_event_key_and_emit_signature() -> None:
    from bangumi_test_plugin.bangumi._host_contract import WATCH_EVENTS, WatchEvents

    assert WATCH_EVENTS.name == "watch.events.v1"
    assert inspect.iscoroutinefunction(WatchEvents.emit)
    contract = provider_contract("watch")
    if contract is not None:
        assert WATCH_EVENTS == contract.WATCH_EVENTS
        assert inspect.iscoroutinefunction(contract.WatchEvents.emit)
        inspect.signature(contract.WatchEvents.emit).bind(
            None, "bangumi", title="标题", text="内容", key="episode:1007", at=NOW
        )


def test_optional_eventmail_contract(tmp_path: Path) -> None:
    """旧宿主校验 v2 合同，已移除 eventmail 的宿主校验可选桥不阻塞运行。"""

    contract = provider_contract("eventmail")
    if contract is None:
        asyncio.run(_check_missing_eventmail(tmp_path))
        return

    module = _load_plugin_as_host_module()
    assert module.ALERT_SOURCE == contract.EVENTMAIL_ALERT_SOURCE
    assert module.CONTEXT_SOURCE == contract.EVENTMAIL_CONTEXT_SOURCE
    assert inspect.iscoroutinefunction(contract.BoundAlertSource.report)
    assert inspect.iscoroutinefunction(contract.BoundAlertSource.status)
    assert inspect.iscoroutinefunction(contract.BoundContextSource.report)
    assert hasattr(contract.BoundAlertSource, "close")
    assert hasattr(contract.BoundContextSource, "close")


async def _check_missing_eventmail(tmp_path: Path) -> None:
    from bangumi_test_plugin.bangumi._host_contract import WatchEvents

    module = _load_plugin_as_host_module()
    composition = import_host("agent.plugin_composition")
    root = composition.CompositionRoot("bangumi-without-eventmail")
    runtime = module.BangumiRuntime(
        settings=module.parse_settings({"access_token": ("test-ref", "rev")}),
        data_dir=tmp_path,
    )

    async def register(ctx: object) -> None:
        await ctx.effect(lambda: runtime.aclose, label="bangumi-runtime")
        await module._register_alert_bridge(ctx, runtime)

    try:
        parent = await root.mount(register, name="bangumi")
        assert parent.state == composition.FiberState.ACTIVE
        bridge = next(f for f in root.fibers() if f.name == "bangumi-alert-bridge")
        assert not bridge.required_for_readiness
        assert bridge.state == composition.FiberState.PENDING
        assert set(bridge.missing_services) == {
            "eventmail.alert_source.v2",
            "eventmail.context_source.v2",
        }
        assert await runtime.sync_pending_alerts() == {"reported": 0, "acknowledged": 0}

        # 在真实依赖图中动态挂载和撤下值班服务，主插件始终可用。
        watch = next(f for f in root.fibers() if f.name == "bangumi-watch-bridge")
        assert not watch.required_for_readiness
        assert watch.state == composition.FiberState.PENDING
        events = AsyncMock(spec_set=WatchEvents)
        provider = await root.context.provide(module.WATCH_EVENTS, events)
        assert watch.state == composition.FiberState.ACTIVE
        assert runtime._watch is not None
        await provider.aclose()
        assert runtime._watch is None
        assert parent.state == composition.FiberState.ACTIVE
        events.emit.assert_not_awaited()
    finally:
        await root.dispose()


def test_watching_count_through_official_tool_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实工具注册、凭据作用域与结果转换，只在 HTTP 发送边界替换响应。"""

    from unittest.mock import Mock

    import requests
    from agent.plugin_composition import CompositionRoot, CredentialRef, PluginRuntime
    from agent.plugin_composition.credentials import (
        CredentialClients,
        ProviderClientFactory,
    )
    from plugins.assets.plugin import Assets
    from plugins.tools.contract import tool_key
    from plugins.tools.plugin import ToolCatalog

    from tests.test_apply_registration import _stub_api

    plugin = _load_plugin_as_host_module()
    owner = "bangumi@github"
    ref = CredentialRef(("test-only", "rev"))
    runtime = PluginRuntime(
        owner,
        "catalog",
        REPO,
        tmp_path / "plugin-data" / "bangumi-github",
        tmp_path,
        {"access_token": ref},
    )
    factory = Mock(spec=ProviderClientFactory)
    lease = factory.create.return_value
    lease.credential = Mock(return_value="fixture")
    requests_seen = []

    def request(_session, method, url, **options):
        assert method == "GET"
        assert options["headers"]["Authorization"] == "Bearer fixture"
        requests_seen.append((url, options["params"]))
        payload = _stub_api(url.removeprefix("https://api.bgm.tv"))
        if url.endswith("/collections"):
            payload.update(total=6, limit=1)
        return Mock(status_code=200, json=Mock(return_value=payload))

    monkeypatch.setattr(requests.Session, "request", request)

    async def exercise() -> None:
        root = CompositionRoot("catalog")
        tools = ToolCatalog(root.context, Mock())
        try:
            await root.context.provide(plugin.TOOLS, tools)
            await root.context.provide(plugin.INSTALLED_ASSETS, Assets(root.context))
            await root.context.provide(
                plugin.CREDENTIALS, CredentialClients({owner: factory})
            )
            await root.context.provide(plugin.TIMERS, Mock())
            parent = await root.mount(
                plugin.apply, name="bangumi", inject=plugin.inject, runtime=runtime
            )
            assert parent.state.name == "ACTIVE"
            factory.create.assert_not_called()
            tool = root.context.require(tool_key("count_collections"))
            async with tools.open({"tool": tool.description, "prepare": None}) as bound:
                args = await bound.prepare(
                    {"subject_type": "anime", "status": "watching"}
                )
                result = await bound.invoke("count", args)
            assert result.outcome == "success", result.parts
            assert '"total":6' in result.parts[0].value
            factory.create.assert_awaited_once_with({"access_token": ref})
            lease.aclose.assert_awaited_once()
        finally:
            await root.dispose()

    asyncio.run(exercise())
    assert requests_seen == [
        ("https://api.bgm.tv/v0/me", None),
        (
            "https://api.bgm.tv/v0/users/tester/collections",
            {"type": 3, "subject_type": 2, "limit": 1, "offset": 0},
        ),
    ]
