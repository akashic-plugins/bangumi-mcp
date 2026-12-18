"""通过宿主组合图和官方表单验证首次安装、换凭据与卸载。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import Mock

import pytest
from agent.plugin_composition import (
    CompositionRoot,
    CredentialRef,
    FiberState,
    PluginRuntime,
)
from agent.plugin_composition.config_input import (
    config_bytes,
    config_refs,
    save_credential,
)
from agent.plugin_composition.plugin_config import (
    PLUGIN_CONFIG,
    ConfigHost,
    PluginConfig,
)
from bangumi_test_plugin import plugin
from bangumi_test_plugin.bangumi.settings import BangumiConfigError, parse_settings

from tests._host import REPO, provider_contract
from tests.test_apply_registration import _FakeContext

OWNER = "bangumi@github"


def test_first_install_has_no_runtime_or_credentials(tmp_path: Path) -> None:
    ctx = _FakeContext(config={}, data_root=tmp_path)
    asyncio.run(plugin.apply(ctx))
    assert [name for _, _, name in ctx.optional] == [
        "bangumi-settings",
        "bangumi-onboarding",
    ]
    assert not ctx.listeners and not ctx.cleanups
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("config", [{"access_token": "plaintext"}, {"unknown": True}])
def test_invalid_input_is_not_treated_as_first_install(
    tmp_path: Path, config: dict
) -> None:
    ctx = _FakeContext(config=config, data_root=tmp_path)
    with pytest.raises(BangumiConfigError):
        asyncio.run(plugin.apply(ctx))
    assert not ctx.optional


@pytest.mark.parametrize("configured", [False, True])
def test_settings_round_trip(tmp_path: Path, configured: bool) -> None:
    forms_contract = provider_contract("plugin_settings")
    setup_contract = provider_contract("onboarding")
    if forms_contract is None or setup_contract is None:
        pytest.skip("旧宿主未提供设置或引导服务")
    from plugins.onboarding.projection import Registry
    from plugins.plugin_settings.plugin import Forms

    data = tmp_path / "plugin-data" / "bangumi-github"
    config = {}
    if configured:
        config = {
            "access_token": save_credential(data, "test-old"),
            "user_agent": "test-agent/1.0",
            "anime_push": {
                "enabled": True,
                "anilist_token": save_credential(data, "test-other"),
                "media_id_overrides": {"12": 34},
            },
        }
    runtime = PluginRuntime(OWNER, "test", REPO, data, tmp_path, config)
    host = Mock(spec=ConfigHost)
    host.read_config_input.return_value = {"input_ref": "current"}
    host.apply_config_input.return_value = {"state": "selected"}
    host.read_config_update.return_value = {"state": "active"}

    async def exercise() -> None:
        root = CompositionRoot("test")
        forms = Forms(root.context)
        onboarding = Registry(root.context)
        try:
            # 已配置时只挂载表单，避免启动真实网络任务。
            entrypoint = plugin.register_configuration if configured else plugin.apply
            parent = await root.mount(entrypoint, name="bangumi", runtime=runtime)
            assert parent.state == FiberState.ACTIVE
            await root.context.provide(PLUGIN_CONFIG, PluginConfig(host))
            await root.context.provide(forms_contract.SETTINGS_FORMS, forms)
            entry = forms.entry(OWNER)
            assert [(f.name, f.kind) for f in entry.form.fields] == [
                ("access_token", "secret")
            ]
            await root.context.provide(setup_contract.ONBOARDING, onboarding)
            step = onboarding.steps[f"{OWNER}/configure"].step
            assert step.route == f"{forms_contract.SETTINGS_ROUTE}/{OWNER}"
            ability = onboarding.groups[step.group].ability
            assert not ability.required
            if hasattr(setup_contract.Ability, "default_on"):
                assert not ability.default_on
            settings = entry.settings
            state = await settings.read()
            assert state == await step.status()
            assert state["ready"] is configured and state["has_token"] is configured
            assert state["input_ref"] == "current" and state["values"] == {}
            assert not config_refs(state) and "test-old" not in str(state)

            for invalid in (
                {"enabled": False},
                {"anime_push": {}},
                {"access_token": 1},
                {"access_token": "invalid\nheader"},
            ):
                with pytest.raises(ValueError):
                    await settings.save("bad", "current", invalid)
            blank = {"access_token": "   "}
            if configured:
                await settings.save("unchanged", "current", blank)
                host.apply_config_input.assert_awaited_once_with(
                    OWNER, "unchanged", "current", config
                )
            else:
                with pytest.raises(ValueError, match="Access Token"):
                    await settings.save("blank", "current", blank)
                assert not (tmp_path / ".plugin-credentials").exists()
                host.apply_config_input.assert_not_awaited()

            result = await settings.save(
                "update", "current", {"access_token": "test-new"}
            )
            assert result == {"state": "selected"}
            owner, request, previous, saved = host.apply_config_input.await_args.args
            assert (owner, request, previous) == (OWNER, "update", "current")
            assert b"test-new" not in config_bytes(saved)
            parsed = parse_settings(saved)
            assert isinstance(parsed.access_token, CredentialRef)
            assert parsed.access_token != config.get("access_token")
            if configured:
                assert saved["user_agent"] == config["user_agent"]
                assert (
                    parsed.anime_push.anilist_token
                    == config["anime_push"]["anilist_token"]
                )
                assert parsed.anime_push.media_id_overrides == {12: 34}
            assert settings.receipt("update") == {"state": "active"}
            host.read_config_update.assert_called_once_with(OWNER, "update")
        finally:
            await root.dispose()
        assert not forms.entries() and not onboarding.steps and not onboarding.groups

    asyncio.run(exercise())
