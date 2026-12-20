# 快速开始

Amaidesu 是一个 VTuber 直播辅助工具，支持弹幕互动、语音合成、虚拟形象控制等功能。本指南会带你从零走到首次成功运行。

装好之后去哪：

- 只想先跑起来：照第 2 节走完安装与最小配置即可，第 3 节的细节可以以后再回来看
- 要接弹幕 / 语音 / 游戏等更多能力：看 [3.3 可用组件清单](#33-可用组件清单)找对应组件，按 2.5 节的方式启用
- 想了解架构或自己写组件：直接跳到 [6. 下一步](#6-下一步)的文档入口

## 1. 环境要求

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) 包管理器

## 2. 安装步骤

### 2.1 安装 uv（Windows）

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

### 2.2 克隆仓库

```bash
git clone https://github.com/Mai-with-u/Amaidesu.git
cd Amaidesu
```

### 2.3 同步依赖

```bash
uv sync
```

### 2.4 首次运行

```bash
uv run python main.py
```

首次运行会检测 `config/` 目录。目录不存在时，程序按 Schema 自动生成 **七文件配置树**（每文件自带 `[meta].version` 结构版本）：

```
config/
├── agents.toml      # 业务 Agent（[agents] 启用名单 + streamer/minecraft/text_adv/game_2048 子树）
├── collectors.toml  # 采集器（顶层 enabled 名单 + 各采集器子段）
├── tools.toml       # 工具域（[tools] 提供者开关 / disabled_tools / [tools.tasks]）
├── avatar.toml      # 虚拟形象（[avatar.platform] 启用名单 + 各平台成员段 + [avatar.lipsync] 口型共享件）
├── model.toml       # 三层模型结构（[[llm_providers]] / [[llm_models]] / [llm_profiles]）
├── storage.toml     # 存储（顶层 [sqlite]）
└── infra.toml       # 基础设施（[tts] / [subtitle] / [dashboard] / [logging] / [interceptors.*] / [simulator]）
```

生成完毕后程序会打印提示框并 **主动退出**，让你先编辑配置再回来：

```
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
!! 配置文件已在 config/ 目录下自动生成。                    !!
!! 请编辑 config/ 目录下的 .toml 文件，填写必要配置。       !!
!! 修改完成后，请重新运行程序。                           !!
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
```

> 这是 `exit_if_config_created` 行为，避免用占位 API Key 直接跑 LLM、产生无意义的 token 消耗。补完配置后再次 `uv run python main.py` 即可。
>
> 加载管线对结构漂移自动写回（缺键补默认、冗余键清理，写回前生成批次备份到 `config/old/`）；校验失败（类型违约 / 未注册采集器段 / 缺 `[meta].version`）启动期硬错退出。

### 2.5 编辑配置

七文件各自只承担一个域，本节只列首次成功运行所必需的最小集。其他字段保留默认值即可。

#### LLM 配置（必需）

`config/model.toml` 采用 **provider / model / profile 三层结构**：

- `[[llm_providers]]`：定义可复用的 API 连接
- `[[llm_models]]`：登记模型标识与价格
- `[llm_profiles]`：按**用途**组合 provider 与模型列表，支持故障切换；用途为 planner / replier / summary / settle / minecraft / minecraft_builder / vision / simulator / tts / verifier 的封闭集，各成员带缺省种子（全新安装不配置也可用）

```toml
# config/model.toml
[[llm_providers]]
name = "deepseek"            # provider 唯一名称（被 llm_models 的 api_provider 引用）
client_type = "openai"       # 客户端类型
base_url = "https://api.deepseek.com"
api_key = "sk-your-key"      # 填入你的 API Key（留空会用 sk-dummy 并警告）

[[llm_models]]
name = "deepseek-chat"              # 模型唯一名（被 model_list 引用）
model_identifier = "deepseek-chat"  # 传给 API 的 model 字段
api_provider = "deepseek"           # 关联上方 provider

[llm_profiles.planner]              # 规划器（质量敏感）
model_list = ["deepseek-chat"]

[llm_profiles.planner.selection_strategy]
name = "sequential"

[llm_profiles.replier]       # 回复器
model_list = ["deepseek-chat"]
temperature = 0.7
```

> ⚠️ **注意** `config/` 目录已在 `.gitignore` 中忽略，`model.toml` 中的 API Key **不会提交到仓库**。当前实现不读取环境变量，请直接在 `config/model.toml` 中填写明文 Key。

#### 启用 Agent（必需）

`config/agents.toml` 控制哪些业务 Agent 启动。首次推荐只开 `streamer`（主播 Agent），等跑通后再加游戏 Agent。

LLM profile 用途名由装配期固定（Planner→planner、Replier→replier），不作为配置字段。

```toml
# config/agents.toml
[agents]
enabled = ["streamer"]

# 可选：自定义子段（全部字段均有默认值，留空走默认即可）
[agents.streamer]
# [agents.streamer.persona]   # 人设（bot_name / personality / ...）
# [agents.streamer.proactive] # 主动发言（enabled 默认 true）
```

游戏 Agent 是独立顶级配置段，启用即在 `enabled` 列表加名。当前可用：

- `text_adv`：文字冒险示例，零依赖开箱可玩
- `game_2048`：2048 对局示例，Agent 自任棋局宿主
- `minecraft`：需 MCP 服务器，Agent 私有 MCP 配置在 `[agents.minecraft.mcp]`（位置即归属），完整用法见 [Minecraft Agent 使用指南](guides/minecraft-agent.md)

```toml
[agents]
enabled = ["streamer", "text_adv"]
```

`text_adv` 的完整用法（含必须开启的 `[tools.vision]` 前置依赖与典型直播流程）见[文字冒险 Agent 使用指南](guides/text-adv-agent.md)。

#### 启用采集器

采集器配置宿主是 `config/collectors.toml`（顶层 `enabled` 名单驱动装配）。默认只启用"控制台输入"，零依赖就能对话。

Minecraft 的注意流 `maicraft_attention` 与聊天流 `maicraft_chat` 是 Minecraft Agent 的附属采集器，随 `agents.enabled` 里的 `minecraft` 一同开关。

它们不在这里配置，游戏未运行时空转、无感：

```toml
# config/collectors.toml
enabled = ["console_input"]          # 仅启用控制台输入
# enabled = ["console_input", "bili_danmaku"]  # B 站 legacy 弹幕（需填 room_id；未在维护）
# enabled = ["console_input", "bili_danmaku_official"]  # B 站官方弹幕（需填 id_code/app_id/access_key）
# enabled = ["console_input", "bili_danmaku_laplace"]   # LAPLACE Event Bridge（需 leb-server 或 Event Fetcher bridge mode，见 guides/laplace-bridge.md）
# enabled = ["console_input", "stt"]     # 语音转写（需 iflytek 配置）

# 各采集器的具体配置 = 同名子段（由该采集器包内 ConfigSchema 校验，缺键自动补默认）
[console_input]
user_id = "console_user"
user_nickname = "控制台"
```

跑通后再按需启用其他采集器，完整字段含义见各 Collector 模块包内的 `ConfigSchema`。

#### 启用渲染输出（可选）

字幕 / 虚拟形象 / OBS 等渲染输出各有装配入口：

- 虚拟形象：`config/avatar.toml` 的平台名单，决定哪家平台接收面捕合成器的逐帧数据与主播的动作
- OBS：`config/tools.toml` 的提供者开关
- 字幕：`config/infra.toml` 的 `[subtitle]` 段
- **TTS 是基础设施**：不在工具池，由 `config/infra.toml` 的 `[tts]` 段独立控制。
  `enabled = true` 即主播每句话自动合成播出，`provider` 单选引擎，详见 [ADR-007：TTS 基础设施管线](decisions/007-tts-infrastructure-pipeline.md)

```toml
# config/avatar.toml —— 虚拟形象平台启用（名单成员 = 接收面捕合成器的逐帧驱动，不向 LLM 提供工具）
[platform]
enabled = ["vts"]                    # 合法名: vts / warudo / vrchat / expression_sheet

# config/infra.toml —— TTS 基础设施
[tts]
enabled = true                       # 开启后主播每句话自动合成播出
provider = "gptsovits"               # 引擎选择（edge_tts/gptsovits/voicebox/omni_tts）
```

### 2.6 再次运行

```bash
uv run python main.py
```

也可以先用 `--dry` 仅验证装配（构造组件但不进入主循环）：

```bash
uv run python main.py --dry
```

成功启动后，控制台采集器会等待你输入文字；输入后由 Streamer Agent 决策并回复，日志里能看到事件流与 LLM 调用。

## 3. 配置说明

### 3.1 主要配置段（七文件 ↔ 顶层段权威表）

| 配置文件 | 顶层段/键 | 说明 |
|---------|--------|------|
| `agents.toml` | `[meta]` / `[agents].enabled` / `[agents.<name>]` | 业务 Agent 启用与子树配置 |
| `collectors.toml` | `enabled` + 各采集器同名段 | 采集器名单驱动装配；子段由包内 ConfigSchema 校验 |
| `tools.toml` | `[tools]` | 提供者开关 + `disabled_tools` + 任务与健康管理段 |
| `avatar.toml` | `[avatar.platform]` / `[avatar.platform.<名>]` / `[avatar.lipsync]` | 虚拟形象平台名单、各平台成员段与口型共享件 |
| `model.toml` | `[[llm_providers]]` / `[[llm_models]]` / `[llm_profiles.<用途>]` | 三层模型结构；十用途 profile（封闭集，缺省种子兜底） |
| `storage.toml` | `[sqlite]` | SQLite 连接（db_path / busy_timeout_ms） |
| `infra.toml` | `[tts]` / `[subtitle]` / `[dashboard]` / `[logging]` 等 | 基础设施段集（hot 段：写后即时重载） |

补充说明：

- `tools.toml` 的提供者开关覆盖 `[tools.studio.*]` / `[tools.vision]` / `[tools.mcp]` / `[tools.web.*]`；另有 `[tools.tasks]` 与 `[tools.health]`
- `model.toml` 的十用途 profile：planner / replier / summary / settle / minecraft / minecraft_builder / vision / simulator / tts / verifier
- `infra.toml` 全段清单：`[tts]` / `[subtitle]` / `[events]` / `[interceptors.*]` / `[agent_supervisor]` / `[dashboard]` / `[logging]` / `[diagnostics]` / `[simulator]` / `[clipping]` / `[maigo_sync]` / `[prelive]` / `[maibot_sync]`
- `agents.toml` 的 streamer 子树含 persona / context / proactive / background / command 等段

> 字段权威定义在 `src/modules/config/*_schemas.py`；修改后加载管线自动写回补齐默认值；每文件 `[meta].version` 独立递进。

### 3.2 组件类型

| 类型 | 职责 | 代码位置 | 配置入口 |
|------|------|---------|---------|
| **采集器（Collector）** | 世界→系统的入口：把弹幕、语音、控制台等外部数据标准化、推事件 | `src/modules/collectors/` | `collectors.toml`（`enabled` 名单 + 同名子段） |
| **业务 Agent（Agent）** | 拥有内部状态与工具的主循环体；订阅事件、决策、调用工具 | `src/agents/` | `[agents]` + `[agents.<name>]` |
| **工具（Tool）** | 单一能力契约（ToolSpec + BaseToolProvider / as_tool_impl），由 Agent 在决策时按需调用 | `src/modules/tools/` | `tools.toml` 提供者开关与子配置 |

> 渲染输出（字幕 / 虚拟形象 / OBS 等）的装配入口不统一：
>
> - OBS 等能力以 **Tool Provider** 的形式注册，开启对应开关后工具进入可见集
> - 虚拟形象平台只接收面捕合成器的逐帧数据与 `avatar_act` 的动作，不注册 LLM 工具
> - 字幕由 `infra.toml` 的 `[subtitle]` 段驱动
> - **TTS 是例外**——语音是基础模块，不在工具池内，位于 `src/modules/tts/`，由 `config/infra.toml` 的 `[tts]` 段驱动装配
>
> 装配细节：`build_tts_infrastructure` 按 `[tts].provider` 单选构造引擎实例注入 StreamerAgent，开启后主播每句话自动播出。
>
> 详见 [GPT-SoVITS 语音服务部署](guides/gptsovits.md)、[组件开发指南](guides/component/README.md) 与 [ADR-007：TTS 基础设施管线](decisions/007-tts-infrastructure-pipeline.md)。

### 3.3 可用组件清单

完整字段含义见 [架构总览](architecture/v2-architecture.md)；本节列出当前已落地的组件名。

#### 采集器（`SUPPORTED_COLLECTORS`，即注册表在册名单）

源：`src/modules/collectors/factory.py`

| 名称 | 用途 | 关键子配置 |
|------|------|-----------|
| `console_input` | 控制台输入（开发测试，零依赖） | `user_id` / `user_nickname` |
| `bili_danmaku` | B 站 legacy 弹幕（轮询；未在维护，可用性未知） | `room_id` / `poll_interval` |
| `bili_danmaku_official` | B 站官方长连弹幕 | `id_code` / `app_id` / `access_key(_secret)` / `api_host` |
| `bili_danmaku_laplace` | LAPLACE Event Bridge 弹幕（client 角色连 leb-server 或 Event Fetcher bridge mode） | 包内 ConfigSchema（url / token / room_id / 事件开关） |
| `stt` | 语音转文字（讯飞 ASR + VAD） | 包内 ConfigSchema（iflytek_asr / vad / audio） |
| `live_frame` | 直播画面帧采集（OBS WebSocket 取帧，主播每次决策可见最新画面，见 [ADR-041：直播画面帧流](decisions/041-live-frame-stream.md)） | 包内 ConfigSchema（OBS 连接 / 采样参数） |

Agent 附属采集器（不在上表、不进 `collectors.toml`，随所属 Agent 开关，名单见 `src/modules/agents/companions.py`）：

| 名称 | 所属 Agent | 用途 | 配置 |
|------|-----------|------|------|
| `maicraft_attention` | `minecraft` | 游戏注意流：观察 Minecraft 身体遭遇（挨打/死亡/换维度等），分类叙事化后发布 | 连接取 `[agents.minecraft.mcp]`；`events_wait_ms` / `events_retry_interval_ms` |
| `maicraft_chat` | `minecraft` | 游戏聊天流：把 Minecraft 里其他玩家的聊天与服务器系统消息转给主播 | 同上 |

> `maicraft_chat` 不收 AI 自己说的话；私聊会标出来，主播不念原话。

#### 业务 Agent（`SUPPORTED_AGENTS`）

源：`src/modules/agents/factory.py`

| 名称 | 用途 | 关键子配置 |
|------|------|-----------|
| `streamer` | 主播 Agent（Planner ReAct 决策循环 + Replier 回复器） | `[agents.streamer]` 子树（persona / context / proactive / background / command / word_filter） |
| `minecraft` | 游戏 Agent（MCP 工具玩 Minecraft，事件驱动 ReAct） | `[agents.minecraft]`（[包内配置 Schema](../src/agents/minecraft/config.py)） |
| `text_adv` | 游戏 Agent（文字冒险示例，零依赖开箱可玩） | `[agents.text_adv]` |
| `game_2048` | 游戏 Agent（2048 对局宿主，主播直接调工具遥控落子） | `[agents.game_2048]` |

#### 工具（按族列举，代表工具名）

工具注册走 `src/modules/tools/registry.py` 的 `ToolRegistry`。StreamerAgent 自带三个工具，均只对 `streamer` Agent 可见：

- `streamer_reply`：发言出口
- `rundown_control`：流程单推进（随 rundown 注册项）
- `memory_recall`：回忆她说过的台词、场次档案与答应过的事

主动发言判定与观众 `/命令` 解析是代码直连的内部件，不是工具。其他族系需要启用对应 `[tools.<pack>]` 包才会注入。

| 工具包（`[tools.<pack>]`） | 代表工具 | 说明 |
|----------------------------|---------|------|
| `vision` | `vision_look_at_screen` | 屏幕感知（mss 多显示器抓屏 + 可选区域 + VLM 转文本） |
| `avatar`（`avatar.toml` 平台名单，非 tools 包） | `avatar_act` / `avatar_list_actions` | 虚拟形象动作族（四平台统一走面捕合成器；平台名只决定谁接收逐帧数据，不提供平台工具） |
| `studio.obs` | `obs_switch_scene` | 演播控制族（由 `[tools.studio.obs].enabled` 分类开关装配） |
| Streamer 自带 | `streamer_reply` / `rundown_control` / `memory_recall` | 主播自有工具（开 `streamer` 即生效；`rundown_control` 随 rundown 注册项声明） |
| `framework`（AgentControl） | `framework_delegate` / `framework_task_status` | 框架级委派与任务状态查询（随任一 Agent 启用生效） |
| `game` | （由具体游戏 Agent 注入） | 游戏专属推进工具（如 text_adv 的选单推进） |
| `external` | （预留） | 外部工具源（MCP 桥接经 `[tools.mcp]` 启用） |

### 3.4 事件拦截器

"防刷屏 / 相似文本合并"由 **EventBus 全局事件拦截器**承担，默认开启，作用于弹幕流（`room.message.*` 事件）。`infra.toml` 里对应两段：

```toml
# config/infra.toml
[interceptors.rate_limit]
enabled = true                # 限流：单用户与全局窗口
global_rate_limit = 100       # 全局每秒上限
user_rate_limit = 10          # 单用户窗口内上限
window_size = 60              # 窗口大小（秒）

[interceptors.similar_filter]
enabled = true                # 相似文本合并（防复读机）
similarity_threshold = 0.85
time_window = 5.0             # 时间窗（秒）
min_text_length = 3
cross_user_filter = true
```

拦截器返回 `None` 即丢弃事件。开发新拦截器见 [事件系统 - 事件拦截器](architecture/event-system.md#事件拦截器interceptor)。

## 4. 常用命令

### 4.1 运行应用

```bash
# 正常运行
uv run python main.py

# 调试模式（显示 DEBUG 级别日志）
uv run python main.py --debug

# 过滤日志（只显示指定模块/类名）
uv run python main.py --filter EdgeTTSProvider SubtitleService

# 仅验证装配（构造组件但不进入主循环，适合冒烟测试）
uv run python main.py --dry
```

### 4.2 代码质量

```bash
# 运行测试
uv run pytest tests/

# 代码检查
uv run ruff check .

# 代码格式化
uv run ruff format .

# 自动修复
uv run ruff check --fix .
```

### 4.3 包管理

```bash
# 添加依赖
uv add package-name

# 移除依赖
uv remove package-name
```

### 4.4 Web Dashboard

项目内置 Web 管理界面，**有两种独立运行模式**：

| 端口 | 模式 | 前置条件 | 访问入口 | 适合场景 |
|------|------|---------|---------|---------|
| **60214** | 生产模式 | 需先 `pnpm run build` 生成 `dashboard/dist/` | http://127.0.0.1:60214 | 最终部署 / 单进程启动 |
| **60315** | 开发模式 | 需同时运行后端（60214） | http://localhost:60315 | 前端开发 / HMR 热更新 |

#### 方式一：生产模式（单进程）

```bash
cd dashboard && pnpm run build   # 首次或前端改动后执行一次
uv run python main.py           # → 浏览器访问 http://127.0.0.1:60214
```

**注意** 未执行 `pnpm run build` 时，60214 仅提供 API（GET / 返回 JSON 提示），不会显示 WebUI。

#### 方式二：开发模式（双进程）

```bash
# 终端 1：启动后端
uv run python main.py           # → 后端运行在 http://127.0.0.1:60214

# 终端 2：启动 Vite 开发服务器
cd dashboard
pnpm install                     # 首次安装依赖
pnpm run dev                     # → Vite 启动在 http://localhost:60315
# 浏览器访问 http://localhost:60315（不是 5173、不是 60214）
```

**开发模式说明**

- Vite 自动代理 `/api` 和 `/ws` 请求到后端 60214
- 修改 `dashboard/src/**` 下文件后浏览器自动热更新（无需刷新）
- 修改后端 Python (`src/**/*.py`) 或配置文件 (`config/*.toml`) 需要重启主程序
- 只跑 `pnpm run dev` 而不跑主程序，WebSocket/API 会无法连接

**安全提示**

WebUI 是管理面（开播、收播、删场次、重启等操作），无鉴权层，安全只靠网络绑定。生产模式后端默认只绑本机回环（`config/infra.toml` 的 `[dashboard].host = "127.0.0.1"`）；开发模式的前端由 Vite 拉起，`dashboard/vite.config.ts` 里 `server.host = true` 监听全部网卡——局域网设备可达，且它经 `/api`、`/ws` 代理把后端一并暴露出去。请只在本机或可信局域网内使用，需要调整绑定地址时改上述两处配置。

#### 配置选项（`config/infra.toml`）

```toml
[dashboard]
enabled = true                                      # 是否启用 Dashboard
host = "127.0.0.1"                                  # 监听地址
port = 60214                                        # 监听端口（被占用时自动回退 port+1..+9，开发模式不回退）
cors_origins = ["http://localhost:60315", "http://127.0.0.1:60315"]  # 允许的跨域来源
max_history_messages = 1000                         # WebSocket 推送的最大历史消息数
websocket_heartbeat = 30                            # WebSocket 心跳间隔（秒）
auto_open_browser = true                            # 启动时自动打开浏览器（生产模式生效）
dev_mode = false                                    # 开发模式（通常由 CLI --dev-webui 启用）
vite_dev_port = 60315                               # Vite 开发服务器端口（与 dashboard/vite.config.ts 保持一致）
```

#### 功能特性

- **直播控制台**：直播中编排（环节进度 / 手动切换 / 插入环节）、主播决策测试
- **观众**：观众列表（搜索 / 排序 / 分页）、单观众档案（对话交织）、互动分析
- **采集器 / Agent / 工具页**：组件启停与健康状态、工具提供者开关与故障重连
- **事件流 / 日志**：实时事件流（`/ws` 推送，可按类型过滤）与运行日志
- **流程单工作台**：流程单库编辑，支持开播前预挂（装载后待开播，开播自动起算），直播中编辑界面直写数据库
- **观众模拟器**：模拟观众消息（弹幕/礼物/SC）生成与录制回放，支持未开播调试与彩排场演练
- **LLM 用量 / LLM 历史**：token 用量统计、命中率与趋势图表、请求级 prompt 明细
- **配置在线编辑**：在线修改配置并经统一管线写回（infra 段即时重载，其余待重启）
- **更新日志**：侧边栏左下角版本号点击查看

## 5. 快速验证

启动后，你应该能在日志里依次看到这些关键行（措辞与代码一致；N / M / T 随启用的组件与注册的事件数变化）：

```
[Info] 配置验证通过（v2 6-file tree 存在性 + 类型检查）
[Info] 所有必要的配置文件已存在。继续正常启动...
[Info] 初始化存储（SQLiteDatabase）...
[Info] 初始化 LLM 服务...
[Info] 已创建 LLM 服务实例
[Info] 初始化事件总线...
[Info] SessionStampInterceptor 已注册（场次归属单点注入）
[Info] RateLimitInterceptor 已注册（[interceptors.rate_limit]）
[Info] SimilarFilterInterceptor 已注册（[interceptors.similar_filter]）
[Info] 事件历史记录器已启动
[Info] 初始化 CollectorManager（src/modules/collectors/）...
[Info] CollectorManager 已启动（N 个 Collector）
[Info] 初始化 AgentManager（src/agents/）...
[Info] 核心工具包已绑定: 成功 N/M（尝试装配数）…
[Info] AgentManager 已启动（N 个 Agent）
[Info] ToolRegistry 就绪（N 个工具已注册）
[Info] 核心事件注册完成，共 N 个事件
[Info] 应用程序正在运行。按 Ctrl+C 退出。
```

控制台采集器处于待命状态：在终端里直接敲一条消息，应该能看到 Streamer Agent 经过 Planner → Replier 处理后输出回复，并在日志里留下 `reply_tool` 调用与 LLM 调用记录。

如果看到错误信息，按顺序排查：

1. **API Key 没填**：`config/model.toml` 里 `[[llm_providers]].api_key` 是否仍是 `sk-dummy` 或占位符
2. **网络问题**：是否能直连 `base_url`；需要代理的话配环境变量 `HTTP_PROXY` / `HTTPS_PROXY`
3. **配置文件格式错误**：检查 `config/*.toml` 里是否有未配对的引号、缩进是否合法
4. **采集器缺失依赖**：启用 `stt` / `bili_danmaku_official` 前请先填好对应子配置（id_code / appid / api_key 等）

## 6. 下一步

- 了解架构设计：[架构总览](architecture/v2-architecture.md)
- 学习开发规范：[开发规范](../AGENTS.md#代码约定)
- 写一个自己的组件（Collector / Agent / Tool / 拦截器）：[组件开发指南](guides/component/README.md)

---

### 已知限制

- **TTS 是基础模块**（基础设施，不在工具池内）：在 `config/infra.toml` 的 `[tts]` 段设 `enabled = true` 后，主播每句回复自动合成播出。
  引擎由 `provider` 选择：默认 `gptsovits` 需本地服务在跑；无本地服务可用 `edge_tts`，仅需网络。
- **字幕 / 虚拟形象 / OBS 等渲染工具**走装配开关：avatar.toml `[avatar.platform].enabled` 名单与 `[tools.studio.obs].enabled` 控制虚拟形象与演播装配。
  字幕由 `[subtitle]`（infra 段）驱动。
- **控制台交互**已可用；弹幕采集、屏幕识别、语音转写需对应第三方凭据（id_code / appid / VLM API Key 等）。
- 完整字段定义在 `src/modules/config/*_schemas.py`；本指南只覆盖"首次跑通"的最小集。
