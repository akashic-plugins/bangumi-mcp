"""从指定源码加载真实 Core 和官方插件，兼容旧版合仓布局。"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path
from types import ModuleType

REPO = Path(__file__).resolve().parents[1]


def _checkout(variable: str, default: Path, marker: str) -> Path:
    configured = os.environ.get(variable)
    root = default if configured is None else Path(configured).expanduser()
    root = root.resolve()
    if not (root / marker).is_file():
        raise ImportError(f"{variable}={root} 缺少 {marker}")
    return root


def host_roots() -> tuple[Path, ...]:
    """显式路径无效时立即失败，避免 CI 悄悄使用同级或已安装的另一份代码。"""

    core = _checkout(
        "AKASHIC_AGENT_ROOT",
        REPO.parent / "akashic-agent",
        "agent/plugin_composition/__init__.py",
    )
    official = core.parent / "akashic-plugins"
    bundled = (core / "plugins/ledger/contract.py").is_file()
    if bundled and "AKASHIC_PLUGINS_ROOT" not in os.environ and not official.exists():
        return (core,)
    # 分仓过渡期 ledger 仍在 Core，独立仓库只需提供 timer 等扩展。
    marker = "plugins/timer/contract.py" if bundled else "plugins/ledger/contract.py"
    return core, _checkout("AKASHIC_PLUGINS_ROOT", official, marker)


ROOTS = host_roots()


def install_host() -> None:
    # 本仓库的 tests 包必须排在两个上游同名包前面。
    for root in reversed((REPO, *ROOTS)):
        if str(root) in sys.path:
            sys.path.remove(str(root))
        sys.path.insert(0, str(root))
    import_host("agent.plugin_composition")
    import_host("plugins.ledger.contract")
    import_host("plugins.tools.contract")
    import_host("plugins.assets.contract")


def import_host(module: str) -> ModuleType:
    """校验实际导入来源，防止 PYTHONPATH 或已加载的模块遮蔽指定源码。"""

    relative = Path(*module.split("."))
    for root in ROOTS:
        source = root / relative
        expected = (
            source / "__init__.py" if source.is_dir() else source.with_suffix(".py")
        )
        if expected.is_file():
            loaded = importlib.import_module(module)
            if not loaded.__file__ or Path(loaded.__file__).resolve() != expected:
                raise ImportError(
                    f"{module} 应来自 {expected}，实际来自 {loaded.__file__}"
                )
            return loaded
    raise ImportError(f"在指定源码 {ROOTS} 中找不到 {module}")


def provider_contract(name: str) -> ModuleType | None:
    if any((root / "plugins" / name / "contract.py").is_file() for root in ROOTS):
        return import_host(f"plugins.{name}.contract")
    return None
