"""Akashic 设置和首次使用引导。只替换 Bangumi 凭据，保留 AniList 嵌套引用。"""

from __future__ import annotations

from dataclasses import dataclass

from agent.plugin_composition import Context, ServiceKey
from agent.plugin_composition.config_input import save_credential
from agent.plugin_composition.plugin_config import PLUGIN_CONFIG

from ._host_contract import PluginContext
from .settings import ACCESS_TOKEN_KEY, parse_settings

# 只在服务存在时加载可选插件的公共合同。
_FORMS = ServiceKey("plugin_settings.forms.v1")
_ONBOARDING = ServiceKey("onboarding.steps.v1")


async def register_configuration(ctx: PluginContext) -> None:
    await ctx.inject((_FORMS, PLUGIN_CONFIG), _settings, name="bangumi-settings")
    await ctx.inject(
        (_FORMS, PLUGIN_CONFIG, _ONBOARDING), _onboarding, name="bangumi-onboarding"
    )


async def _settings(ctx: Context) -> None:
    from plugins.plugin_settings.contract import (
        SETTINGS_FORMS,
        SettingsField,
        SettingsForm,
    )

    form = SettingsForm(
        title="Bangumi",
        description="查询收藏和观看进度。放送提醒需要另用 bangumi-configure 配置 AniList。",
        fields=(
            SettingsField(
                ACCESS_TOKEN_KEY,
                "Bangumi Access Token",
                kind="secret",
                hint="登录后前往 https://next.bgm.tv/demo/access-token 申请。",
            ),
        ),
    )
    await ctx.require(SETTINGS_FORMS).register(ctx, form, _Configuration(ctx))


async def _onboarding(ctx: Context) -> None:
    from plugins.onboarding.contract import ONBOARDING, Ability, PreviewLine, Step
    from plugins.plugin_settings.contract import SETTINGS_ROUTE

    onboarding = ctx.require(ONBOARDING)
    # 合仓版的能力卡还没有默认开关；新版需要外部账号的能力默认关闭。
    options = {"default_on": False} if hasattr(Ability, "default_on") else {}
    await onboarding.group(
        ctx,
        "bangumi",
        "Bangumi 动画收藏",
        Ability(
            pitch="查看在追的动画和观看进度",
            benefit="连接 Bangumi 后可以查询收藏，也可以在确认后更新观看进度。",
            preview=(PreviewLine("你", "我在看哪些动画？"),),
            **options,
        ),
    )
    route = f"{SETTINGS_ROUTE}/{ctx.runtime.plugin_id}"
    await onboarding.register(
        ctx, Step("configure", "Bangumi", "bangumi", route, _Configuration(ctx).read)
    )


@dataclass(frozen=True)
class _Configuration:
    """实现宿主 Configuration，避免通用表单的 JSON 转换丢失嵌套 CredentialRef。"""

    ctx: Context

    async def read(self) -> dict[str, object]:
        async with self.ctx.runtime_scope():
            ready = ACCESS_TOKEN_KEY in self.ctx.config
            return {
                **self.ctx.require(PLUGIN_CONFIG).read(self.ctx),
                "enabled": True,
                "can_enable": True,
                "blocked": False,
                "ready": ready,
                "reason": "" if ready else "请填写 Bangumi Access Token",
                "has_token": ready,
                "values": {},
                "defaults": {},
            }

    async def save(
        self, request_id: str, expected_input: str, values: dict[str, object]
    ) -> dict[str, object]:
        async with self.ctx.runtime_scope():
            if (
                set(values) - {ACCESS_TOKEN_KEY, "enabled"}
                or values.get("enabled", True) is not True
            ):
                raise ValueError("配置包含不支持的字段")
            token = values.get(ACCESS_TOKEN_KEY)
            if token is not None and not isinstance(token, str):
                raise ValueError("凭据必须是字符串")
            config = dict(self.ctx.config)
            if token and token.strip():
                token = token.strip()
                if not all("!" <= char <= "~" for char in token):
                    raise ValueError("Bangumi Access Token 含有无效字符")
                config[ACCESS_TOKEN_KEY] = save_credential(self.ctx.data_root, token)
            elif ACCESS_TOKEN_KEY not in config:
                raise ValueError("请填写 Bangumi Access Token")
            parse_settings(config)
            return await self.ctx.require(PLUGIN_CONFIG).apply(
                self.ctx,
                request_id=request_id,
                expected_input=expected_input,
                config=config,
            )

    def receipt(self, request_id: str) -> dict[str, object]:
        return self.ctx.entrypoint(
            lambda: self.ctx.require(PLUGIN_CONFIG).receipt(self.ctx, request_id)
        )()
