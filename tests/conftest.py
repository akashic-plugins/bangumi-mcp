from __future__ import annotations

import sys
import types

from ._host import REPO, install_host


def _install_plugin_package() -> None:
    """把仓库根注册成伪包，让 ``plugin.py`` 的相对导入在测试里成立。

    对齐 ``akashic-plugins/fitbit-mcp``：制品入口只写 ``from .bangumi.…``，
    测试侧给它一个包身份，而不是让生产代码多一条宿主永远不会走的分支。
    注册后测试写 ``from bangumi_test_plugin import plugin``。
    """

    if "bangumi_test_plugin" in sys.modules:
        return
    package = types.ModuleType("bangumi_test_plugin")
    package.__path__ = [str(REPO)]  # type: ignore[attr-defined]
    package.__package__ = "bangumi_test_plugin"
    sys.modules["bangumi_test_plugin"] = package


install_host()
_install_plugin_package()
