# GLOSSARY

本项目的领域词汇。给概念起名、写文档、写注释、写提交信息时用这里的词；表里没有的概念，用最朴素的既有说法，不要自造同义词。

每条只说**它是什么**，不写"它做什么"——行为细节、数值与边界在各自的文档与代码里。`_Avoid_` 列的是同义旧称与常见误称，代码、注释、文档一律不用它们。

「嘴」这个词不作禁用：它还用来指虚拟形象的口型。委派与记忆相关概念一律用本表正名，不用「账」字系旧称（见各条目的 `_Avoid_`）。

## 主播决策与表达

**规划器**:
每批新弹幕进来后想一遍该说什么的模型。对应代码里的 `Planner`。
_Avoid_: 决策层, 决策侧, 决策环节, 决策核心

**回复器**:
把规划器定下的东西变成她说出口的台词的模型。对应代码里的 `Replier`（src/agents/streamer/replier.py）。上游 MaiBot 同位组件名为 Replyer（-y 旧拼法），引用上游代码/文档时保留原名。
_Avoid_: 表达层, 表达侧, 表达引擎

**即时反应**:
游戏里出突发状况时不等规划器就出声的通路。对应代码里的 `Mouth`。
_Avoid_: 快嘴

**场景失效令牌**:
一句在途语音挂在哪个场景周期的作废凭据：场景突变到达即作废，作废后未播的句子不再出声。对应代码 `src/agents/streamer/scene_token.py` 的 `SceneToken`。
_Avoid_: 失效信号, invalidated 信号

**场景令牌发放**:
按游戏持有当前场景失效令牌并在场景突变时作废它的职责。对应代码 `SceneTokenIssuer`。
_Avoid_: 发牌, 危险结束信号

**决策回合**:
一轮决策：一批新弹幕进来，规划器想一遍该说什么、说不说。对应 `SessionScope.open_window()`。
_Avoid_: 决策窗, 决策批次

**在途台词**:
已生成、已受理进发言管线、还没记为已说的台词（多数时候在等播放空档）。近逐字复读守卫在生成时点把它并入比对样本，前一句还在排队时这一句不会照抄。对应代码 `SpeechDispatcher.staged_texts()`。
_Avoid_: 队内文本, 暂存文本

**出声前核对**:
决策台词出声前，与即时反应已说过的话核对是否重复。对应代码 `mouth_reconcile.py`。
_Avoid_: 出声前对账, 对账件, 嘴对账

**发言要点**:
规划器写给回复器的材料，说明这轮要说什么。对应 `topic_summary` 与 `reply_guidance`。
_Avoid_: 交接稿, 交接材料, 交接单

**上下文占用**:
一次请求的输入 token 占模型上下文窗口的比例。派生说法：单笔峰值占用（全历史里最大一笔的占比）、单笔输入 tokens（每笔调用的输入量）、分段占用（单次调用的分段构成）。看数的页面：WebUI 的 LLM 用量页与控制台决策卡。
_Avoid_: 水位, 上下文水位, 占用水位

## 场次与记忆

**场次**:
一次开播到下播。对应表 `live_sessions`。

**场次标题**:
一场直播的名字，开播时是开播时刻，下播整理后由模型改成一句话。对应表列 `live_sessions.title`。
_Avoid_: 场次名

**观众话题摘要**:
后台维护器每轮用一句话概括"观众弹幕在聊什么"（≤80 字），落库 `timeline_summary`/`topics` 表并经事件实时推给控制台展示。与「发言要点」（Planner 决策载荷里的 `topic_summary`，主播这轮要说什么）是两个概念。对应事件 `streamer.audience_topic_summary`、接口 `GET /api/v1/streamer/audience-topic-summary`。
_Avoid_: 话题摘要（与发言要点的载荷字段名混淆时）, 聊天总结

**场次概览**:
下播后模型写的"这场发生了什么"，给人回看与查找用，不进记忆。对应表列 `live_sessions.overview`、代码 `SessionOverviewWriter`。
_Avoid_: 场次概要, 概要

**准备下播**:
运营发起后、由主播自行收尾并结束场次的阶段。对应事件 `live.wrapup.started` / `live.wrapup.cancelled`（状态位在 `LiveSessionManager`）。

**复盘**:
一场播完后回看它的数据与材料，对应 WebUI 的场次复盘页。对应路由 `/review`、组件 `SessionReview`、接口前缀 `/api/v1/review`。

**复核**:
对已生成内容的人工检查动作。仓库里三处各管一摊：切片复核（`useClipReview`，选哪些段由人定）、记忆复核（`memory_review`，类 `MemoryReviewRepo`）、结算复核（`settle_state` 的 review/reviewed）。与「复盘」无关。

**承诺表**:
她当众答应过、还没兑现的事，一行一条。对应表 `commitments`。
_Avoid_: 承诺账本, 记忆账本

**MaiGO**:
独立部署的常驻共享记忆服务（独立仓库，非 MaiBot 本体）：直播端 Amaidesu 与 QQ 端 MaiBot 各自经 HTTP 连它，靠它做跨端记忆与消息中转。对应包 `src/modules/maigo_sync/`、配置段 `[maigo_sync]`、WebUI「Maigo 同步」页（路由 `/maigo-sync`，页签「同步记录 / 同步内容」）。
_Avoid_: 跨端记忆中心, 共享记忆中心

**MaiGO 生命周期入口**:
MaiGO 同步桥按消费角色拆出的三个对外接口之一：组合根与场次编排用——事件接线、启停、候场预签出、开播签出、下播签入回推与信令回调绑定。对应代码 `src/modules/maigo_sync/lifecycle.py` 的 `MaiGOLifecycle`，经 `MaiGOBridge.lifecycle` 访问。
_Avoid_: 生命周期 facet

**MaiGO 播中视图**:
三个对外接口之二：主播 Agent 与跨端工具在直播期间读取签出内容（冻结简报、虚拟话头卡、熟人映射、未了结约定）、上报播中心跳、调用发群/便条/留言板能力的入口；播中心跳泵与留言板端名册也在此。对应代码 `src/modules/maigo_sync/agent_view.py` 的 `MaiGOAgentView`，经 `MaiGOBridge.agent_view` 访问。
_Avoid_: Agent 读侧, 读侧 facet

**MaiGO 同步观测面**:
三个对外接口之三：Dashboard「Maigo 同步」页与健康墙 maigo 域用的只读查询——快照、历史回填观测、待补推清单、远端分支概览。对应代码 `src/modules/maigo_sync/sync_status.py` 的 `MaiGOSyncStatus`，经 `MaiGOBridge.sync_status` 访问。
_Avoid_: 观测 facet

**签出**:
正式场开播时直播端向 MaiGO 声明"我在播"，一次取走本场要用的跨端简报、话头卡与熟人映射。对应方法 `MaiGOLifecycle.ensure_checked_out()`、服务端接口 `sessions/checkout`。
_Avoid_: 检出

**签入**:
下播整理完成后直播端把本场档案、承诺变更、玩家互动与社交事实回推给 MaiGO。失败按退避重试，重试用尽落盘待补推队列（`maigo_checkin_pending.jsonl`），下次启动补推；成功则把当次载荷留档（`maigo_checkin_sent.jsonl`，类 `CheckinSentLog`），供「Maigo 同步」页同步内容页签查看。对应服务端接口 `sessions/checkin`。
_Avoid_: 签回

**同步内容**:
「Maigo 同步」页内容页签：看这个同步端与 MaiGO 之间实际交换了什么。同步记录按回填断点文件枚举已推条目并回查本地库展示（`SyncedContentReader`），签入/接收按旁路留档展示；接收留档文件 `maigo_received.jsonl`（类 `ReceivedItemLog`），记开播简报、跨端便条与话头选用。留档只覆盖功能上线之后的同步。
_Avoid_: 同步明细, 内容同步

**历史回填**:
首次连通 MaiGO 后把本地库近期正式场记忆分三层低速补推：L1 主线事件、L0 原件记录、L2 实体关系图谱；每批成功即落盘断点（`maigo_backfill_state.json`），中断后下次启动续传。对应代码 `StartupHistoryBackfiller`。
_Avoid_: 历史同步, 回填同步

**跨端便条**:
播中经 MaiGO 实时送达直播端的托付事项或口信（来自副屏群聊/私聊），主播办理后状态与结果回传副屏。对应代码 `LiveSignalEntry`、服务端表 `session_signals`。
_Avoid_: 跨端信令, 实时便签, 托付单

**留言板**:
MaiGO 上各端常驻的留言板：一个端贴一条留言并提及别的端（可带链接或附图），被提及的端在签出、动态视图或实时通知里拿到。留言只是通知，收到的一方自己决定做不做。对应代码 `src/modules/maigo_sync/board.py`、工具 `maigo_post_board_message`。
_Avoid_: 跨端留言墙, 公告板

**留言**:
留言板上的一条内容，也是贴留言端在 MaiGO 的一条原始事件；带提及与材料（链接/图片）。对应代码 `BoardMessageEntry`、服务端接口 `board/messages`。
_Avoid_: 留言条, 板上帖子

**提及**:
一条留言指名留给哪些端（`to` 字段，不能提及自己）；被提及的端读到即记已读，提及本身只是提醒，不构成要求。
_Avoid_: @, 指派

**跨端约定**:
开播签出时从 MaiGO 取回的、她在别的端立下的公开约定，记忆摘要里标着 `跨端约#N`（N 是 MaiGO 侧的编号，不在本地承诺表内）；场内可用更正工具结案，结案只同步 MaiGO 并在 `memory_corrections` 留一行本地记录（只记录，本地无对应行可改）。
_Avoid_: 跨端承诺

**来源群**:
跨端约定从 QQ 群消息里提取时，MaiGO 记下的约定来源群名（签出接口的 `source_group` 字段）；约定注入文本里标注为「群「某群」」，供她交付委托成果（如发照片）时对照频道名录选对目标群。服务端未升级或约定不来自群聊时为空，注入文本不显示。
_Avoid_: 委托群, 所属群

**场次档案**:
一场直播里值得下次提起的事，一行一条，带她的原话。对应表 `archive_lines`。
_Avoid_: 场次回顾, 档案账本

**迁移记录表**:
记录哪些数据库迁移已执行（`schema_migrations` 表，按脚本指纹校验一致性）。
_Avoid_: 迁移账本

**档案快照**:
接着前几场仍然成立的事，记忆摘要读它。对应表 `archive_snapshots`。
_Avoid_: 滚动快照, 快照账本

**记忆摘要**:
一直放在规划器系统提示词末尾的记忆内容。对应代码里的 `MemoryBrief`。
_Avoid_: 常驻简报, 常驻记忆, 记忆简报

**记忆线索**:
每批弹幕进来时算出的"这一批她该想起的事"，按内容分承诺线索、老观众线索、玩家线索、往事线索、老梗线索，另有遗忘回执。对应代码里的 `MemoryCues`（单条载体 `_Card`，日志表 `memory_cue_log`）。
_Avoid_: 线索卡, 提示卡, 记忆卡

**回忆工具**:
她想查旧事时自己按关键词调用的查询工具。对应工具 `memory_recall`。
_Avoid_: 回想工具, 记忆工具

**事实快照**:
即时反应开口前读的一份当前处境事实（游戏状态、眼前玩家、刚发生的事）。对应代码里的 `SceneInputs`。
_Avoid_: 现场卡, 现场快照, 快照卡

## 游戏

**存档**:
游戏里保存下来的那份进度，Minecraft 里就是一个持续存在的世界，跨多场直播。对应代码里的 `save_id`。

**游戏公屏**:
游戏里所有人都能看到的聊天频道；直播间弹幕不叫这个。对应表 `game_chat`。
_Avoid_: 公屏, 游戏公共聊天

**游戏公屏自发言**:
她自己发到游戏公屏的一句话（区别于收到的玩家公屏消息）。对应前端条目种类 `self_chat`，事件源头是 `game.self.chatted` 与 chat 能力调用。
_Avoid_: 自发言, 自聊天, 她的公屏消息

**委派**:
主播交给游戏 Agent 去做的一件事。对应代码里的 delegation。
_Avoid_: 派单

**工作**:
游戏 Agent 正在负责的一件事，有原始意图、来源、已经做到的部分和待确认的部分。来源可以是**委派**，也可以是自主主控下自己选定的目的。同一段主控可以先后做不同的事。

**本次执行**:
游戏 Agent 从接手一件**工作**到交付、搁下、收手或失去主控的一段时间。重新接手时开始新的一次执行，原工作及进度保留。一次执行可以跨多轮推理。

**一轮推理**:
模型读完这一轮现场后给出的一次回应，可能包含零个、一个或多个工具调用。

**目标**:
要求 Mod 在游戏中达成的一个结果。按顺序做几件事可以组成一个带步骤的目标。

**目标运行**:
Mod 对一次**目标**的实际推进及其结果。一个目标运行从开始到结束可以暂停、提问和恢复多次。

**交付**:
执行方明确向发起方说明本次委派达成了什么，提供相应事实并结束这件委派。发起方自行认定做完、模型暂时没话说、游戏目标结束都应分别表述。

**未交付**:
本次委派执行已经收工，执行方没有给出交付结论。保留已发生的变化和未完成项，允许后续另行接续。

**委派记录**:
主播交给游戏 Agent 的事，一行一条，记受理与了结状态。对应代码 `DelegationRecords`（委派受理）与 `TaskRecords`（内存任务记录）。
_Avoid_: 任务账本, 委派账本, 账本, 收口

**周期复位登记表**:
游戏 Agent 五个生命周期入口（接主控、交主控、委派收手、开新任务、换存档）共用的状态清理清单：每个字段登记一行（清理动作与适用的生命周期档位），执行器按各入口声明的档位组合跑表。对应代码 `cycle_reset.py`。
_Avoid_: 手写清理清单

**游戏事件时间线**:
游戏里发生的事按顺序折叠成的一行行记录。对应代码 `GameTimeline`。
_Avoid_: 游戏事件账本

**解说前提守卫**:
游戏 Agent 提交实况解说（`framework_commentary`）前对"目标结果是否已落定"的两条件校验，命中即拒回让模型稍后重写。对应代码里的 `CommentaryPremiseGuard`。
_Avoid_: 解说门, 暂扣闸

**解说推测**:
游戏 Agent 经实况解说提交（`framework_commentary`）的 speculation 字段交给主播的、还没查证的方向性猜想；主播润色时以推测的口气转述，与已核实事实分开。对应 `CommentaryRequest.speculation` / `DecisionPlan.speculation`。
_Avoid_: 判断栏（易读成断言）

**流程单**:
导演预写的直播环节清单。对应代码里的 `Rundown`。
_Avoid_: 节目单, 环节表

**行动步画面**:
每个行动步（游戏 Agent 的一次推理请求）发出前，宿主自动拍的一张角色当前视角画面，挂在当次请求尾部、只在当次可见；不占模型主动看画面的额度。对应配置键 `agents.minecraft.step_picture`（类名是代码位置，不是契约）。
_Avoid_: 自动截图, 步进画面

**游戏玩家档案**:
单个游戏玩家与她的往来履历：现名与曾用名、打招呼、送礼、切磋。对应表 `game_players` 与 `game_player_interactions`。

**玩家身份注记**:
运营者手动维护的一句话，说清某个游戏账号背后实际是什么（例如观众挂在游戏里跑的 AI 玩家）。【游戏里的熟人】短表渲染时附在账号名后，防止把挂名账号当成账号主人本人。对应列 `game_players.identity_note`、常量 `MAX_IDENTITY_NOTE_CHARS`。
_Avoid_: 玩家备注, 身份标签

**玩家线索**:
从游戏玩家档案里取出、随记忆线索推给规划器的条目，写着这位玩家是谁、跟她有过什么往来。对应代码里的 `render_player_card`。
_Avoid_: 玩家卡

**问题反馈**:
游戏 Agent 遇到工具或能力本身的问题时，自己调工具记下的一条记录——类型、想做成什么、实际怎样，加程序附上的证据。对应工具 `minecraft_problem_feedback`、表 `game_problem_feedback`、管理后台的"问题反馈"页。
**解决状态**：一条记录处理完毕与否，只有人在后台标。存储两值 `open`/`closed`，页面显示 未解决/已解决；关闭原因三值 `resolved`/`duplicate`/`not_planned`，页面显示 已解决/与另一条重复/不打算修。
_Avoid_: 求助, 求助记录, 上报, issue（"上报"指工作上报 `minecraft_report`，"求助"指升级求助，两者是别的东西）

**问题反馈推送**:
把她记下的问题反馈推到开发群（配置了频道才自动推一条消息）或开成 GitHub issue（程序起草标题正文、人开或用 `gh` 命令创建），每次推送结果记一行。对应代码里的 `ProblemFeedbackPushService` 与 `build_issue_draft`、配置键 `agents.minecraft.problem_feedback.push.maigo_group`（类名与键名是代码位置，不是契约）。
_Avoid_: 上报, 发送（"上报"指工作上报 `minecraft_report`；"通知"指管理后台右上角弹窗）

**issue**:
问题反馈经起草并发送到 GitHub 仓库后变成的那一张单子。只指 GitHub 上的工件，不指她记下的记录本身。
_Avoid_: 用 issue 指代问题反馈

## 观众与人设

**老观众**:
来过几场以上、认得出来的观众。
_Avoid_: 熟客, 老粉

**交往明细**:
观众对她的交往事件原始记录，两张表：进房明细 `viewer_visits`（每次进房一行，不去重）与点赞明细 `viewer_likes`（每次聚合推送一行）。`viewers` 表上的来访场次等累计数字是这里的派生缓存。
_Avoid_: 到场表, 互动明细

**到场人数**:
一场里进过房的去重观众数（按进房明细 `COUNT(DISTINCT viewer_id)`）。与「累计观看人次」（平台 UV 推送）口径不同：前者只数认出身份的进房者。
_Avoid_: 到场人次

**身份解析**:
主播侧把外部 ID 或称呼判定"是谁、在不记录名单里吗"的统一实现，外部 ID 种类全集也登记在此。对应代码 `src/agents/streamer/identity.py`。

**老梗栏**:
运营者手写的直播间老梗，只进规划器提示词。对应配置 `inside_jokes`。
_Avoid_: 梗栏

**观众定下的事**:
档案行的一种出处：观众起的名字、定的设定或梗，她当场接受过，经人批准写成档案行。
_Avoid_: 观众来源, 观众定的
