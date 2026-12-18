# bangumi-mcp

Akashic Plugin API v3 插件，用 Bangumi 官方 API 分页查询收藏列表、查询单个条目的准确进度、设置“在看/看过”，通过章节接口逐集更新动画观看进度，并按 AniList 计划放送时间记录在看动画的新一集提醒。

## 安全边界

- 只连接 `https://api.bgm.tv` 和 `https://graphql.anilist.co`，使用符合官方要求的 User-Agent。
- Bangumi Access Token 和 AniList Access Token 保存到 Akashic 私有凭据库。固定配置只记录凭据引用，设置页和工具结果不回显 Token。
- 所有远端写入先生成包含作品名和目标状态/集数的预览；确认记录单次使用并在 10 分钟后过期。
- 完整收藏查询或累计读取达到 100 条时，先显示只读查询范围与预计请求数，并等待本轮之后的逐字确认。
- 动画进度使用 `PATCH /v0/users/-/collections/{subject_id}/episodes` 和明确的章节 ID，不用条目级 `ep_status` 修改动画集数。

## 安装

Akashic 只安装 Git 已提交快照。从 Akashic 仓库执行：

```bash
.venv/bin/python main.py plugin-install \
  --source https://github.com/akashic-plugins/bangumi-mcp.git \
  --marketplace github
```

安装输出会给出数据目录，默认是：

```text
<workspace>/plugin-data/bangumi-github/
```

## 配置

登录 Bangumi 后，前往 [Bangumi Access Token 页面](https://next.bgm.tv/demo/access-token) 生成个人 Token。在 Akashic 的插件设置或首次使用引导里打开 **Bangumi**，填入 Token 并保存。首次安装还没有配置时，插件只提供设置与引导，暂不注册工具、加载 Skill 或联网。

在设置页更换 Bangumi Token 会保留 AniList 凭据、提醒选项和手工映射。已有凭据时留空即可保留原值。

### 用命令配置放送提醒或无界面环境

运行 `bangumi-configure` 时会按本次环境变量重建整份配置。请同时提供 Bangumi Token 和需要保留的选项。**不要把 Token 放进命令行参数或聊天消息**。例如在 Bash 中可隐藏输入并在子 shell 退出时清除临时变量。

```bash
(
  read -rs -p 'Bangumi Access Token ' AKASHIC_BANGUMI_ACCESS_TOKEN
  export AKASHIC_BANGUMI_ACCESS_TOKEN
  .venv/bin/python main.py bangumi-configure
)
```

宿主的 `main.py setup` 只初始化 Core。插件通过 `entrypoints` 声明独立的 `bangumi-configure` 命令。

该命令只从**已提交的插件选择**里查找，所以要先安装并启用插件，否则会以退出码 2 结束：

- 从未安装 → `当前空选择没有命令 provider: bangumi-configure`
- 已安装但未启用 → `命令 bangumi-configure 需要唯一 provider，当前有 0 个`

可选配置项（同样只用环境变量）：

| 环境变量 | 含义 |
|---|---|
| `AKASHIC_BANGUMI_ANILIST_TOKEN` | AniList Access Token；**启用放送提醒时必须提供** |
| `AKASHIC_BANGUMI_ANIME_PUSH_ENABLED` | `1` / `true` 启用放送提醒抓取 |
| `AKASHIC_BANGUMI_ANIME_PUSH_BEFORE_MINUTES` | 提前提醒分钟数，`0` 至 `1440` |
| `AKASHIC_BANGUMI_DISPLAY_TIMEZONE` | 展示用 IANA 时区，默认 `Asia/Shanghai` |
| `AKASHIC_BANGUMI_USER_AGENT` | 覆盖默认 User-Agent |

**放送提醒必须同时满足两个条件**：`ANIME_PUSH_ENABLED` 为真，且 AniList Token 非空。
只打开开关而没有 Token 时，后台刷新**不会启动**（`background_refresh_enabled` 要求两者同时成立），
本地事件库也不会新增记录，界面上不会有任何报错。启用前请先确认 Token 已写入。

`media_id_overrides`（AniList 自动匹配失败时的人工映射）需要在固定配置里手工补充，左侧是 Bangumi subject ID：

```jsonc
// <workspace>/plugin-data/bangumi-github/config.input.json
"media_id_overrides": { "501963": 123456 }
```

配置完成后检查：

```bash
.venv/bin/python main.py plugin-doctor bangumi@github
```

运行中的 Akashic 会观察配置变化并发布新的 committed generation；新会话会加载 `bangumi` Skill 与插件工具。

### 从旧版本升级

旧版本把 Token 明文写在 `plugin-data/bangumi-github/config.local.toml`。V3 运行时遇到该文件会拒绝加载，必须先显式升级：

```bash
.venv/bin/python main.py bangumi-configure --upgrade
```

升级会把明文 Token 转入私有凭据库、写出 `config.input.json`，并把旧文件与其命名备份保存在 `.plugin-credentials/bangumi-github/upgrades/` 的恢复点里，便于人工核对。

## 网络行为与排查

- 插件使用宿主进程的系统解析和 Requests 代理设置，保留 TLS 证书校验。它不固定 IP、不查询第三方 DNS，也不跟随 HTTP 重定向。
- 建连超时为 12 秒，包含 TLS 握手。读取超时为 15 秒，按等待响应数据的间隔计算。一次工具调用可能有多个请求。插件复用空闲连接，并在每次请求时从当前凭据租约取得认证头。
- 如果写入期间超时或连接中断，插件会提示结果未知。先用 `get_collection_status` 核实，确实需要修改时重新预览并确认。插件不会自动重发写入请求。
- 后台遇到断网、认证失败、限流或网关不可用时停止当前批次并记录下一次重试时间。HTTP 429 和 503 优先使用有效的 `Retry-After`。日志里的 `kind` 区分目录、排期和到期复核，`error` 记录故障类别，`retry_in` 给出等待秒数。
- 只想检查联网和账号权限时，可用 `count_collections(subject_type="anime", status="watching")`。工具先验证当前账号，再读取 1 条在看动画来获取总数。

## 放送提醒

- 提醒依据是 AniList `nextAiringEpisode.airingAt`，精度规范化到分钟；它表示计划放送，不代表流媒体、字幕或片源已经上线。
- `notify_before_minutes=0` 从计划放送时刻开始等待投递；可设置为 `0` 至 `1440` 的整数以提前提醒。
- 插件只处理 Bangumi 标记为“在看”的动画，并在记录提醒前通过逐集接口确认该集尚未标记为“看过”。
- 插件先把到期事件写入 `plugin-data/bangumi-github/anime_updates.db`，再优先交给 Akashic 值班服务 `watch.events.v1`。值班按章节事件 ID 去重，返回有效编号后插件才确认本地记录。是否通知用户由值班决定。
- 值班只补收提醒时刻起 6 小时内的待处理事件。超过窗口的记录仍可手动查看。远端复核长时间退避时，插件仍每分钟尝试同步本地待处理事件。
- 没有值班服务时，兼容旧版 `eventmail` 和 `wake` 投递流程。两种服务均缺席时，插件继续抓取并保留本地记录，可用 `get_anime_update_alerts` 查看、`acknowledge_anime_update_alerts` 手动确认。
- 启用 `anime_push` 必须配置 AniList Access Token（见上方环境变量表）。
- AniList 与 Bangumi 没有共同稳定 ID。自动匹配只接受唯一严格候选；失败时可用固定配置中的 `media_id_overrides` 明确指定 AniList media ID。
- 缓存、待投递事件和 ACK 保存在同一 plugin-data 目录下的 `anime_updates.db`。关闭 `anime_push.enabled` 不会删除该数据库。

## 设计文档

- [插件 V2 → V3 迁移方案](docs/design/plugin-v3-migration.md)
- [插件契约刷新（跟随 Akashic 插件边界重构）](docs/design/plugin-contract-refresh.md)
- [用户收藏列表设计](docs/design/collection-list.md)
- [收藏查询意图与展示边界](docs/design/collection-query-intent.md)
- [收藏完整与大量查询确认边界](docs/design/collection-query-confirmation.md)
- [追更放送提醒设计](docs/design/anime-update-push.md)

## 开发验证

新版 Akashic 将工具、账本、定时器和设置等接口放在独立的官方插件仓库。
从本仓库运行以下命令，使用 Python 3.13 和 Core 的 `OFFICIAL_REF` 指定的官方插件版本。

```bash
git clone https://github.com/kachofugetsu09/akashic-agent .cache/akashic-agent
git clone https://github.com/kachofugetsu09/akashic-plugins .cache/akashic-plugins
git -C .cache/akashic-plugins switch --detach "$(cat .cache/akashic-agent/OFFICIAL_REF)"
python3.13 -m venv .venv-test
.venv-test/bin/python -m pip install -r .cache/akashic-agent/requirements.txt \
  -r requirements.inprocess.txt -r requirements-dev.txt
AKASHIC_AGENT_ROOT=.cache/akashic-agent AKASHIC_PLUGINS_ROOT=.cache/akashic-plugins \
  .venv-test/bin/python -B -m pytest
.venv-test/bin/ruff check .
```

已有同级仓库时，默认使用 `../akashic-agent` 和 Core 同级的 `akashic-plugins`。
显式指定的源码目录不可用时，测试会直接报错。插件通过 `requirements.inprocess.txt`
声明进程内依赖，安装时由 Core 按当前环境的版本约束解析。

单元测试全部使用假的 HTTP 会话，不访问真实 Bangumi 账户，也不需要 Access Token。

测试分三层：

| 文件 | 覆盖 |
|---|---|
| `tests/test_service.py` 等 | 纯领域逻辑：收藏查询、确认、AniList、事件库、配置解析 |
| `tests/test_target_contract.py` | 契约形状：`docs/design/plugin-contract-refresh.md` 承诺的重构后状态 |
| `tests/test_upstream_contract.py` | 把契约放进**真实宿主**验证（加载器、ServiceKey 身份、工具结果类型） |

### 测试为什么能导入相对导入的 `plugin.py`

`plugin.py` 用 `from .bangumi.…`（宿主把插件注册成包，插件根不在 `sys.path`）。
测试通过 `tests/conftest.py` 注册的伪包 `bangumi_test_plugin` 拿到同样的包身份，
所以测试里写 `from bangumi_test_plugin import plugin`。这与同组织
`akashic-plugins/fitbit-mcp` 的做法一致。
