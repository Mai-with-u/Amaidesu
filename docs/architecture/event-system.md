# 事件系统

Amaidesu 采用**发布-订阅（Pub/Sub）模式**构建事件驱动架构，EventBus 是组件间松耦合通信的唯一通道，内部分为两条职责清晰的通道：**拦截管道**（有序、可改可拦）与**订阅广播**（并发、互不影响）。

> **架构版本**：本文档对应 v2 **语义域事件**（无三阶段 Input/Decision/Output 概念）。命名规范详见 [事件命名](../conventions/event-naming.md)。

## 目录

- [架构概述](#架构概述)
- [核心组件](#核心组件)
- [核心 API](#核心-api)
- [通配订阅（AMQP topic 风格）](#通配订阅amqp-topic-风格)
- [事件事实表与拓扑](#事件事实表与拓扑)
- [WS 类型规则](#ws-类型规则)
- [事件载荷类型](#事件载荷类型)
- [语音播放链时序契约](#语音播放链时序契约)
- [事件注册机制](#事件注册机制)
- [事件拦截器（Interceptor）](#事件拦截器interceptor)
- [边界规则](#边界规则)
- [时间字段约定](#时间字段约定)
- [使用示例](#使用示例)

---

## 架构概述

一条事件从发布到消费经过两段彼此独立的机制：

1. **拦截管道**（有序）：emit 后、分发前，事件依次过拦截器链（按显式 `priority` 升序）。拦截器可净化/修改 payload，返回 `None` 即丢弃事件——一次拦截，所有订阅者共享净化后的结果。
2. **订阅广播**（并发）：匹配到的所有订阅者以独立任务并发执行，完成顺序不定；一个订阅者抛异常被计数并写日志，不影响其他订阅者。订阅者之间**没有顺序语义**（有序处理只属于拦截管道）。

```mermaid
flowchart LR
    subgraph 世界接入
        IC[采集器<br/>bilibili / console / stt]
    end

    subgraph EventBus
        PIPE[拦截管道<br/>限流 → 相似过滤 → 场次盖章]
        FAN[订阅广播<br/>并发扇出、互不影响]
    end

    subgraph Agent
        AG[StreamerAgent]
    end

    subgraph 只读观察者
        OB[EventRecorder（订阅 #） / Broadcaster / Widget]
    end

    IC -->|emit room.message.*| PIPE
    PIPE --> FAN
    FAN -->|精确订阅| AG
    FAN -->|订阅 # 全部| OB
    AG -->|emit planner.decision/verdict<br/>streamer.stage/speech| PIPE
```

组件间数据流与边界硬约束（采集器不订阅下游结果、Agent 内部件不注册为工具等）见 [数据流与边界规则](../conventions/data-flow.md)。

---

## 核心组件

| 组件 | 文件位置 | 职责 |
|------|----------|------|
| **EventBus** | `src/modules/events/event_bus.py` | 事件总线核心：emit / on / off、精确 + 通配匹配、拦截器链、统计 |
| **事件注册表** | `src/modules/events/registry.py` | `@register_event` 装饰器 + `EVENT_REGISTRY` + 启动一致性硬检查 |
| **CoreEvents** | `src/modules/events/names.py` | 事件名常量（具名 + 通配占位符，全集以该文件为准） |
| **Payloads** | `src/modules/events/payloads/*.py` | 事件载荷类型（Pydantic，按语义域分包） |
| **EventInterceptor** | `src/modules/events/interceptors/*.py` | 拦截管道（限流 / 相似过滤 / 场次盖章） |
| **EventHistoryRecorder** | `src/modules/events/event_recorder.py` | 事件记录器：订阅 `#`（全部事件）写内存环形缓冲 |
| **EventBroadcaster** | `src/modules/dashboard/websocket/broadcaster.py` | Dashboard WS 广播（订阅清单见事实表） |

### 模块结构

目录结构与各文件职责以代码为唯一事实源（`src/modules/events/`，文件级职责见各模块 docstring）；上面表格列的是七个核心组件，其余都是它们的支撑件（拦截器链、各语义域 Payload 分包）。

---

## 核心 API

### 发布事件（emit）

```python
await event_bus.emit(
    event_name: str,          # 事件名称（语义域命名）
    data: BaseModel,          # Pydantic Model 实例（自动 model_dump）
    source: str = "unknown",  # 事件源（通常是发布者类名）
)
```

- emit **立即返回**：订阅者在后台任务中并发执行，发布方不等待完成
- **只接受 Pydantic Model**：其他类型直接 `TypeError`
- **判别一致性校验**：payload 类声明 `_DISCRIMINANT_FIELD` 时（`RoomMessagePayload.message_type` / `GamePayload.event_type`），事件名末段必须等于判别字段值，不符即 `ValueError`——同族多注册的 payload 挂错事件名在发布期暴露

### 订阅事件（on）

```python
event_bus.on(
    event_name: str,   # 精确名 或 通配 pattern（如 "tool.result.#"）
    handler: Callable, # **必须是 async def**（同步函数注册时直接 TypeError）
    model_class: Type, # Payload 类型（必填；通用消费者用 OpenPayload 保留全部字段）
)
```

订阅者契约：并发执行、互不影响。一个订阅者抛异常时，其他订阅者照常执行，异常写 ERROR 日志（每个订阅者的 `HandlerWrapper` 上另有 `error_count` / `last_error` 记录）。**没有 priority、没有顺序**——有序处理属于拦截器。

### 取消订阅（off）

```python
event_bus.off(event_name: str, handler: Callable)
```

通配 pattern 订阅可直接 `off("tool.result.#", handler)` 移除（pattern 是 `_handlers` 的字典键）。

### 生命周期与统计

```python
await event_bus.cleanup(timeout: float = 5.0, force: bool = False)
stats = event_bus.get_stats(event_name)      # emit_count / listener_count
event_bus.reset_stats(event_name=None)
```

> 统计键是**真实 emit 的 event_name**（与通配 pattern 解耦）：`tool.result.#` 通配订阅不影响 `tool.result.speak` 的独立统计。

---

## 通配订阅（AMQP topic 风格）

通配匹配采用 **AMQP topic 风格**：`*` 匹配恰好一个词段，`#` 只能放在末尾并匹配零或多个剩余词段。仅订阅名含 `*` / `#` 时启用通配路径，纯字面量名走精确匹配（无额外开销）。

### 语义

| 通配符 | 行为 | 示例 |
|--------|------|------|
| `*` | 消耗**恰好 1 个** dot-separated token（单层） | `room.*` 匹配 `room.message`，**不**匹配 `room.message.danmaku` |
| `#` | **仅在 pattern 末尾**有效，消耗 **≥0 个**剩余 token（多层，可匹配空） | `tool.result.#` 匹配 `tool.result`、`tool.result.speak`、`tool.result.a.b.c` |
| `#`（独立） | 无前缀，匹配一切 | `#` 匹配 `anything.you.want`（事件记录器用它订阅全部事件） |

### 匹配示例

| Pattern | 匹配 | 不匹配 |
|---------|------|--------|
| `room.*` | `room.message` | `room.message.danmaku`（`*` 只消耗 1 个 token） |
| `tool.result.#` | `tool.result`、`tool.result.speak`、`tool.result.a.b.c` | `tool.x.speak`（前缀不匹配） |
| `room.message.#` | `room.message.danmaku` 等所有子类 | `room.control`（前缀不匹配） |
| `room.message.danmaku`（精确） | `room.message.danmaku` | `room.message.gift`（字面量逐字符相等） |

**匹配到的所有订阅者并发执行，无排序**：精确与通配、通配与通配同时命中时没有先后语义。

---

## 事件事实表与拓扑

> **单一事实源**：所有事件名（具名 + 通配占位符）以 `src/modules/events/names.py` 的 `CoreEvents` 常量为唯一权威定义。`CoreEvents.get_all_events()`（或 `CoreEvents.ALL_EVENTS`）枚举全部具名事件；启动期 `ensure_registry_consistency()` 守护 `EVENT_REGISTRY` 与 `CoreEvents` 具名事件集合完全一致——漂移在启动期暴露，拒启。Payload 类与字段语义写在 `src/modules/events/payloads/*.py` 与 `CoreEvents` 常量 docstring 里，以代码为准。

事件名清单 / 发布者 / 订阅者拓扑**在代码里一查便知**，本节不再手抄：

- **事件名 + Payload + 字段语义**：`src/modules/events/names.py` 的 `CoreEvents` 常量与 `src/modules/events/payloads/*.py`
- **发布拓扑**：`grep -rn "event_bus.emit(" src/`
- **订阅拓扑**：`grep -rn "event_bus.on(" src/`（每个 `on(...)` 即一处订阅关系；只读观察者订阅 `CoreEvents` 中的通配常量一站式监听）

查代码查不出来的关键约定（散落各处，列出防遗忘）：

- **`room.message.enter`**：规划器不消费（仅只读观察者 / 进房统计）
- **`room.state.watched_count`**：状态子层（非行为流），不落明细表——主播侧 RoomState 承接为内存快照，经后台循环写 `live_sessions.audience_total`。数据源是 B 站 WATCHED_CHANGE 推送（累计观看人次，UV 口径）；open-live 协议无"当前在线人数"推送，`live_sessions.viewer_count` 暂无数据源、维持 0
- **`rundown.changed`**：唯一变更边界（工具 / Dashboard / 编辑界面直写 / 装配层 load，四路同径），触发动作涵盖 load / goto / next（含 finish）/ renew / append / pause / resume；`by` 区分 agent/human/system；finish 时 `segment_id=""` 且 `index==total`；直写后游标重置时 `index==-1`
- **`tts.utterance.*`**：终点广播，消费者不得触发新一轮决策（防环；与 TTS 是否启用正交）
- **`tts.utterance.sentence_boundary`**：发布时机与载荷语义见[语音播放链时序契约](#语音播放链时序契约)
- **`streamer.speech`**：业务信号，与 TTS 启用正交；`utterance_id` 与 `tts.utterance.*` 共用关联键；`emotion` + `emotion_intensity` 必选（生产者保证必有值），面捕合成器订阅它，等这句开始播放（`tts.utterance.started`）时让表情浮现
- **`tool.result.<tool_name>`**：事件名 emit 时动态填（`ToolSpec.result_event` 可定制）；工具执行完成即广播（无论成败）
- **`live.wrapup.started` / `live.wrapup.cancelled`**：进入/取消"准备下播"（运营发起后、由主播自行收尾并结束场次的阶段）。唯一发布方是 `LiveSessionManager`（与 `live.started` / `live.ended` 同源）；主播 Agent 订阅后各触发一轮强制决策。两事件字段相同，一类多注册 + 判别字段 `action`（started / cancelled）。场次结束时准备下播状态随之清零，结束事实仍走 `live.ended`（载荷带 `in_wrapup` 标记结束那一刻是否处于准备下播中）
- **`live.prelive.changed`**：候场倒计时的状态变更（开始 / 调整时长 / 切维护 / 恢复 / 转正式 / 取消）。发布方是 `PreliveCoordinator`；候场不建正式场次，载荷没有 `live_session_id`，`action` 不参与事件名判别。见 [ADR-089：开播前候场倒计时与直播中临时维护](../decisions/089-prelive-countdown-and-maintenance.md)
- **`live.maintenance.started` / `live.maintenance.ended`**：直播中临时维护的进入与结束。发布方是 `PreliveCoordinator`；主播 Agent 订阅后暂停/恢复决策（恢复轮带一句现场说明）。一类多注册 + 判别字段 `action`，载荷带场次主键；候场中的维护不广播这两条，只发 `live.prelive.changed` 的 maintenance 动作
### 游戏侧事件的边界语义

游戏侧在主族（`game.milestone` 等单层名）之外有五条独立事件，各自的发布方、订阅方与命名理由如下。共同背景：`game.*` 单层通配是游戏 Agent 的低频里程碑通道（落 `game_events` 表、进主播参考的短名单有上限，见存储侧代码），下面这些高频或私密的事件用三层名与它分开，避免混层。

**`game.body.*`**（判别字段 `kind`：attacked / attack_ended / died / respawned / reflex_started / reflex_finished / dimension_changed / need_unhandled / unknown）

- 发布方是 `maicraft_attention` 采集器：它常驻长轮询 Mod 的任务事件流，**分类**后只把"值得向观众叙述的遭遇"转成事件——血量数值、坐标、游标这类遥测留在上游（主播要时用工具直读）。分类表与摘要生成在 `src/agents/minecraft/attention_matrix.py`
- 未知上游类型归 `unknown` 并保留 `source_event_type`，所以事件名不随上游漂移
- 订阅方用 `CoreEvents.GAME_BODY_WILDCARD`（`game.body.#`）一站式监听
- 事件说到某位玩家时带 `player_uuid` / `player_name`：肢体动作是冲它做动作的人，主播据此推他的玩家线索；跟随状况是它跟着的人，只透传，主播不推线索

**`game.chat.received`**（`kind` = `player` / `system`）：游戏里别人说的话

- 发布方是 `maicraft_chat` 采集器：它常驻长轮询 Mod 的聊天事件流（`events(topic=chat)`），按流编号与游标找出新消息转出；AI 玩家自己说的话 Mod 已经滤掉
- 私聊标 `private`：主播只拿它做决定，不交给回复器、不在直播里念出或转述；`content` 是不可信的外部原话，不带任何授权
- 没有发言人 UUID 的"玩家消息"，名字只是聊天栏上显示的：显示名就是角色自己时，它是模组借角色名义发的机器消息（如车万女仆在女仆死后发的坐标），Mod 改记为系统消息并标出借的名字；显示名是别人时照记为玩家消息。两种都在 `note` 里附一句归属说明，主播侧写在发言人后面
- `mentions` 是消息里点到的实体（名字、类型、游戏里的唯一编号，按出现先后），`message_key` 是消息模板编号（Minecraft 的翻译键）：Minecraft Agent 据此认出死亡播报里死的是生物名册里哪一只，再以 `game.milestone` 讲给主播
- 主播侧把它们放进【游戏里的聊天】参考段：玩家聊天促发一轮决策，系统消息只作参考
- 存储侧的游戏玩家落库器只把游戏公屏上玩家说的话落进 `game_chat`：带 UUID、`sender_online` 核对过的发言人才建玩家（私聊、系统消息不落库，见 [ADR-075：游戏里的人](../decisions/075-game-players-by-uuid.md)）
- 订阅用 `CoreEvents.GAME_CHAT_WILDCARD`（`game.chat.#`）

**`game.place.noted`**（`kind` = `remembered` / `forgotten` / `near` / `left`）：游戏里一个记住的地点的动静——记住、忘掉（世界记忆改了），速览时走近、离开（角色眼下在哪，走近带水平距离）

- 发布方是游戏 Agent（Minecraft：记地点、忘掉地点成功时，速览读到位置时）
- 唯一订阅方是存储记录：落成 `game_events` 里 `place_*` 类型的行，只给下播整理认"这句话是在哪个地点说的"；按场读游戏进展、复盘页按类型计数都不含这几类
- 主播**不订阅**：不进对话时间线、不促发决策，免得她念叨"我记住了某某地方"

**`game.player.interacted`**（`kind` = `greet` / `gift` / `spar`）：别的玩家和 AI 玩家的一次互动——打招呼（冲它蹲起、挥手、拍一下，带做了哪几种动作）、送东西（朝它扔东西，事实是那半句话）、切磋（谁赢、各打中几下）

- 发布方是 `maicraft_attention` 采集器（肢体动作事件带玩家 UUID 时，叙事那条发完再发）与 Minecraft 游戏 Agent（切磋收手时：按结果里 Mod 认出的对手 UUID，按观察编号点的对手也认得出；旧版 Mod 不带对手时只有下令点的名字）
- 唯一订阅方是存储记录：按 UUID 认人、记进玩家表与互动表，只有名字时按本场见过的同名玩家去对
- 主播**不订阅**：同一个动作她已从 `game.body` 的肢体动作事件知道了，不进对话时间线、不促发决策

**`game.self.chatted`**：AI 玩家自己在游戏公屏打出去的一句话

- 发布方是 Minecraft 游戏 Agent：游戏公屏说话的目标结束、结果细节 `submitted=true` 时发一次（对生物说的、游戏命令、没交出去的不发），原话取自结果细节的 `message`，不靠 Mod 回显
- 存储记录订阅它：记进游戏公屏，用来认她在回应哪位玩家、下播时找她在游戏公屏答应玩家的事
- 主播也订阅它：记成 `[HH:MM 我在 <game> 游戏公屏说]` 进对话时间线——游戏那一面会自己找玩家搭话，不记下来她在直播里不知道自己刚问过什么；这是她自己的话，不促发决策、不交回复器当别人刚说的话
- 不放在主播订阅的 `game.chat.#` 下，免得被当成别人的聊天

新增/删除/重命名事件：先改 `CoreEvents` + Payload 注册（启动硬检查会守住契约），再补/删对应调用点——文档不再手抄。

### WS 类型规则

Dashboard WebSocket 的 `type` 字段 = **事件名直通**；例外是族折叠：`room.message.*` 折叠为 `"room.message"`（前端多处按此聚合过滤）、`room.state.*` 折叠为 `"room.state"`（前端按状态快照聚合取最新值），折叠名单以 `event_type_map.py` 为准。前端（如直播控制台）消费 `core.error` 等精确名。

---

## 事件载荷类型

所有载荷继承 `BasePayload`（Pydantic），统一携带 uuid4 的 `id` 字段——EventBus 经 `model_dump → model_validate` 分发，所有订阅者从同一 dict 读回该 id，是记录与广播等通道的幂等去重依据。子类可覆盖 `get_log_format()` 自定义日志格式。

| 形态 | 例 |
|---|---|
| 一类多注册 + 判别字段 | `RoomMessagePayload`（判别字段 `message_type`）对 `room.message.*`；`GamePayload`（判别字段 `event_type`）对 `game.milestone` 等；`BodyEventPayload`（判别字段 `kind`）对 `game.body.*`；`WrapupStatePayload`（判别字段 `action`）对 `live.wrapup.started` / `live.wrapup.cancelled`；`MaintenanceStatePayload`（判别字段 `action`）对 `live.maintenance.started` / `live.maintenance.ended` |
| 一事件一个类 | `LiveStartedPayload` / `LiveEndedPayload`（字段本就不同）；`tts.utterance.*` 六个类；`GameBoardStatePayload` 对 `game.state.changed` |
| 不绑定具体名（动态族） | `ToolResultPayload` / `ToolHealthPayload` 对 `tool.result.<name>` / `tool.health.<name>` |
| 开放载荷 | `OpenPayload`（`extra="allow"`，保留任意字段）：无绑定事件，通用消费者（记录器）的 model_class |

类与事件的完整绑定以注册表为准（`@register_event` 调用点，见下一节）。

> `tts.utterance.*` 全族事件是终点广播：消费者不得基于这些事件触发新一轮决策（防环，见[边界规则](#边界规则)）。

---

## 语音播放链时序契约

一次发言从合成到播放再到字幕跟随，事件按什么顺序发、哪些事件可能缺席、迟到事件如何作废——这些跨模块的时序约定只在本节声明一次；各模块（TTS 工具、播放路径静音检测分接、播放器子进程、字幕跟随器）的 docstring 只写自己内部的行为，不再各自复述。链路契约与代码不符时以代码为准。

合成与播放可以不并轨：支持段间预取的引擎（两段式合成-播放接口，见 [TTS 播放链](tts.md)）在上一段合成流结束（EOS）后、上一段仍在播放的收尾窗口内提前合成下一段，播放则始终串行（任意时刻只有一句在出声）。因此"合成开始"不再锚定某条事件——`started` 的锚点是"获得播放许可、即将出声"，见下表。

### 事件顺序

一次发言（同一 `utterance_id`）的生命周期事件按此顺序发布：

| 事件 | 含义与触发时机 |
|------|----------------|
| `tts.utterance.started` | TTS 引擎开始处理这次发声。流式引擎在合成开始前发布（首块 PCM 尚未在手，`duration_ms` 为空），全量引擎在 `play_audio` 调用时发布。支持段间预取的引擎在"获得播放许可、即将写声卡"时发布——合成可能已在预取阶段提前完成；两种路径都保证 `started` 先于 `playback_started`。载荷带 `speech_text` |
| `tts.utterance.playback_started` | 播放路径分接在本次发声的首个音频块写进声卡时发布，与观众听到首声的时刻一致。流式引擎的 started 与真正出声之间隔着合成首块延迟与声卡预缓冲，"真正出声"以本事件为准 |
| `tts.utterance.sentence_boundary`（零到多次） | 播放路径静音检测越过一句发声后的静音间隙时发布。**发布时机是停顿结束、声音恢复的时刻，不是停顿检出的时刻**——停在停顿中间发布会让字幕切换抢跑语音；载荷带停顿时长 `gap_duration_ms`（字幕跟随用它维护"累计说话时长"进度钟）。句尾静音没有"恢复时刻"，不发布 |
| `tts.utterance.pause_started` / `pause_ended`（零到多对） | 播放路径静音检测在静音攒到检测阈值（约 200ms）与声音恢复两个时刻各发一条，成对出现；不论停顿时长是否达到 `sentence_boundary` 的发布下限都发布（碎停顿也成对）。这对事件不承担段切换——切换仍只属于 `sentence_boundary`；订阅方（字幕跟随）用它把段切换兜底定时在静音期间挂起、声音恢复重挂（停顿可能被句间缓冲节流拉长到数秒，静音里墙钟到点会把下一段提前上屏） |
| `tts.utterance.finished` | 播放完成，终结这次发声。`duration_ms` 按 PCM 样本数精确计算 |

另有两类旁路终结事件：`failed`（合成或播放过程中任何阶段失败）与 `dropped`（播放队列确知未送到观众面前）。二者同样终结这次发声，其后不会再有该 `utterance_id` 的本族事件。

### 缺席语义

`playback_started`、`sentence_boundary` 与 `pause_started` / `pause_ended` 事件对由播放路径分接发布；分接未装配（或整句无声）时这些事件**缺席**，消费方不得假设它们必然到来——字幕跟随器的兜底定时（started 之后迟迟未见出声信号也照常出字）正是为此而设。`started` / `finished` / `failed` / `dropped` 是 TTS 工具自身保证发布的事件，不在缺席之列。唯一例外：段间预取路径上预取失败的句子，`failed` 在预取阶段（播放许可之前）发布，其后不会再有本句的 `started`——`failed` 自身即终结，消费方按终结处理即可（字幕跟随器对无会话的 `failed` 照常显示全文）。

### 结算对账

播放器子进程的会话结算消息带 `session_token`（主进程打开会话时下发的会话代号）；主进程收到结算时核对 token，旧会话的迟到结算直接丢弃，防止误清新会话的播放状态。

### 作废规则

`utterance_id` 是全链路关联键。一次发声终结（finished / failed / dropped）后到达的、`utterance_id` 与当前活跃发言不匹配的迟到事件，消费方一律丢弃。

### 字幕跟随消费纪律（摘要）

字幕跟随器以事件为优先信号，估算定时只作兜底；显示段按累计说话量对齐推进（并读与边界漏发经跳段一次追平），碎停顿不推进、宁可晚切不早切。机制细节见 `src/modules/subtitle/playback_follower.py` 模块 docstring。

---

## 事件注册机制

`@register_event` 装饰器把 Payload 类注册到模块级 `EVENT_REGISTRY` 字典：

```python
@register_event("room.message.danmaku")
@register_event("room.message.gift")   # 同类可堆叠注册多个事件名
class RoomMessagePayload(BasePayload): ...
```

- **注册名集合**：被装饰类获得 `_all_registered_names`（`frozenset`，列出该类注册的全部事件名）
- **冲突检查**：同一事件名被注册为**不同类型**时抛 `ValueError`

### 启动钩子与硬检查

```python
register_core_events()          # 触发全部 payload 模块 import（装饰器随之执行），
                                # 并登记动态事件族（tool.result. / tool.health. 前缀 → payload 类型）
ensure_registry_consistency()   # 启动硬检查：EVENT_REGISTRY 与 CoreEvents 具名事件
                                # 集合必须完全一致（动态族成员豁免），缺失/多余即 RuntimeError 拒启
```

`main.py` 启动序列在 `register_core_events()` 之后立即调用硬检查——事件契约漂移（漏注册 / 多注册）在启动期暴露，不进入运行时。

---

## 事件拦截器（Interceptor）

"在事件路上拦一下做点事"的全局单点：emit 后、订阅者收到前，**所有事件过同一道拦截器链**。拦截器看到的 payload 是 `model_dump()` 后的 dict（与下游 handler 形态一致）；返回 dict 放行（可原地修改），返回 `None` 丢弃事件；拦截器自身抛异常被捕获并视为 pass-through（异常不丢事件）。

### 内置拦截器

| 拦截器 | 作用域 | 职责 |
|--------|--------|------|
| `RateLimitInterceptor` | `room.message.*` | 全局 / 单用户滑动窗口限流（防刷屏）；用户标识经共用 `lookup.extract_user_id` 提取（嵌套 `user.id` 优先，顶层键兜底）；点赞、礼物、醒目留言、上舰直接放行且不占配额 |
| `SimilarFilterInterceptor` | `room.message.*` | 相似文本合并（滑动窗口内相似度超阈值丢弃）；礼物、醒目留言、上舰直接放行 |
| `SessionStampInterceptor` | 不限域（字段驱动：payload 声明 `live_session_id` 字段即盖章） | 场次盖章：`live_session_id=0` 的业务事件统一注入当前场次主键（单点注入、全链一致；归属解析失败放行原 payload 不阻断） |

各拦截器的 `priority` 值在其类定义里（本节不抄数字）。**执行顺序 = `priority` 升序**（数值小者先行，同值按注册顺序），与 `add_interceptor` 的注册顺序解耦：净化类（限流 / 相似过滤）先于加工类（场次盖章），被净化丢弃的消息不消耗归属解析。

### 核心 API

```python
class MyInterceptor(EventInterceptor):
    priority = 150                     # 显式优先级（可选，默认 100）
    scope_prefixes = ("room.message.",)  # 作用域（空元组 = 不限域）

    @property
    def name(self) -> str:
        return "my_filter"

    async def intercept(self, event_name, payload, source):
        if is_noise(payload):
            return None          # None = 丢弃事件
        return payload           # dict = 放行（可原地修改）

event_bus.add_interceptor(MyInterceptor())   # 挂载
event_bus.remove_interceptor("my_filter")    # 按 name 卸载
event_bus.get_interceptor_names()            # 已挂载拦截器（按执行顺序）
```

注册入口在 `main.py` 的 `register_event_interceptors()`，配置来自 `infra.toml` 的 `[interceptors.<name>]`。

> 敏感词净化不在拦截器层，主播发言统一出口在 Replier 的 ProfanityFilter。

---

## 边界规则

事件系统作为公共通道，以下边界由[架构红线](../../AGENTS.md)派生，违反即架构回退：

**谁可以发布**

- 采集器只发布数据事件、快照型能力实现为工具：全局数据流边界，权威定义见[数据流规则](../conventions/data-flow.md)
- 工具是被动调用方：执行完成后由 `ToolRegistry` 统一发布 `tool.result.<name>`，工具本体不发布其他事件
- TTS 引擎是基础模块：只发 `tts.utterance.*`、不订阅任何事件（发布-only）

**谁可以订阅**

- Agent 订阅语义域事件驱动决策（如 `StreamerAgent` 订阅 `room.message.danmaku`）；Agent 内部的 Planner / Replier 本体代码直连，不经事件订阅
- 只读观察者（记录器 / Broadcaster / Widget）订阅只读，不得反向触发表演类副作用

**防环约束**

- `tts.utterance.*` 是**终点广播**：消费者不得基于这些事件触发新一轮决策（否则形成 "TTS→决策→TTS" 无限循环）
- `streamer.speech` 是业务信号：订阅者（节奏唤醒 / 落库 / 字幕 / 虚拟形象情绪反射）不得反向触发表演类副作用
- 工具不订阅数据事件（仅 fire-and-forget 后回传 `tool.result.*`）

**通道选择**

- 需要跨组件广播"已发生的事实"→ 事件（本通道）
- 需要调用并拿返回值 → 直接函数调用或工具调用，不发事件（禁止 RPC 式 `request` / 同步 `emit_sync` 复活）

---

## 时间字段约定

事件与载荷的时间字段全项目统一毫秒：时刻用 `int` Unix epoch 毫秒，时长/超时命名 `<name>_ms`；这是根 AGENTS.md「代码约定」的硬规则，此处只提醒不展开。工具函数（当前时刻、经过时长、人类可读格式化）在 `src/modules/utils/time_utils.py`。

---

## 使用示例

### 基本发布-订阅

```python
from src.modules.events.event_bus import EventBus
from src.modules.events.names import CoreEvents
from src.modules.events.payloads import RoomMessagePayload, RoomMessageUser

event_bus = EventBus(enable_stats=True)

# 订阅（类型化；handler 必须 async）
async def handle_danmaku(event_name: str, data: RoomMessagePayload, source: str):
    print(f"收到弹幕: {data.content} (用户: {data.user.name})")

event_bus.on(CoreEvents.ROOM_MESSAGE_DANMAKU, handle_danmaku, model_class=RoomMessagePayload)

# 发布（立即返回；订阅者后台并发执行）
await event_bus.emit(
    CoreEvents.ROOM_MESSAGE_DANMAKU,
    RoomMessagePayload(
        message_type="danmaku",
        user=RoomMessageUser(id="12345", name="观众A"),
        content="主播好可爱！",
        timestamp_ms=now_ms(),
    ),
    source="BiliDanmakuOfficialCollector",
)

# 统计（按真实 emit 名入键）
stats = event_bus.get_stats(CoreEvents.ROOM_MESSAGE_DANMAKU)

await event_bus.cleanup()
```

### 通配订阅工具结果

```python
async def handle_any_tool_result(event_name: str, data: ToolResultPayload, source: str):
    # event_name 形如 "tool.result.minecraft_chat_send"；handler 内按 payload 字段分发
    if data.tool_name == "minecraft_chat_send":
        await on_speak_completed(data)

# 一站式监听所有工具结果（AMQP topic 风格通配）
event_bus.on(CoreEvents.TOOL_RESULT_WILDCARD, handle_any_tool_result, model_class=ToolResultPayload)

# emit 时使用具体名
await event_bus.emit(
    "tool.result.minecraft_chat_send",
    ToolResultPayload(tool_name="minecraft_chat_send", status="success", result={...}),
    source="minecraft",
)
```

### 通配订阅错误处理

订阅者抛异常不影响其他订阅者；异常写 ERROR 日志（并记录在该订阅者的 `HandlerWrapper.error_count`）——出错可见、不传播、不中断广播。

---

## 相关文档

- [v2 架构叙事](v2-architecture.md)
- [数据流规则](../conventions/data-flow.md)
- [事件命名](../conventions/event-naming.md)
- [三范式开发指南](../guides/component/README.md)
- [架构决策记录](../decisions/README.md)
