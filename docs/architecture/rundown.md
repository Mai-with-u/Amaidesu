# 流程单编排机制（Rundown Mechanism）

> 本文档是流程单（Rundown）子系统的权威设计说明。
> 流程单是主播 Agent 的"战略层"轻量形态：导演预写的环节清单（备忘录）叠加超时提醒（闹钟），让一场直播按预定义环节自动获得方向——零观众也能按计划直播，弹幕可打断但始终对齐当前环节。
> 事件表、数据流规则等单一事实源不在此重复，见[事件系统](./event-system.md)与[数据流规则](../conventions/data-flow.md)。

## 设计公理

1. **备忘录 + 闹钟**：流程单不是执行器，是给自驱动 Agent 的参考材料与定时提醒。它不驱动任何循环。
2. **推进权归 Agent**：主播 Agent 是自驱动主体（主体性判据），"何时切换环节"是它自己的决定，通过工具调用表达。系统提供剧本（导演意图）、时间压力（情境注入）、超时提醒（闹钟），不替它按推进按钮。
3. **无调度器**：不存在与 Agent 竞争推进权的外部循环；一切状态变更经唯一边界发生。

## 模块归属

核心位于 `src/agents/streamer/rundown/` 子包（主播 Agent 内部契约，不跨 Agent 共享），工具注册在 `src/agents/streamer/tools/`：

| 文件 | 职责 |
|------|------|
| 数据契约 | 不在本包——已下沉 `src/modules/storage/models/rundown.py`（`Rundown` / `RundownSegment` + 内置默认流程单 `DEFAULT_RUNDOWN`，与存储层共用持久化契约） |
| `rundown_state.py` | 运行时状态：游标 + 计时 + 唯一变更边界 |
| `../tools/rundown_tool.py` | `RundownControlProvider`（注册名 `rundown_control`）：Agent 切换/暂停/恢复环节的工具 |
| 闹钟 | 不在本包——并入 `proactive_trigger.py`，作为一个触发源（`rundown_overdue`） |

存储 CRUD 位于 `src/modules/storage/`（Dashboard 编排页与 Agent 共用的关注点）。

```mermaid
flowchart LR
    subgraph StreamerAgent
        Planner[Planner 决策循环]
        Replier[Replier 表达]
        Tool[RundownControlProvider]
    end
    DB[(SQLite rundowns)] -->|load| State[RundownState<br/>游标+计时·唯一变更边界]
    Default[DEFAULT_RUNDOWN<br/>内置默认] -->|回退| State
    State -->|情境注入| Planner
    State -->|进度快照| Dash[Dashboard]
    Dash -->|goto/pause/resume by=human| State
    Planner -->|"该换环节了"| Tool
    Tool -->|校验+变更| State
    State -->|rundown.changed| Bus[EventBus]
    Watch[超时闹钟<br/>ProactiveTrigger 触发源] -.->|只提醒：已超时| Planner
```

## 数据模型（`src/modules/storage/models/rundown.py`）

Pydantic BaseModel，`extra="forbid"`。

### `RundownSegment`

单个环节：

- `id`：环节唯一标识（流程单内唯一，goto 定位用）
- `title`：环节标题，面向人展示
- `task_description`：给 AI 的目标指引，允许自由发挥（要点类信息并入描述文本，不设独立字段）
- `expected_ms`：预期停留时长（毫秒，`>= 1000`）——只用于进度显示与超时提醒，**不是切换器**
- `min_duration_ms`：最少停留时长（可选）——工具校验下界，防御 Agent 抢跑
- `notes`：备注（可选）——导演直录内容（如参考开场白），直接注入上下文

### `Rundown`

整场流程单：

- `rundown_id`：业务唯一标识（存储主键、配置引用同一 id）
- `title`：标题
- `segments`：环节列表，非空

校验仅三条：环节 `id` 唯一；`min_duration_ms <= expected_ms`；环节 `title` strip 后非空。无分支、无回退字段——"分支"是 Agent 看到情境中的后续环节列表后自行 `goto` 的决定，不是数据结构。

### `DEFAULT_RUNDOWN`

内置默认流程单（包内常量，主题"初次直播·自我介绍"：开场问候 / 自我介绍 / 互动闲聊 / 收尾预告）。当配置未选单、所选 id 不存在或库为空时启用；**虚拟存在，不写库**——用户在 WebUI 建立第一份流程单后自然替代。编辑器"新建"可从它预填。

## 存储

权威存储为 SQLite `rundowns` 表（内容数据归存储，不进配置文件）：

模板元信息在 `rundowns`（一行一单），环节按"凡环节皆行"拆 `rundown_segments` 行表（`seq` 定序，`(rundown_id, seg_id)` 唯一）；DDL 权威在 `src/modules/storage/schema.py`，此处不复制。另有三张流程单域表随 v17 建立：`rundown_instances` / `rundown_instance_segments`（实例时点快照双表，崩溃恢复 + 防模板漂移）与 `rundown_transitions`（append-only 变更事实行）。

- 环节列表经仓储行集组装读写（每单 3-10 环节），写路径事务内整单覆写。
- 实例接线（实例行直写存储 / 崩溃恢复）由流程单运行时切片承担；建表先行。
- TOML 无关：流程单没有文件格式，一律经 WebUI 建立。

## 运行时状态（`rundown_state.py`）

`RundownState` 只回答"现在在哪个环节、整场进度几分之几"，可变字段仅四个：

| 字段 | 含义 |
|------|------|
| `rundown` | 当前流程单（`None` = 未启用） |
| `index` | 当前环节下标（`-1` = 未开始/已结束） |
| `segment_started_at_ms` | 当前环节开始锚点（`None` = 尚未起算） |
| `paused_at_ms` | 非空 = 暂停中（计时冻结） |

`status`（idle / armed / running / paused / done）是派生值，不是状态机枚举。流程单的"场"对齐直播的"场"：`load()` 只装载结构不起算（双锚点保持 `None`，派生为 `armed` 待开播态），`begin()` 在开播时刻（live.started）起算；armed 态被 `goto` / `next` / `append` 实际推进时隐含起算，不发单独事件。提前开机调试不虚涨整场进度。所有方法接受可选 `now_ms`（可注入时钟，测试不依赖 wall clock）。

变更方法（**唯一变更边界**，Agent 工具与 Dashboard 按钮走同一路径）：

| 方法 | 校验 | 副作用 |
|------|------|--------|
| `load(rundown)` | 段非空 | 只装载结构不起算（armed），重置游标 |
| `begin(by)` | 仅 armed；by ∈ {system, human} | 双锚点 = now（armed → running），发事件 |
| `goto(segment_id, by)` | id 存在；已达 `min_duration_ms` | 变更游标 → 发事件 → 置 proactive 信号 |
| `next(by)` | 同上 | 顺序推进 |
| `pause()` / `resume()` | 状态合法 | 计时冻结/恢复 |
| `renew(by)` | 仅 running | 锚点重置到 now、累计暂停清零，本环节重新起算一个完整预期周期 → 发事件 |
| `append_segment(segment, by)` | seg_id 不冲突、环节总数未超上限；by 仅接受 "agent" | 尾部追加环节（游标不动）→ 发事件 |

- 每次变更：校验 → 变更 → emit `rundown.changed` → 置 proactive 信号。人机谁后写谁生效，Agent 下一轮从情境中看到新环节——没有覆盖标志协议。
- 推进历史环形缓冲（最近 50 条：动作 / 环节 / by / 时刻）供 Dashboard 调试页展示"为什么跳到这里"。
- 校验失败不抛异常出边界：返回结构化拒绝原因（含可用环节列表 / 剩余等待时长），进入 Agent 上下文自纠。

## Agent 工具（`rundown_tool.py`）

`RundownControlProvider`（注册名 `rundown_control`），actions：

- `next`：顺序切到下一环节
- `goto(segment_id)`：跳到指定环节（不限方向；情境中列出后续环节供选择）
- `pause` / `resume`：暂停/恢复计时
- `renew`：当前环节重新起算（锚点前移、累计暂停清零，再给一个完整预期周期）
- `append`：新建环节承接后续（尾部追加，游标不动，可随后 `goto` 过去）

约束在变更边界执行（`min_duration_ms` 拒绝、id 存在性拒绝）。成功切换后的新环节开场发言由正常决策链（proactive 信号 → Planner/Replier）现场生成——没有预生成话术。

## 超时闹钟（并入 `proactive_trigger.py`）

环节 `expected_ms` 到期后，闹钟按冷却间隔（`rundown_overdue_interval_ms`，默认值见 `src/agents/streamer/config.py`）置 `rundown_overdue` 信号唤醒一轮 proactive 决策。Agent 醒来看到的情境是"当前环节已超时 X 分钟"，由它自行决定继续、切换或收尾——**只提醒，不执法**。若未来证明需要硬切换，在闹钟处加 `hard_cutoff` 策略直接调 `goto` 即可（预留，不实现）。

## 事件（唯一）

`rundown.changed` / `RundownChangedPayload`：

- `rundown_id`：流程单 id
- `segment_id` / `segment_title`：变更后环节
- `index` / `total`：位置
- `by`：`agent` | `human` | `system`（闹钟兜底硬切换时为 system）
- `at_ms`：变更时刻（Unix 毫秒）

发布者：`RundownState` 变更边界（唯一）。订阅者：Dashboard、事件记录器。

## 与外部组件关系

| 组件 | 关系 |
|------|------|
| `StreamerAgent` | 装配者：setup 时 `rundown_id` → repo 加载（空/缺失回退 `DEFAULT_RUNDOWN`，fail-soft）→ `state.load`；cleanup 无需停任何循环 |
| `Planner` / `Replier` | 每轮获得情境注入：当前环节 n/N、目标、要点、notes、剩余时间、整场进度、后续环节列表 |
| `ProactiveTrigger` | 承载超时闹钟触发源；`rundown_pending` 信号由 rundown.changed 回调置位（工具/仪表盘等变更来源），闹钟另置 `rundown_overdue` 超时信号 |
| `Dashboard` | 编排页：流程单库（列表/复制/删除）+ 编辑器（环节卡片排序+表单）+ 直播控制台（当前环节/进度/手动切换/插入环节）；直播中编辑界面直写 DB |
| 存储 | `rundowns` 表 CRUD（`src/modules/storage/`） |

## 配置

`config/agents.toml` 的 `[agents.streamer]` 段仅一个字段：

```toml
[agents.streamer]
rundown_id = ""   # 空 = 使用内置默认流程单；指向 rundowns 表中的 id
```

## 架构约束

- 运行时内聚 `src/agents/streamer/` 包内（状态在 `rundown/` 子包，工具在 `tools/`），不跨 Agent 共享；数据契约下沉 `src/modules/storage/models/rundown.py`、CRUD 在 `src/modules/storage/`；闹钟复用 ProactiveTrigger，不新建循环组件
- 不新增事件：仅 `rundown.changed` 一个语义域事件（事件表见[事件系统](./event-system.md)）
- 状态变更只经 `RundownState` 变更边界；工具、Dashboard、闹钟兜底皆不绕过
- 闹钟只提醒不执法；硬切换策略留位不实现（YAGNI）
- 情境注入只读 `RundownState`，不订阅主播输出事件（数据流红线）
- 存储失败隔离：DB 不可用时 Agent 以默认流程单或无流程单继续运行，日志记录原因
