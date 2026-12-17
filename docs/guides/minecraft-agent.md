# Minecraft Agent（minecraft）使用指南

`minecraft` 是一个**委派型**游戏 Agent（AI 玩家）：主播用自然语言交代目标（"先建个庇护所"），它自己拆解步骤、调 Mod 工具执行、做完上报总结。它有自带的决策 LLM，空闲时零消耗。与遥控型游戏 Agent（文字冒险 / 2048，主播直接调工具操作）的分工见 [ADR-043：游戏 Agent 交互形态](../decisions/043-game-agent-interaction-shapes.md)；任务生命周期与终止语义的设计细节见 [MinecraftAgent 设计](../architecture/minecraft-agent.md)。

## 前置清单

1. **Minecraft + MaiCraftMod 就绪**：安装 [MaiCraftMod](https://github.com/Mai-with-u/MaiCraftMod) 并进入世界。Mod 内置 MCP 服务端，本机默认端点 `http://127.0.0.1:8766/mcp`。
2. **填决策模型**：`config/model.toml` 的 `minecraft` 档位填入模型——这是 AI 玩家自己的决策档位（与主播的 `planner` / `replier` 同理，用途名由代码固定）。不填的话委派下去无法推理。
3. **启用 Agent**：`config/agents.toml`：

   ```toml
   [agents]
   enabled = ["streamer", "minecraft"]
   ```

4. **MCP 端点（通常不用改）**：默认已指向 MaiCraft 本机默认端口；Mod 侧改过端口时才需要配：

   ```toml
   [agents.minecraft.mcp]
   enabled = true
   url = "http://127.0.0.1:8766/mcp"
   ```

两个附属采集器 `maicraft_attention`（AI 玩家的身体遭遇叙事流）与 `maicraft_chat`（游戏内他人聊天）随 `minecraft` 一同开关，不进 `collectors.toml`、无需单独配置。

## 工作原理（一分钟版）

空闲时只有一条挂着的事件长轮询，零 LLM 消耗。主播委派或递话 → 文本入队唤醒 → 一个任务批次：代读开局资料（身体/场景/目标清单）→ LLM 推理出工具调用 → 经 MCP 交给 Mod 执行 → 批次终止判定 → 回到空闲。交给 Mod 后台执行的目标（挖矿、建造）由宿主盯着事件流，结束后才带结果唤醒下一批——LLM 不轮询等待。

## 主播侧工具清单

| 工具 | 作用 |
|------|------|
| `framework_delegate` | 委派目标（自然语言指令，不写步骤） |
| `framework_prompt` | 中途递话（补充指示，不派新任务） |
| `minecraft_get_work_log` | 读工作文档（待办、笔记、最近上报） |
| `minecraft_glance` | 看一眼游戏（叙事用的事实 + 手头工作） |

AI 玩家自己用的工具（`maicraft_*`、`minecraft_todo`、`minecraft_report` 等）不进主播工具列表——主播看结果，不替它玩。

## 观众命令

`[agents.streamer.command]` 的 `mappings` 表把弹幕命令映射为自然语言指令，经委派下发：

```toml
[agents.streamer.command.mappings]
mc = "看看周围，继续手头的活"
```

`target_agent` 留空时解析为当前唯一启用的游戏 Agent（换游戏只需改 `agents.enabled`）。表外命令一律静默丢弃（白名单机制）。

## 一次直播的典型流程

1. Minecraft 进世界，确认 Mod 的 MCP 端点就绪（Mod 侧日志）。
2. 启动 Amaidesu：WebUI 组件页 `minecraft` 运行中、工具页 `minecraft_*` 工具出现。MCP 一时连不上会有告警，恢复后自动重连。
3. 直播中主播按流程单推进："开个新坑，先建个庇护所" → 收到受理回执（任务号）。
4. 干活期间：主播用 `minecraft_glance` 看一眼进展、`game.report` 上报后向观众播报交付；观众用 `/mc` 递话。
5. 角色死亡、生存需求处理不了等大事会以 `game.attention_required` 进入主播叙事（死亡屏幕的恢复选项由 AI 玩家自己回答，回答不了会升级求助）。
6. 中途改指令用递话（主播 `framework_prompt` 或 WebUI 运营递话）；要它停手用 WebUI 的硬取消。

## 问题反馈

AI 玩家遇到**工具或能力本身**的问题时，她自己调 `minecraft_problem_feedback` 工具记一条：她填类型（想做但做不成 `blocked` / 表现不对劲 `unexpected`）、想做成什么、实际怎样，程序自动附上证据（最近的工具回执、当时的任务原话、近期目标、她的位置、两边代码版本标识、当场截图），存进本地表 `game_problem_feedback` 并发事件给管理后台。游戏世界本身的难处（怪物、材料不够）她自己解决，不记。记完接着干，不影响手上的目标；记录不读回给模型。

**在哪看**：直播中管理后台右上角会弹通知，直播控制台的时间线里也会出一张问题反馈卡片（回看时同样能看到，卡片上可直达那条记录）；全部记录在侧栏"问题反馈"页，能按类型与场次筛、点开看证据（含当场截图）；场次复盘页的"本场她记的问题"卡片按场次列出本场记录，点了直达对应一条。下播复盘的导出目录里有 `problem_feedback.md`（本场有记录时），逐条原文与证据都在。

**问题反馈推送**：她记下的问题反馈可以自动往开发群推一条消息（配置了推送频道才推，只推纯文字，有长度上限，对端有发送冷却与近似去重）；也可以开成 GitHub issue——程序生成标题与正文的草稿，人复制到 GitHub 网页开 issue、把地址贴回来，装有 `gh` 命令的机器上程序可直接创建。每次推送（成与不成）写一行进结果表 `game_problem_feedback_delivery`；失败不自动重试、不在启动时补推，"问题反馈"页里由人点"重发"。

**标记解决**：修好的问题只有人会知道，在"问题反馈"页由人标记解决（选关闭原因：已解决 / 与另一条重复 / 不打算修），解决状态、关闭时刻与原因落进表；标错了点"撤销"清回未解决。页面默认只看未解决，列表与复盘导出里已解决的记录都带状态标注。她不参与标记，记录也照旧不读回给模型。

**怎么用它报问题**：拿到一条记录后，看证据里的工具回执与两边版本标识，判断问题在游戏 Mod（MaiCraftMod）那边还是本仓库这边，再去对应的仓库提 issue。问题算哪边的问题由人看代码判断，程序不做归属判定。设计取舍见 [ADR-087：游戏 Agent 的问题反馈：本地记录与问题反馈推送](../decisions/087-game-problem-feedback.md)。

## 排障速查

| 现象 | 原因与处理 |
|------|-----------|
| 启用后完全没动静 | 正常——命令驱动，等委派或递话唤醒，空闲零消耗 |
| MCP 连接失败告警 | Mod 未启动或端口不对；同因告警已去重不刷屏，连接恢复后挂起的任务自动续跑 |
| 委派后长时间无上报 | 用 `minecraft_get_work_log` 看待办与在跑目标——后台目标要等 Mod 侧事件回来才唤醒下一批 |
| 记录出现 `waiting_for_decision` | AI 玩家上报升级等决策：递话给指令、或恢复/硬取消清空（语义见 [ADR-035：上报升级的记录状态语义](../decisions/035-escalation-record-semantics.md)） |
| 角色停在死亡屏幕 | 死亡恢复决策在等回答，主播侧会看到 `game.attention_required`；按选项回答后自动恢复 |
| 重启 Mod / 换世界后目标无响应 | 事件流编号变化属预期，旧目标按"不在了"处理，重新委派即可 |
| 她想做的事工具没有或不支持 | 她会自己记一条问题反馈——去管理后台"问题反馈"页看（见[问题反馈](#问题反馈)） |

## 开发者视角

代码位置：`src/agents/minecraft/`（自包含包，目录名即 Agent 注册名）。

- `agent.py` — Agent 主体：任务批次循环、委派/递话入口、上报
- `maicraft.py` — MaiCraft v1 返回格式与事件流语义的唯一解读点
- `goals.py` — 后台目标跟踪（事件长轮询 → 唤醒）
- `tools.py` — 玩家决策工具与对外工具清单
- `problem_feedback.py` — 问题反馈的证据模型、记录服务与证据采集
- `problem_feedback_push.py`、`problem_feedback_issue.py` — 问题反馈推送（推送服务、issue 草稿生成与 `gh` 创建）
- `skills/` — 本地直播与上报策略（玩法技能随 MaiCraft 发布，经 `skill://` 资源读），编写见 [Skill 编写与接入](skill.md)

架构与设计（为什么这样、终止语义怎么定的）：[MinecraftAgent 设计](../architecture/minecraft-agent.md)。
