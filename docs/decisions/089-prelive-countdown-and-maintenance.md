# ADR-089：开播前候场倒计时与直播中临时维护

- 状态：已采纳
- 日期：2026-12-11
- 实现提交：与本 ADR 同批交付，按路径检索：`git log -- docs/decisions/089-prelive-countdown-and-maintenance.md`

## 背景（Context）

开播此前是瞬时动作：运营在控制台点「开播」→ `LiveSessionManager.open_session` 立即建场并发 `live.started` → 主播同一秒进入正式状态、开始流程单开场白。这让开播缺少一段准备与检查的时间：组件没预热、MaiGO 简报没提前拉、皮套与 TTS 没核对，问题往往要在播中才暴露。观众侧也没有「马上开播」的倒计时仪式感。

同时，直播中遇到 LLM 卡住、游戏崩溃、采集出错时，此前只有「继续硬播」或「直接下播」两个出口；前者会让主播对着坏掉的现场继续开口，后者会丢掉本场历史与已经积累的对话轮。

## 决策（Decision）

1. **新增候场编排 `PreliveCoordinator`**（`src/modules/session/prelive.py`）：候场阶段**不建 `live_sessions` 行**，只做勾选组件对齐、OBS 切倒计时场景、MaiGO 预签出与倒计时展示；到点或手动「立即开播」时才调用 `LiveSessionManager.open_session` 正式建场。
2. **候场期间场次归属显式阻断**：`LiveSessionManager` 增加 `prelive_active` 状态，`resolve_attribution_pk()` 在候场期间返回 `None`。否则默认的「回退最近一场已结束场次」会把候场弹幕与进房消息写进上一场直播。正式开播即解除阻断。
3. **主播候场静默**：`StreamerAgent.handle_message` 在候场期间直接丢弃观众消息，`_maybe_flush` / `_evaluate_proactive_round` 早退；候场弹幕不落库、不进缓冲、不促发决策、不说开场白。
4. **两个新事件族**：`live.prelive.changed`（单一事件 + 动作字段 `started` / `extended` / `maintenance_on` / `maintenance_off` / `finished` / `cancelled`，候场没有场次主键）与 `live.maintenance.started` / `live.maintenance.ended`（一类多注册 + 判别字段 `action`）。发布方均为 `PreliveCoordinator`。
5. **MaiGO 预签出与认领**：候场开始时以伪场次 `0` 预签出（`phase=prelive`、`countdown_ends_at_ms`、`stream_url`），提前拉好简报/话头/熟人并让其他端知道她在准备开播；正式开播时 `ensure_checked_out` 把同一 `checkout_id` 改挂真实场次主键，并心跳回写 `external_session_id` 与 `started_at_ms`，不重复签出。候场取消则 `checkin(discarded=true)` 干净作废，不留幽灵场次。
6. **直播中临时维护**：保留场次、不中断 MaiGO；OBS 切维护场景，`PreliveCoordinator` 广播维护事件。主播暂停决策与即时反应，观众弹幕仍由落库链路留档但不进待回复缓冲；结束时切回正式场景并触发一轮强制决策，把「刚才临时维护、现在回来了」的现场说明注入参考段。候场中的维护等价于暂停倒计时，恢复后按冻结的剩余时长继续。
7. **OBS 演播室补强**：`[tools.studio.obs.config]` 新增候场/正式/维护三个角色场景名与 `expose_llm_tools`（默认关闭，连接只供控制台与开播流程使用）；连接自检文本源缺失只告警、不再拆掉整条连接；新增只读场景查询端点。
8. **配置**：`infra.toml [prelive]` 提供开关、默认倒计时、直播间地址与三个场景切换开关；纯新增段，不迁移存量配置。彩排场默认不进入候场。

## 替代方案（Alternatives）

- **用 `live.started` 加一个「候场中」状态位表示候场**：否。候场会因此被算进正式场次时长、弹幕落库，开场白也会在观众还没看到正式画面时说出；与「彻底隔离」的目标相悖。
- **候场期间照常收录弹幕、开场时再说一句「刚才有人提前来了」**：否。运营明确要求候场不落库、不污染历史，也不希望主播在倒计时画面背后开口。
- **直播故障时直接下播重开**：否。会丢掉本场对话历史、MaiGO 签出句柄与观众正在等待的连续性；维护态保留场次即可恢复。
- **让主播模型自己读健康墙决定是否维护**：否。健康自检是运营动作，不该占用决策轮与提示词；控制台聚合既有健康墙与 OBS 场景查询即可。

## 后果（Consequences）

- 开播多了一段可选准备时间：运营可在倒计时里改时长、切维护、立即开播或取消；到点即使自检项有红灯也正常开播。
- 新阶段与新事件进入事件名与提示词两侧；`live.prelive.*` / `live.maintenance.*` 成为主播可订阅的场次生命周期前缀。
- MaiGO 与 QQ 端可利用 `phase=prelive` 在倒计时阶段提前喊人，正式开播后按同一 `checkout_id` 不重复喊；直播间链接通过 `stream_url` 原样透传，避免被模型文本脱敏误伤。
- 维护态让直播中排障不再丢场次；恢复发言只拿一句现场说明，不把技术细节念给观众。
