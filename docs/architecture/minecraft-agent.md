# MinecraftAgent 设计

Minecraft 游戏 Agent（AI 玩家）的架构设计。定位：用 MaiCraft v1 的 MCP 工具玩 Minecraft 的 ReAct Agent——既是**委派型**（主播交代目标，游戏侧自带 LLM 拆解），也支持**自主领航型**（游玩期接管游戏内主导权，自驱规划、执行与游戏公屏社交）。

两种形态与遥控型的定类见 [ADR-043：游戏 Agent 交互形态](../decisions/043-game-agent-interaction-shapes.md) 与 [ADR-081：游玩期动态主从移交](../decisions/081-dynamic-lead-handover.md)。

## 驱动原则

- 基础形态仍是命令驱动（类 Code Agent）：委派或递话唤醒任务循环，完成即停、空闲零消耗——空闲时只有附属采集器与事件长轮询，没有 LLM 调用
- 配置 `lead_mode = "dynamic"` 时，游玩环节主播可把游戏内主导权移交给本 Agent，进入**自主领航态**：不再被动等委派，持续自驱（见下文[主控权交出与收回](#主控权交出与收回)）
- 配置 `lead_mode = "streamer_only"` 时 100% 退回主播常驻主控的委派模式
- 因有自身状态与任务内自主决策，游戏 Agent 是 Agent 而非工具（三分判据见 [v2-architecture.md](v2-architecture.md)）
- 主播 Agent 是它的用户（主播主控态）：
  - 发指令：跨 Agent 派活走框架委派 `framework_delegate`，中途插话走递话 `framework_prompt`，非强杀建议走 `framework_suggest`
  - 读工作文档：`minecraft_get_work_log`
  - 看一眼游戏：`minecraft_glance`
  - 收上报：`game.report`
- 游戏 Agent 与主播 Agent 各读各的输入：直播间行为流只进主播，游戏内采集流（游戏公屏、身体事件）只进游戏侧——谁主控谁消费（[ADR-081](../decisions/081-dynamic-lead-handover.md) 五束连线契约）
- 框架层不出现游戏名（[ADR-018：游戏无关边界](../decisions/018-game-agnostic-boundary.md)）
- LLM 可一次返回多个 tool_calls（批量请求 → 串行执行 → 批量作为观察返回，标准 function calling 循环）

## 模块地图

各模块按域归组（目录 `src/agents/minecraft/`，职责一句话从模块 docstring 提炼）：

**Agent 本体**

| 模块 | 职责 |
|---|---|
| `agent.py` | 组装点：`MinecraftAgent`（BaseAgent）类声明与构造装配，方法分布在下列混入模块 |
| `agent_lifecycle.py` | 生命周期：启动与关闭、只读观察者、工具提供 |
| `agent_lead.py` | 动态主从协议（领航态进入/退出与同步） |
| `agent_react.py` | 命令驱动的任务批次 ReAct 循环：步前装配、带恢复策略调用、响应路由三段（消息路由与唤醒） |
| `batch_termination.py` | 批次终止策略：主控态与委派态两套终止语义的策略对象，循环按状态分派 |
| `task_state.py` | 当前任务推进状态（已交付、挂起等定夺、本批已上报、交付提醒），跨批保留与批复位语义在此 |
| `agent_tools.py` | 工具执行与结果吸收 |
| `agent_goals.py` | 后台目标跟踪与认出存档 |
| `agent_waiting.py` | 等待、任务状态与历史整理（尾部任务状态拼装） |
| `agent_chat_gate.py` | 本场短期记忆、游戏公屏门控与被动记忆闪回 |
| `agent_reporting.py` | 上报、系统提示词与事件上报 |
| `state.py` | Agent 内存状态：待办、工作笔记、近期上报，按存档分开 |
| `config.py` | 本游戏特有配置（上下文预算、事件长轮询、私有 MCP、看画面额度、图纸生成） |
| `maicraft.py` | MaiCraft v1 返回格式、目标运行状态与事件流，只在这一处解读 |
| `tools.py` | 局部工具（todo/notebook/rules/report/get_work_log/glance/chat_send/problem_feedback/context_recall/skill/drawing）Spec + Provider |
| `problem_feedback.py` | 问题反馈的证据模型、记录服务（校验、落库、发事件）与证据采集（Agent 侧回调注入） |
| `commentary_guard.py` | 解说前提守卫：`framework_commentary` 提交解说前的两条件校验（刚下达瞬态窗、写作期间依据变了），防解说与目标结果不符 |
| `statement_guard.py` | 解说证据与计划核对：复用统一证据解析拒绝弱证据强结论、核对死亡/重生打算与本步实际目标是否一致，并为已播重要事实记录一次自然纠偏提醒 |
| `repeat_failures.py` | 重复失败保护：按目标/能力/参数与失败原因区分原样重复与新信息尝试，失败并多次无进展时提示换法、暂缓或记录问题，不硬性禁止复杂任务 |
| `cycle_reset.py` | 跨周期复位登记表：五个生命周期入口（接主控/交主控/委派收手/开新任务/换存档）各清哪些状态字段，收成一张登记表统一执行 |
| `problem_feedback_push.py`、`problem_feedback_issue.py` | 问题反馈推送：推送服务（订阅记录事件、写结果行、发结束事件）与 issue 草稿生成、`gh` 命令创建 |
| `wake_queue.py` | 消息队列协议：指令、闲着也开批的通知、互动通知、天色通知、普通通知的开批判定 |
| `prompts/`、`skills/` | 系统提示词与本地直播、上报策略（玩法技能随 MaiCraft 发布） |

**主从交接（自主领航态）**

| 模块 | 职责 |
|---|---|
| `lead_mode.py` | 交权简报格式化、观众建议消息、只读台词回执缓冲、主控态系统提示词附加段 |
| `known_places.py` | 世界设施短目录：按维度、基地和距离整理，停用基地的设施只在日常目录里计数，点名观察仍可查全 |
| `companions.py` | 两条附属采集器的声明（随本 Agent 一同开关） |
| `solo_pacing.py` | 无玩家引导期自驱节奏：原地内耗逃逸阀产出换口味软提醒，长搜寻目标超时附加止损建议 |

**采集与分类（常驻外部世界接入）**

| 模块 | 职责 |
|---|---|
| `events_collector.py` | 常驻长轮询事件流的采集器基类（连接、游标、重连） |
| `attention_collector.py` | 身体事件采集器：`topic=self` 流里的身体遭遇转成 `game.body.*`，步进完成转 `game.milestone` |
| `attention_matrix.py` | 分类表：事件流里哪些值得向观众叙述（注意力分类），哪些留在任务通道 |
| `attention_material.py` | 主播素材发布器：身体事件原文发 `game.attention_required`，长文先概述 |
| `chat_collector.py` | 游戏内聊天采集器：别人说的话转 `game.chat.received`，私聊标 `private` |
| `chat_attribution.py` | 聊天归属：按 Mod 给的凭据附一句"谁说的、是不是借名发的"说明 |

**社交（游戏公屏与玩家互动）**

| 模块 | 职责 |
|---|---|
| `chat_gate.py` | 游戏公屏门控：分级唤醒判定、短合并窗、防刷屏冷却、远处旁听滑窗 |
| `interaction_throttle.py` | 玩家肢体动作的按人叫醒节流 |
| `player_body_language.py` | 肢体动作事件读成给主播的一句话与给游戏 Agent 的通知 |
| `player_interactions.py` | 肢体动作与切磋结果读成结构化记录条目（只落库，`game.player.interacted`） |
| `social_gifts.py` | 明确送礼的回应义务：识别朝她扔来的物品，合并同一玩家短时多件，只有语义明确的道谢/确认或点头挥手示意才结清；未回应时在安全时机有限重提，过期或达上限即丢弃 |
| `sparring.py` | 切磋收手结果汇总成给主播的一句话 |
| `creature_book.py` | 生物名册：自家的、起过名的生物是谁、在不在身边、死没死（死讯与死亡登记认领） |
| `social_rules.py` | 按存档筛选与缓存多人世界公共社交规矩（只放行有游戏公屏引文依据或人工锁定的行） |
| `others_food.py` | 从别人家箱子拿了吃的：两处各记一份（主播口径 + 游戏侧按世界记最近几笔） |
| `others_things.py` | 动了别人放的东西：透明记录（不拦动作，但两处都记清） |
| `public_chat_split.py` | 游戏公屏消息拆发：超长普通游戏公屏 chat 目标按句界确定性拆成几条自然短句发送 |

**目标与委派记录**

| 模块 | 职责 |
|---|---|
| `goals.py` | 后台目标跟踪：事件长轮询，目标需要处理时唤醒任务 |
| `game_work.py` | 本地 SQLite 保存每次执行的原话、请求、撤回意图、目标快照、待送通知和现场事件 |
| `agent_actions.py` | 在提交前核对发令权，按现场和原请求键撤回或核实，收到实际终态才确认停手 |
| `goal_records.py` | 目标三份记录（此刻样子/被暂停/最近结束）与目标↔委派记录联动文案 |
| `delegation_records.py` | 委派记录：本 Agent 名下委派的批内追踪与唯一写入点 |
| `wait_progress.py` | 挂起等待期间的进展监视（停滞看门狗）：无有效进展按指数退避唤醒核对 |
| `furnace_wait.py` | 回炉计时记录：装好炉先走不算停摆，到点 Mod 叫醒回去取 |
| `chosen_death.py` | 认出"自己选的死"（跑 `suicide` 回重生点），把死讯换成"回家"的说法并附上寻死前写明的原因 |
| `stop_receipt.py` | 急停/撤单回执：哪些目标停下了、哪个没停住、手上的活撤没撤，拼一句给主播 |

**记忆与上下文**

| 模块 | 职责 |
|---|---|
| `context.py` | 计算请求预算，标记未返回的调用 |
| `context_audit.py` | 请求上下文构成审计：按系统提示词/工具/历史/游戏观察/回执/任务状态/长期记忆/社交事实/图片/动态注入估算 token，并标出重复回执与重复动态行 |
| `recent_history.py` | 近期操作、目录展示与原文取回 |
| `recall.py` | 原文查询工具的说明与单页限制 |
| `short_term_memory.py` | 本场短期动态记忆（游戏公屏、工作文档切片；两字切分 + 可选向量混合召回，开播清空） |
| `repeated_notice.py` | 身体通知重复判断：历史里还留着的通知不再整段重抄 |
| `work_log_snapshot.py` | 读工作文档时现查一次 `observe(self)` 附状态快照，笔记里的数字只当历史参考 |
| `mod_facts.py` | 模组能力清单、连锁挖矿统计、取材留坑回填与带电装备低电量提醒的事实解析 |
| `place_marks.py` | 地点动静（记住/忘掉/走近/离开）发存储，供下播整理认地点 |

**技能与感知**

| 模块 | 职责 |
|---|---|
| `skill_support.py` | 技能世界映射：技能目录段、按连接缓存的装载资料、新任务开局宿主代读资料包 |
| `drawing.py` | 后台建筑图纸生成（`minecraft_drawing` 工具的执行体） |
| `picture.py` | 看画面的额度与分路（主动看画面按任务额度；行动步自动画面另有节流、连续失败停拍上限、相机忙退避与旧画面最长复用年龄；两路共用宿主拍图并发锁），图只挂在下一次请求尾部看一次 |
| `glance.py` | 主播"看一眼游戏"的叙事视图（剥离观察编号、方位与网格） |
| `notice_router.py` | 身体事件通知路由表：每类事件走哪条通道、对模型说什么 |
| `world_identity.py` | 从 MaiCraft 报的 `world` 认出存档，判定"换了存档" |

## 核心意象

**MinecraftAgent = 一个用 MCP 工具玩 Minecraft 的普通 ReAct Agent。**

- 系统提示词 + 工具列表 = 全部"编程"，不发明任何特殊协议
- 需要角色动手的目标在 Mod 里后台推进；宿主用 `events` 长轮询盯着本 Agent 下达的目标，在它结束、提问或被暂停时带着结果唤醒任务，LLM 不用推理步数轮询

## 任务生命周期（事件驱动 ReAct）

工作、执行与目标的职责见 [ADR-092：游戏工作、行动归属与委派交付](../decisions/092-game-work-lifecycle.md)。

```
空闲（事件挂起，零消耗，无 LLM 调用；后台只有附属采集器与一条挂着的事件长轮询）
  │ 主播经 framework_delegate 委派 / 运营递话 /（主控态下）游戏公屏·身体事件·建议·流程单驱动
  ▼
消息入队 → 唤醒
  ▼
任务批次（每步 = 一次 LLM 推理）：
  ├─ flush 新消息（指令 / 通知 / 闲着也开批的通知）→ user 消息
  ├─ 新任务开局：宿主代读自己、周围、能力清单、手上的目标（有笔记时附笔记），
  │   以一条紧跟任务指令的 [开局资料] 宿主消息放进历史（不伪造工具调用）
  ├─ 按预算移出完整旧操作
  ├─ LLM 推理（系统提示词 + 对话历史 + 工具列表）→ tool_calls（可多个）
  ├─ 串行执行（局部工具直接落状态；maicraft_* 经 ToolRegistry 透传 = MCP 调用）
  │    └─ execute 返回没结束的目标 → 开始跟踪（goal_id + state）
  ├─ 工具结果作为观察返回（OpenAI tool role + tool_call_id 关联）
  └─ 批次终止语义（全部系统可判定，见下节）
  → 回空闲（todo/notebook/reports 保留，按存档分开；目标跟踪跨批次持续）
```

暂停语义：平台 pause 在步骤间与工具调用间挂起（不打断当前执行中的工具调用），resume 后继续。

### 批次终止语义

主控态与委派态共用一套批次循环，终止判定按是否在做委派分叉；两个分支分别实现在 `batch_termination.py` 的两个策略对象里，循环按当前状态分派。

**委派态**（主播主控下的委派任务）：

| # | 情形 | 行为 |
|---|------|------|
| 1 | LLM 调 `minecraft_report(kind=delivery)` | 只检查本件还在执行或效果待核实的操作。无关互动和待办勾选不决定本件成败 |
| 2 | LLM 调 `minecraft_report(kind=escalation)` | 停止；委派状态置为 `waiting_for_decision`，等递话唤醒 / 恢复续跑 / 硬取消时清除 |
| 3 | 自然终止，无 report、无在跑的目标且待办完成 | 不算做完：系统代发一条 `report_kind=undelivered`（"游戏那边停了，没交付结果，做没做完不确定"），原委派记终态 `undelivered`；模型最后那句只进记录摘要 |
| 4 | 自然终止（不调工具结束话轮），仅剩在跑的目标 | 静默让出回合，等目标事件唤醒 |
| 5 | 有目标在等回答、被暂停或待办没推进，提醒后仍不行动 | 挂起并上报 escalation，保留原任务等继续指令 |

补充规则：

- 在做委派却没调交付就停：先提醒一次"做完了交付、没做成就报卡住"；提醒过仍不交付才记停了没交付
- 卡住时问主播的问题还没人答、被计时或决策叫醒接着做的批次：停下时重新挂回等定夺，不记成停了没交付；同一问题挂回次数达上限（`MAX_REHOLDS_PER_QUESTION`，在 agent_reporting.py）后，计时到点不再叫醒续原任务，只等主播回答（防模型反复自挂计时周期性空转）
- 下达前先写入本次执行、调用号和现场。普通动作属于当前工作，顺手互动可用 `work_role=interaction` 单列。受托的挥手仍属于当前工作。公屏拆成多句后每一句分别受理。没有确认世界、角色和目标协议时，保留观察和对话，写入提示检查连接或升级。
- 运营急停先作废旧轮，再按请求撤回。仍在刹车、结果未知、已经提交都单独说明。调用 `POST /api/v1/agents/{name}/resume-actions` 或明确换到新委派后，先看现场再行动。重连、计时提醒和普通聊天都不解除急停。
- 游戏事件、模型查询与任务巡检按现场、目标和修订合并。晚到的结果只补原工作，重复通知不重新结算。掉线后核实未决请求，重进世界后存盘目标等待明确接续。自主主控接手前先搁下本件，交还时按委派队列重新送达。
- 目标结束只更新进度和现场事实。任何目标结果组合都不自动代替交付。交付或请示被接受后，同一轮剩余调用逐一回填未执行的回执；交付被拒时仍可继续核实。
- 一整轮只在查询还在跑的目标（`maicraft_goal` get/list）时，先提醒结束这一轮等通知；连续第二轮直接替它让出，不再推理。带 `path` 的 get 是在读结束了的目标里折起来的证据，不算查询
- 图纸生成完成的瞬间到其通知注入进对话之间有一个窗口，这段窗口按"在跑"对待：此时自然终止不判"停了没交付"

**主控态**（自主领航）的终止差异：

- **绝不发 undelivered**——主控态没有委派要交付，"没交付"无从谈起
- 有在跑目标 / 图纸生成中 / 回炉等待 → 静默让出等事件唤醒
- 有待回答/暂停目标或未完成待办 → 提醒自主推进；连续空轮达上限（`_LEAD_MAX_EMPTY_TURNS`，在 agent.py）后挂起等外部事件，绝不死循环空烧 LLM
- 确实无事可做 → 进入有界短休眠（时长 `_LEAD_IDLE_WAKEUP_S`，在 agent.py；由事件页巡检到点投递"自主决定下一步"提示）或纯事件等待；收到任何外部事件即清零空转计数
- 本步全部只调了 `framework_commentary` 且解说已受理、后台有运行中目标、无新事件排队 → 直接让出等待，不空烧一轮推理

## 主控权交出与收回（自主领航态）

运行时主控态两态严格二选一：**主播主控态**（默认，覆盖待机、杂谈、遥控型/委派型游戏、下播与降级）与**游戏主控态**（开播 + 流程单处于游玩环节 + 本 Agent 在线健康时进入）。

主从移交的调度（`LeadCoordinator`、状态机、12 时刻职责矩阵、Dashboard 手动切换）是框架层机制，见 [dynamic-lead.md](dynamic-lead.md) 与 [ADR-081](../decisions/081-dynamic-lead-handover.md)；这里只写本 Agent 侧的协议与行为差异。

协议成员（BaseAgent 探测，未覆写即不支持、完全向下兼容）：

| 成员 | 行为 |
|---|---|
| `can_take_lead()` | 已开播 + MCP 已连且工具可用 + LLM 可用未熔断，三者齐才可接权 |
| `enter_lead(context)` | 校验就绪 → 幂等（已在主控态只更新简报）→ 推进收手纪元、清空队列与各临时缓冲 → 置位主控 → 把 `[主控交接简报]` 入队并唤醒自主循环 |
| `yield_lead(reason)` | 先提取客观收尾摘要（当前进度与未完事项）→ 退出主控态 → 取消在跑图纸与目标 → 持久化工作文档、清空临时缓冲回空闲；摘要返回给主播接住话头 |
| `receive_suggestion(...)` | 非强杀观众建议：包装成 `[直播间建议]` 入队唤醒，不建委派记录、不取消在跑目标；仅在主控态或活跃任务态受理 |
| `receive_spoken_echo(...)` | 主播每播出一句面向观众的话，同步写入有界去重缓冲；零唤醒，下次正常推理步以 `[直播间刚说过]` 只读附尾 |

主控期收到的其他框架转达（都不堆积，同类未读通知原地替换）：

- `receive_rundown_update`：流程单切段 → 原地刷新固定层交接简报与任务指令，再追加紧凑 `[流程单切换]` 通知唤醒转向新环节目标
- `receive_silence_nudge`：直播间长时间无人发声 → `[直播间静默提醒]` 入队，游戏侧可顺手提交一句解说而不打断在跑目标
- `receive_wrapup_notice`：运营发起准备下播（进入/取消）→ `[直播间收尾]` / `[直播间收尾取消]` 入队，游戏侧把手头目标收束到安全的停止点、此后停手待命不再新开目标（含短目标），收尾安排入笔记；收尾期游戏侧解说经框架侧收尾守卫一律拒回（见 [ADR-088](../decisions/088-wrapup-commentary-gate.md)）；该规则在主控期优先于持续推进
- `receive_rundown_nudge`：环节临近到期/超时 → `[流程单超时提醒]` 入队，由游戏侧自主决定调 `rundown_control` 推进或续期

**两态行为差异**：

| 维度 | 委派态（主播主控） | 主控态（自主领航） |
|---|---|---|
| 推进权 | 委派/递话/计时/决策唤醒，做完即停 | 自驱：待办与工作笔记驱动持续规划，无人发单也在游玩环节推进 |
| 游戏公屏 | 旁听（活跃任务期间入队，空闲零消耗） | 分级唤醒（见[游戏公屏分级唤醒](#游戏公屏分级唤醒)），游戏 Agent 自主回话与社交 |
| 开局资料 | 开局代读 + 存档公共规矩 | 另加权威承诺表快照与世界设施短目录（尾部任务状态，绝不改写 msg[0] 前缀） |
| 被动记忆 | 无 | `[脑中闪过]` 只读闪回（开局意图、走近地标、环节切换三个时机） |
| LLM 故障 | 挂起 + `game.error`，等主播恢复 | 连续失败达阈值或致命故障 → 主动通知协调器平滑降级回主播主控并本机兜底收手 |
| MCP 断连 | 挂起等恢复续跑 | 立即降级回主播主控 |
| 终止 | 见批次终止语义表 | 绝不发 undelivered；防空转计数 + 有界短休眠 |

主控态健康降级：MCP 断连、LLM 致命故障（余额/鉴权/连不上）或连续推理失败达阈值（`_LEAD_LLM_FAILURE_THRESHOLD`，恢复冷却 `_LEAD_LLM_COOLDOWN_S`，均在 agent.py）时，本 Agent 主动上报协调器降级回主播主控。

恢复健康后发就绪通知，`auto` 模式下由协调器重评交回。

### 主控态的上下文增强（尾部只读注入）

主控态在推理步前按需往**尾部**追加只读材料（绝不改写已发出的历史前缀，保住前缀缓存）：

- **权威承诺表快照**：经协调器按当前存档与在场/近期交互玩家拉取（短超时保护，失败跳过不阻塞行动步）；玩家在游戏公屏当面向角色承诺过、还没兑现的事，模型据此言行一致。变更经 `streamer_memory_correct` 工具落库后下一步刷新
- **世界设施短目录**：`observe(world_memory)` 压成名称+分类的精简目录树（总条目硬上限，当前维度优先；写档目标在跑或跨维度后标记脏、下一步重读）
- **主播台词回执**：`[直播间刚说过]`——主播刚对观众说了什么，游戏侧顺带参考、不重复解说；上一步自己刚触发过解说时，剥离自产回声、放行并发到达的外部发言
- **远处旁听滑窗**：游戏公屏门控拦下的远处非点名消息，行动步顺带扫一眼，绝不主动唤醒
- **`[脑中闪过]` 被动记忆闪回**：跨场档案（经协调器检索）与本场短期记忆的条数各有上限（额度默认值在 agent.py 的闪回拉取处），带短超时保护
- 闪回时机有三个：新任务/接权开局按环节意图检索、流程单切换按新环节意图检索、走近记住的地标按地名检索；排除已展示的公共规矩与近期原话，未命中零字节

## 委派记录与换活结单契约

主播主控态下，主播交给本 Agent 的每一件委派走框架侧统一的委派记录（[ADR-076：委派改为一件在做、其余待办，换活必须结单](../decisions/076-delegation-one-in-hand-and-settle-on-switch.md)）。游戏侧的对应机制：

- **一手在握**：本 Agent 任何时刻至多一件"在做"；第二件委派到来时由框架按 `when_busy` 处置（排队或换活），本 Agent 不自己排队
- **换活契约**：换活按"收手 → 试送新件 → 结旧落新"执行——框架先调本 Agent 的 `release_delegation` 让手上的活收手并拿到一句进度摘要，再送新件；新件被拒收时原件连同进度摘要原样送回，不丢单也不卡队列
- **收手纪元隔离**：本 Agent 每次收手推进一个递增纪元号。在途推理或工具返回跨越了一次收手后立即中止收尾——旧批次丢弃回复、刚下达的新目标一并取消，防止旧批次把新单误记进展
- **停手回执**：急停或撤单之后，把哪些目标停下了、哪个没停住（附原因）、手上的活撤没撤拼成一句，作为 `game.attention_required` 发给主播——主播照播前知道实际停干净没有
- **记录归属**：批内委派的受理、标 running、写终态统一走 `DelegationRecords`（经注入的委派记录写框架侧）；目标记录只给批内委派写游戏侧进展备注，不动委派终态——委派终态只由交付上报、撤单、下播兜底写
- **主播侧决断兜底**（归属主播包 `src/agents/streamer/delegation_stall_watch.py`）：停滞告警按同一委派计数进决策回合材料；停着等定夺的委派连续 N 次告警仍无决断时自动撤单并补场记
- 排队等待阶段的委派不产生告警材料；running 的委派不自动杀，由活动看门狗与目标停滞通路覆盖

## 游戏公屏与玩家社交

### 采集与归属

- `chat_collector` 常驻长轮询聊天流，转出 `game.chat.received`；角色自己的话 Mod 已滤掉，服务器当系统消息下发的回显按角色账号名认出丢弃
- `chat_attribution` 按消息自带凭据附说明：借角色名义发的机器消息（`shown_as`）、有在线核对凭据的照转、无凭据的注明"不一定是这个人说的"
- 私聊照转并标 `private`：只拿来做决定，不当直播素材念出
- 消息里点到的她（人设名/账号名）补一条 `type="self"` 点名词条目——只做事实标注，不判该不该回

### 游戏公屏分级唤醒（`chat_gate`，主控态）

高噪声的游戏公屏按客观信号分级，既不漏掉找她的消息，又不让全服刷屏唤醒空转：

| 分级 | 判定 | 去向 |
|---|---|---|
| 私聊 | `/msg` 对她说 | 唤醒合批 |
| 点名 | 正文提到她 | 唤醒合批 |
| 身边 | 发言者距离在近距离阈值内（`DEFAULT_NEARBY_DISTANCE`，在 chat_gate.py；无距离数据时按身边玩家降级） | 唤醒合批 |
| 近期互动同伴 | 近期（互动窗口时长 `DEFAULT_PARTNER_WINDOW_MS`，在 chat_gate.py）内与她互动过 | 唤醒合批 |
| 远处其余 | 不满足以上 | 有界旁听滑窗，仅行动步顺带取出，绝不唤醒 |

机制细节：

- 事实标签 `[游戏公屏·私聊/点名你/身边N格/远处]` 原样保留采集器附的未核验说明
- 短合并窗（窗长 `DEFAULT_BATCH_WINDOW_MS`，在 chat_gate.py）：单窗条数默认上限（`DEFAULT_MAX_BATCH_ITEMS`），按「私聊 > 点名 > 身边/同伴 > 其余抽样」截留；同人同内容与单人高频连发折叠计数
- 持续刷屏期间启用最小唤醒冷却（时长 `DEFAULT_WAKE_COOLDOWN_MS`，在 chat_gate.py），新消息继续并入同一待发窗
- 唤醒批次以 `[游戏公屏合批]` 入队；非私聊正文同时送本场短期记忆与跨场被动检索预取（私聊正文绝不送外部检索）
- 近期人类原话滚动窗（游戏公屏原话与主播建议各有上限，`DEFAULT_MAX_RECENT_CHATS` / `DEFAULT_MAX_RECENT_SUGGESTIONS`，在 chat_gate.py）供任务恢复时查阅

### 委派态的游戏公屏旁听

非主控时严格空闲零消耗：没有活跃委派任务不入队、不唤醒。活跃任务期间游戏公屏通知入队，且仅在任务挂起等待时唤醒；主播直发工具替角色说的话以 `[游戏公屏·主播替你说]` 回注（自己经 `maicraft:chat` 发的不回注）。

### 玩家肢体动作与互动

- Mod 把 16 格内冲角色做的肢体动作（蹲起、挥手、拍一下、扔东西）按人归段发事件流
- `player_body_language` 读成给主播的一句话（"你"换"我"、去观察编号）与给游戏 Agent 的通知（可用 `body_language` 回一个动作，回完即收尾、不交付不上报）
- 按人叫醒节流（`interaction_throttle`）：同一玩家叫醒过一次后，间隔未达下限（`INTERACTION_WAKE_WINDOW_S`，在 interaction_throttle.py）的先攒着，到点合成一条，单位时间内叫醒次数随之有上限
- 明确送礼不走普通节流吞掉：`social_gifts` 为每份明确扔来的礼物建立待回应义务，普通原地动作不算致谢；空闲安全时机未结清才有限重提，不因重复事件重复开批
- 闲着时只为回应互动开的那批不算数，防"一直蹲就一直调模型"
- 切磋（`fight(spar=true)`）收手时按怎么收的手、各打中几下汇总一句给主播；切磋是玩，输赢都俏皮带过
- 从别人家拿吃的、动别人放的东西：Mod 事件两处各记一份——主播拿回应口径（问起来坦然认下），游戏侧按世界记最近几笔放进任务事实对号
- 结构化互动记录（`player_interactions`）只落库 `game.player.interacted`：打招呼、送东西、切磋对手，供游戏玩家档案跨场使用；主播不订阅这条（当场叙事已从肢体动作那条拿到）

### 公共社交规矩与生物名册

- `social_rules` 按存档缓存多人世界的公共规矩（共享惯例、环境形态、成员关系、记着的事），新任务开局作为固定层事实附上；只放行有游戏公屏逐字引文依据或运营者人工锁定的现行行，拦掉无引文归纳与观众弹幕作证行（防直播间弹幕投毒改游戏内规矩）
- 生物名册（`creature_book`）跨快照记住自家的与起过名的生物：驯服关系自动建档、路人只有被起名才进；死讯与死亡登记优先按 UUID 认领，认出后以 `game.milestone` 告知主播。按世界编号分册，旧编号名册在首次按新编号读前整份搬移

## 身体事件与叙事素材

事件流里事件种类三分（判据见 `attention_matrix`）：

- **身体遭遇**（值得向观众叙述）：挨打、换维度、生存需求临时任务开始/结束、处理不了的需求、角色死亡、装备用坏、探索发现、跟随处境变化、天色变化、玩家肢体动作——`attention_collector` 转成 `game.body.*` 与 `game.milestone`
- **任务通道事件**：目标开始/提问/暂停/继续——留给游戏 Agent
- **目标完成/失败/卡住**：不经分类表——完成与失败走 `game.report`（自带主播唤醒），卡住由游戏 Agent 记成中间态并转发

通知路由（`notice_router`）一张表定每类事件的通道与文案，Agent 执行器只认通道不认种类：天色只挂队列不唤醒（只留最新）、计时与 Mod 决策闲着也开批、肢体动作开只回应互动的批、跟随与身体急事与死亡任务中注入、未知种类走注意流转告主播。

Mod 加事件种类只加一行。

素材发布（`attention_material`）保 Mod 原话：超阈值的长排查说明先压成保信息摘要再发（概述进 `message`、原文留档 `scene`）；概述拿不到时降级为首句斩尾——素材宁可降级也不能不发。

与对话历史或待读队列里一字不差重复的通知只注入一句指回（`repeated_notice`：指回的前提是那份原文模型还看得到）。

- **Mod 挂出的决策**（死亡恢复，`goal_id` 为负数）经查询确认待答后唤醒任务，空闲时也唤醒。编号和选项只在本轮现场显示。自动重生、主动选择或被救活后，按现场和决策编号撤下问题。重连或事件缺页时用目标列表核对，迟到的读取不会重新挂回已经结束的问题。
- **自己选的死**（`chosen_death`）：手上正在跑 `suicide`（或注意流记下的 `suicide` 目标窗口内）的死是回家手段，给主播的话换成"回家"的说法并带上寻死前写明的原因（由头信息，照实情反应、不另编起因）；即时反应走独立冷却，不按事故唤醒 Planner
- **步进完成**（`game.milestone`）是画面在动、Mod 自带结论句的进展；计时到点本身不算叙事素材，到点后的取货交付才走步进完成

## 后台目标跟踪（events → 唤醒）

- **登记**：`maicraft_execute` 返回没结束的目标（running / awaiting_answer / paused）即开始跟踪；当场完成的目标不跟踪；`maicraft_goal(resume)` 解除暂停的旧目标也纳入
- **读事件**：`GoalWatch` 带游标长轮询 `events`（等待时长走配置键 `events_wait_ms`），事件流只给宿主读、不进模型工具列表；首次读取只建游标
- **事实核实**：事件只说明"变了"，宿主再 `goal(get)` 取它此刻的样子交给任务；finished 事件另带的 `self_brief`（结束时在哪、血、饱食、手上拿着什么）查询里没有，随结果一起交
- **唤醒**：结束（含 `result.folded` 证据按 `path` 读回的指引）、提问、被暂停才唤醒；恢复推进静默记录
- **换世界**：事件流编号变了旧游标作废，逐个重查在跟踪的目标；查不到按"不在了"注入，不让任务等不来
- **挂起等待的停滞看门狗**（`wait_progress`）：让出等待后站桩监视目标是否仍在推进——目标状态事件、自身步数或动作阶段变化、非急事抢占下的实际位移达到有效位移阈值（`POSITION_PROGRESS_BLOCKS`，在 wait_progress.py）或跨维度都算有效进展，刷新计时
- 连续无进展的唤醒等待按指数退避拉长（起点与上限见 `WAIT_PROGRESS_LIMIT_S` / `WAIT_PROGRESS_MAX_LIMIT_S`，序列在 wait_progress.py），目标集合变化或有进展即复位
- 唤醒只是请模型核对现场，长途赶路仍属正常推进时不替它取消目标
- **回炉等待**（`furnace_wait`）：obtain 装好炉先走、挂回炉计时当场以 partial 收场——东西在烧、到点 Mod 叫醒回去取，不算停摆也不代发停了没交付；计时到点、timer 结果与换存档各自划掉对应计时
- **认存档**（`world_identity`）：每页事件与 `observe(self)` 的 `world{id, name}` 喂给三态判定（旧版 Mod / 不明 / 认出）；"换了存档"只认上一个认出的编号被另一个取代
- 认出后：工具侧 `current_save()` 报给主播、待办/笔记/近期上报按存档分开（切换只经 `switch_world`）、换档时手上有任务就告知任务是旧存档里接的、生物名册按世界编号分册
- 决策依据见 [ADR-069](../decisions/069-game-memory-per-save.md)
- **任务登记镜像**：目标同时记进通用任务登记，主播任务查询看得到；长时间无进展告警回到 Agent 注入提醒

## 运营干预入口（递话 / 硬取消 / 断连恢复）

- **递话 `receive_prompt`**：纯文本留言（主播经 `framework_prompt`、运营经 REST），不派新任务、不进任务登记——文本入消息队列 + 唤醒；入队按来源加 `[运营原话]` / `[主播补充]` 标签，冲突时原话与游戏结果优先于转述
- **硬取消 `cancel_task_now`**：先向游戏直连取消在跑目标，再了结委派记录；直连取消失败照实记日志——停手回执里写明哪个没停住，不静默
- **MCP 断连恢复续跑**：私有 MCP 恢复循环装配成功后注入"连接已恢复"通知 + 解锁挂起态 + 唤醒；能力清单与事件游标按新连接重新读取

入口设计见 [ADR-034](../decisions/034-agent-intervention-primitives.md)；escalation 记录状态语义见 [ADR-035](../decisions/035-escalation-record-semantics.md)。

## 工具契约

**注册名 = `<Provider名字>_<工具名字>`**，分隔符 `_`；前缀由模块声明、ToolRegistry 一处拼接。Provider 名全局唯一、用全名（`minecraft` 禁缩写）。

### 决策工具（LLM 可见）

模型读到的逐工具行为说明（参数怎么填、什么场景用、写什么内容）只有一处：提示词「你的工具」节（`src/agents/minecraft/prompts/amaidesu_minecraft_agent.md`）。这里只登记注册名与职责边界。

| 工具 | 职责一句话 | 行为说明 |
|---|---|---|
| `maicraft_observe` / `maicraft_lookup` / `maicraft_execute` / `maicraft_goal` | MaiCraft v1 的游戏端工具，registry 动态发现（每任务重新拉取） | 提示词「你的工具」 |
| `minecraft_todo` | 待办文档，任务分解与推进由 LLM 自主决策 | 提示词「你的工具」 |
| `minecraft_notebook` | 工作笔记，跨批次结论；对话历史会整理、笔记不会 | 提示词「你的工具」 |
| `minecraft_rules` | 持续有效的规矩，按条增删、合计有上限 | 提示词「你的工具」 |
| `minecraft_skill` | 按名读可复用操作手册；目录由本地直播策略与 MaiCraft `resources/list` 合并，MaiCraft 没连上时远端技能消失 | 提示词「你的工具」 |
| `minecraft_drawing` | 建筑图纸后台异步生成，Mod 校验被拒带错误重画（上限按配置） | 提示词「你的工具」 |
| `minecraft_report` | 玩家→主播唯一上报出口（delivery / escalation） | 提示词「你的工具」 |
| `minecraft_problem_feedback` | 问题反馈：工具或能力层面的问题附程序采集的证据记给开发者，记录不读回给模型 | 本节下文「证据采集」 |
| `minecraft_context_recall` | 按编号分页读原文或用关键词找片段及关联公屏 | 「对话管理与压缩」「本场短期记忆」 |

宿主侧边界（不进模型工具列表）：

- **看画面**（`observe(what="picture")`）：文字块当观察进历史；图按额度挂在下一次请求尾部看一次，不能看图的模型经视觉模型转文字。每任务次数与两次最小间隔的额度在 `[agents.minecraft.picture]` 配置段，超了不调 Mod；这一段里还有画面最宽像素，超过的画面在发给模型前等比缩小
- `maicraft_events` 只给宿主读，MaiCraft 回执里指向它的 `next` 下一步建议在交给模型前去掉；截桌面的 `vision_look_at_screen` 不交给游戏 Agent 的模型（截的是整块显示器，看游戏画面用 picture 视图）

**主控期动态放行的跨 Agent 工具**：`framework_commentary`（提交解说意图，经协调器直通主播轻量 Replier 润色播出，完全绕过重型规划器）、`rundown_control`（环节 `next`/`renew` 推进流程单）、`streamer_memory_correct`（更正权威承诺表）。三者仅主控态可见，每步重算工具定义即时生效。

### 对外工具（经 ToolRegistry 注册、主播工具列表可见，不进玩家 LLM 工具列表）

- `framework_delegate` / `framework_prompt` / `framework_suggest`：委派、递话与非强杀建议通道
- 游戏主控态下指向主控游戏的委派（含 replace 强杀）与结单工具被隐藏或执行期拒绝（[ADR-081](../decisions/081-dynamic-lead-handover.md) 越界禁令）
- `minecraft_get_work_log`：只读返回眼下存档的 `{todo, notebook, recent_reports}`；笔记后面附服务端现查的当前状态快照（位置、背包、装备、数量），读的人以快照为准、笔记数字只当历史参考
- `minecraft_glance`：主播看一眼游戏——叙事事实（身体状态、背包、身边生物与设施、时段天气、记住的地点名）+ 身体手头的工作；观察编号、方位与网格是游戏 Agent 规划用的，不交给主播
- `minecraft_chat_send`：主播直发游戏公屏（被动手脚，不进本 Agent 的 ReAct 循环，仅文本输出）；游戏主控态下对主播隐藏——替角色表态归游戏 Agent 自己

### 跨渠道回复与交图

模型决定回应哪件事、是否发言、如何措辞和是否采用照片。游戏观察和经游戏核实的发言提供短期在线依据。按账号点名时，宿主核对依据并填入账号原名。普通公屏仍可自由谈论其他人。QQ 署名和直播间昵称不能提供在服依据。

游戏目标和即时观察都可以在拍照时选定便条、主动分享或暂不选用途。目标的归属由宿主保存，Mod 只执行拍摄。未选用途的照片可在交图时选便条或确认主动分享。首次选择后，同群的不同委托也不能互换照片。

群聊委托由 MaiGO 核对原便条和场次，再交 QQ 插件按原群发送。模型能继续说话和玩游戏。图片入队、宿主确认发送和群友看到图片是三个不同事实，最后一项需要收件人反馈。

### 问题反馈的证据采集

`minecraft_problem_feedback` 记录时程序自动附的证据，全部来自记录那一刻现成可取的数据源：最近几次工具调用的回执（执行路径上的有界缓冲）、当前任务的原话、最近一条含目标列表的 `maicraft_goal` 回执里的目标 purpose、向游戏 Mod 现取一次自身状态（位置与手上拿的）、两边代码版本标识、当场截图。边界：任何一类证据采集失败只缺这一类，记录照常落库；记录不读回给模型。证据条数有上限（具体值以 `problem_feedback.py` 的常量为准）；工具回执的参数与结果原样保留、不截断——截断会让复盘时看不到出错的那一段。

### 问题反馈推送

记录落本地之后，"问题反馈推送"把它送到开发者面前，两个去向并存：开发群自动推一条纯文字消息（配置了推送频道才推；消息有长度上限，对端有发送冷却与近似去重）；GitHub issue 由人起草——程序生成标题与正文草稿，人复制到 GitHub 网页开 issue、把地址贴回来，装有 `gh` 命令的机器上程序可直接创建。每次推送写一行进结果表 `game_problem_feedback_delivery`（只追加，成与不成都记，每渠道最新一行是当前结果），推送结束后发 `game.problem_feedback.delivery_finished` 事件。失败只记原因，不自动重试、不在启动时补推，管理后台页面上由人点"重发"。取舍见 [ADR-087](../decisions/087-game-problem-feedback.md)。

## 对话管理与压缩

游戏行动只保留近期原文。游戏 Agent 每次行动时读最新的待办、笔记、目标和现场证据。旧记录可以移出请求，程序不调用模型重写历史。选择这种做法的依据见 [ADR-091：游戏上下文与模型自主性](../decisions/091-game-context-and-autonomy.md)。

- 角色说明、任务原话和操作边界保留在前部。交接时的跨场记忆作为有时效的开局背景，随旧经历移出。切换环节时不把这份背景重新写入任务要求。
- 近期双向公屏和运营补充独立于操作历史。用最近的交谈找回有关的早期发言，连同相邻回答按时间展示。邻近只表示时间关系，不能证明谁答应了什么。私聊不进入公开对话检索。
- 当前任务状态、本次时刻和临时画面在发出请求时组装，不追加进操作历史。任务状态会带出已确认的背包读数，后台取证更新读数也不额外触发一次决策。
- 说明书按文档键保留最新一份，开局资料也计入说明书预算。超过额度时从最早查阅的文档开始移出，调用和结果始终成组。单条资料本身无法放进请求时，保留预览和可分页取回的原文。
- 大型目录结果保留部分条目、明确查询的目标与原文编号。已省略的清单不能证明某项不存在。更早的操作按完整调用组移出，调用尚未全部返回时保留整组。超大的单项工具回执可以单独改为预览与原文编号。
- 原文在当前任务内按编号分页取回，也可按关键词查片段。开新任务或切换存档后旧编号不再有效。进程重启后，工作资料按存档恢复。续播时从同场同存档的公开聊天中补读近期对话，保留发言人和原始时间。补读不会触发发言或操作。原文编号仅在当前进程和任务内有效。
- 预算包括工具说明和临时内容。固定输入和当前状态本身超出预算时记录告警，继续尝试发出请求，不停下来等摘要。

游戏 Agent 开局读取现场和最近目标列表。中断或死亡后，已完成部分和剩余项随目标结果保留，过期的位置和背包读数清空。续播时按当前目标列表核对待答决策，只唤醒仍待回答的问题。模型根据回执决定如何继续，系统不自动重发交付或继续已取消的操作。

## 本场短期记忆（`short_term_memory`）

短期记忆在内存中维护，开新场和下播时清空。续播可从已有公开记录恢复，不额外保存一份聊天。

- 收录两类短文本：玩家游戏公屏/私聊（有界滚动，默认上限 `DEFAULT_MAX_PLAYER_CHATS`，在 short_term_memory.py）、当前存档工作文档切片（笔记段落、钉住规矩，按内容指纹增量更新）
- 召回：中文两字切分关键词 + 可选向量余弦混合；未配嵌入或向量未就绪时无缝退化为关键词路径
- 消费入口：主控态 `[脑中闪过]` 被动闪回、`minecraft_context_recall` 工具、合批时的被动检索预取（私聊正文除外）
- 时间衰减用 Agent 注入的单调时钟域，避免事件自带的墙钟毫秒与计时错位

## 事件契约（确定性系统事件，无 LLM 自觉汇报）

| 事件 | 触发 |
|---|---|
| `game.report` | LLM 调 `minecraft_report`（delivery/escalation），或委派态批次自然终止时代发停了没交付（undelivered）；主控态不发 |
| `game.problem_feedback.recorded` | LLM 调 `minecraft_problem_feedback` 记录成功；只推给管理后台（右上角通知，以及直播控制台时间线的问题反馈卡片，直播与回看都会出），不唤醒主播、不落 game_events 表 |
| `game.problem_feedback.delivery_finished` | 问题反馈推送结束（成与不成都发，载荷带渠道、成败与失败原因）；只推给管理后台，不唤醒主播、不落 game_events 表 |
| `game.attention_required` | 身体处理不了的生存需求、角色死亡、任务期间身体先处理的急事、急停与撤单的停手回执；只叙事、不打断任务 |
| `game.error` | 工具执行异常 / LLM 调用失败 / 无 LLM fail-fast |
| `game.milestone` | 步进完成（Mod 自带结论句的进展）与名册认出的死讯 |
| `game.body.*` / `game.chat.received` / `game.self.chatted` / `game.player.interacted` / `game.place.*` | 由两条附属采集器与 Agent 的落库转发发出（语义见 [事件系统](event-system.md)） |

事件 payload 复用 `GamePayload`（`game="minecraft"`）；上报同时进内存 `recent_reports`（保留条数上限 `MAX_REPORTS`，在 state.py）。

## 配置

配置段与键的全集（含默认值）以 `src/agents/minecraft/config.py` 的 Schema 为准，此处只列键名与含义：

- `[agents.minecraft]`
  - `events_wait_ms`：跟踪后台目标时一次读事件流最多等多久（MaiCraft 上限 60 秒）
  - `events_retry_interval_ms`：附属采集器连不上 Mod 或读失败后的重试间隔（逐次加长，最长 60 秒）
  - `commentary_guard_window_ms`：解说前提守卫的瞬态暂扣窗——世界操作目标刚下达后窗内提交普通解说会被拒回，防结果尚未落稳
- `[agents.minecraft.context]`：工作上下文预算（token，按模型窗口比例换算，`max_tokens` 设 0 表示不封顶）——`window_ratio` / `max_tokens` / `prepare_ratio` / `target_ratio` / `recent_turns` / `doc_exempt_max_tokens`
- `[agents.minecraft.mcp]`：Agent 私有 MCP（位置即归属，owner_agent="minecraft"）——`enabled` / `url`
- `[agents.minecraft.picture]`：看画面的额度——`max_per_task`（每个任务最多看几次，0 = 不让看）/ `min_interval_ms`
- `[agents.minecraft.step_picture]`：行动步画面——每个行动步请求前自动拍一张当前视角，不占看画面额度
- `[agents.minecraft.problem_feedback.push]`：问题反馈推送——`maigo_group`（往哪个开发群频道推，值是 infra.toml 登记过的频道别名；默认空串 = 不推送；GitHub issue 的"起草"不需配置）
- `[agents.minecraft.drawing_builder]`：建筑图纸生成（minecraft_drawing 工具）——`enabled`（总开关，关闭时工具不进模型工具列表）/ `max_validation_retries`（图纸被 Mod 校验拒绝后的重画上限）

- `lead_mode`（`"dynamic"` / `"streamer_only"`）是框架侧主从移交配置，不在此段（见 [ADR-081](../decisions/081-dynamic-lead-handover.md)）
- 主控态的防空转上限、有界短休眠时长、LLM 失败阈值与冷却、被动闪回超时是代码常量（构造参数默认值），不在配置文件
- 游戏公屏门控的合并窗、截留上限、冷却与旁听滑窗大小，玩家互动节流的间隔与次数，均为代码常量

配版本同步规则：配置结构变更升该文件 `[meta].version` 并保证漂移写回（见 [ADR-014](../decisions/014-config-six-file-refactor.md)）。

## 解耦边界

- 通用 MCP 层只归一化协议数据；MaiCraft v1 的返回格式、目标运行状态与事件流语义只在 `maicraft.py` 解读一次
- 工具失败作为错误观察返回 LLM（`error.code` 与 `error.fields` 原样保留），由模型按错误原因调整行动，确实无法推进时上报具体阻塞
- 内容特有逻辑内聚 `src/agents/minecraft/` 包（加内容=加包+配置，框架零改动）；框架与主播侧不出现游戏名（[ADR-018](../decisions/018-game-agnostic-boundary.md)）
- 两条附属采集器挂装配期、随本 Agent 一同开关，不进 `collectors.toml`（见 [ADR-038](../decisions/038-agent-companion-collectors.md)）
- 附属采集器的连接与游标自带，不与 Agent 共用——事件流按读者各自的游标读，互不影响
- 游戏侧请求播音只经 `framework_commentary` 单向提交，绝不直连 TTS/字幕，也不订阅直播间弹幕（[ADR-081](../decisions/081-dynamic-lead-handover.md) 越界禁令）

## 相关文档

- 组件图与目录结构以代码为唯一事实源（`src/`、`ToolRegistry`）
- [架构叙事](v2-architecture.md) — Agent/Tool 判据推导
- [主从移交](dynamic-lead.md) — LeadCoordinator 状态机、12 时刻职责矩阵与 Dashboard 控制接口
- [事件系统](event-system.md) — game.* 事件语义单一事实源
- [组件开发指南](../guides/component/README.md) — 游戏 Agent 范式
- [使用指南](../guides/minecraft-agent.md) — 前置清单、配置与排障操作
- [ADR-013](../decisions/013-async-task-infrastructure-and-delegation.md) — 委派基建
- [ADR-034](../decisions/034-agent-intervention-primitives.md) — 干预入口
- [ADR-035](../decisions/035-escalation-record-semantics.md) — escalation 记录状态语义
- [ADR-043](../decisions/043-game-agent-interaction-shapes.md) — 交互形态
- [ADR-076](../decisions/076-delegation-one-in-hand-and-settle-on-switch.md) — 换活结单契约
- [ADR-081](../decisions/081-dynamic-lead-handover.md) — 动态主从移交
- [ADR-018](../decisions/018-game-agnostic-boundary.md) — 游戏无关边界
- [ADR-038](../decisions/038-agent-companion-collectors.md) — 附属采集器
- [ADR-069](../decisions/069-game-memory-per-save.md) — 按存档分记忆
- [ADR-040](../decisions/040-context-layering-and-checkpoints.md) / [ADR-070](../decisions/070-minecraft-background-fold.md) — 上下文分层与旧方案背景
- [ADR-091：游戏上下文与模型自主性](../decisions/091-game-context-and-autonomy.md)（含变更评审与回放场景）
