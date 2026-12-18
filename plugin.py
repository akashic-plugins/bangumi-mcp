"""Bangumi 插件 V3 入口。

底座只读取本文件顶层的 ``name`` / ``version`` / ``api_version`` 三个字面量，
再调用唯一入口 ``apply(ctx)``。配置、凭据、工具与 Skill 的注册全部在
``apply`` 内通过宿主 ServiceKey 完成；本模块不导出任何 V2 类式插件协议，
也没有模块级配置导出。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path

from agent.plugin_composition import RUNTIME_STARTED, RUNTIME_STOPPING

from .bangumi._host_contract import (
    ALERT_SOURCE,
    CONTEXT_SOURCE,
    CREDENTIALS,
    INSTALLED_ASSETS,
    TIMERS,
    TOOLS,
    WATCH_EVENTS,
    BoundTool,
    CallSource,
    PluginContext,
    ToolResult,
)
from .bangumi.runtime import BangumiRuntime, build_runtime
from .bangumi.settings import parse_settings
from .bangumi.settings_form import register_configuration
from .bangumi.tools import ToolCatalog, ToolEntry

api_version = 3
name = "bangumi"
version = "0.7.0"
desc = "查询 Bangumi 收藏与观看进度；写入需逐字确认"

inject = (TOOLS, INSTALLED_ASSETS, CREDENTIALS, TIMERS)

# 在没有设置界面或需要配置放送提醒时提供独立命令。
entrypoints = {"bangumi-configure": "configure.main"}


async def apply(ctx: PluginContext) -> None:
    """解析固定配置，注册 Skill 资产、工具目录与放送刷新循环。"""

    settings = parse_settings(ctx.config) if ctx.config else None
    await register_configuration(ctx)
    if settings is None:
        return
    runtime = build_runtime(
        settings=settings,
        data_dir=Path(ctx.data_root),
        credentials=ctx.require(CREDENTIALS),
        timers=ctx.require(TIMERS),
        ctx=ctx,
    )
    await ctx.effect(lambda: runtime.aclose, label="bangumi-runtime")
    await ctx.require(INSTALLED_ASSETS).register(ctx, "skills", "skills")
    await _register_tool_catalog(ctx, runtime.catalog())
    await _register_refresh_lifecycle(ctx, runtime)
    await _register_alert_bridge(ctx, runtime)


async def _register_alert_bridge(
    ctx: PluginContext,
    runtime: BangumiRuntime,
) -> None:
    """优先交给值班，兼容旧版告警邮箱。两者均缺席时保留本地查询。"""

    await ctx.inject(
        (WATCH_EVENTS,),
        runtime.deploy_watch_bridge,
        name="bangumi-watch-bridge",
    )

    async def apply_alert_bridge(child: PluginContext) -> None:
        _ = await runtime.deploy_alert_bridge(child)

    _ = await ctx.inject(
        (ALERT_SOURCE, CONTEXT_SOURCE),
        apply_alert_bridge,
        name="bangumi-alert-bridge",
    )


async def _register_refresh_lifecycle(
    ctx: PluginContext,
    runtime: BangumiRuntime,
) -> None:
    """只在正式运行期启动后台刷新；candidate 校验期零调度。"""

    if not runtime.background_refresh_enabled:
        return
    _ = await ctx.on(
        RUNTIME_STARTED,
        lambda _event: runtime.start_background_refresh(),
    )
    _ = await ctx.on(
        RUNTIME_STOPPING,
        lambda _event: runtime.stop_background_refresh(),
    )


async def _register_tool_catalog(
    ctx: PluginContext,
    catalog: ToolCatalog,
) -> None:
    """把一个目录注册成宿主工具；每个条目固定自己的发现合同。"""

    tools = ctx.require(TOOLS)
    _ = await tools.declare_group(ctx, always_on=True, description=desc)
    for entry in catalog.entries:
        _ = await tools.register(
            ctx,
            name=entry.name,
            description=entry.description,
            parameters=entry.parameters,
            open=_BoundBangumiTool(entry).open,
            idempotent=entry.idempotent,
            parallel=entry.parallel,
        )


class _BoundBangumiTool:
    """一次工具 binding 的窄实现；执行时在凭据租约内调用运行时。"""

    def __init__(self, entry: ToolEntry) -> None:
        self._entry = entry

    @property
    def idempotent(self) -> bool:
        return self._entry.idempotent

    @asynccontextmanager
    async def open(
        self,
        state: Mapping[str, object],
    ) -> AsyncIterator[BoundTool]:
        del state
        yield self

    async def prepare(
        self,
        arguments: Mapping[str, object],
        source: CallSource | None = None,
    ) -> Mapping[str, object]:
        del source
        return arguments

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> ToolResult:
        del key
        return await self._entry.execute(arguments)

    async def query(self, key: str) -> ToolResult | None:
        del key
        return None


__all__ = ["api_version", "apply", "desc", "inject", "name", "version"]
