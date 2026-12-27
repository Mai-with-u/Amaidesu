# 架构决策记录

本目录保存 Amaidesu 的架构决策记录（Architecture Decision Records，ADR）。ADR 用于记录重要架构选择及其形成原因，帮助后续开发者理解系统为何采用当前设计。

## ADR 格式

项目采用 Michael Nygard 提出的四段式格式：

1. **背景（Context）**：说明问题、约束条件和作出决策时已知的事实。
2. **决策（Decision）**：说明选择了什么方案，以及方案要解决的问题。
3. **替代方案（Alternatives）**：列出考虑过的其他方案，并说明拒绝或采纳的原因。
4. **后果（Consequences）**：说明决策带来的收益、代价和需要持续关注的影响。

格式参考：[adr.github.io](https://adr.github.io/)

## 何时编写 ADR

当一个决定会影响系统边界、组件协作方式、数据流、公共接口、运行时行为或后续维护成本时，应编写 ADR。尤其是以下情况：

- 存在多个合理方案，需要记录取舍；
- 决策会影响多个阶段或多个组件；
- 未来开发者可能需要了解决策背景；
- 变更难以仅通过代码或普通注释解释清楚。

ADR 记录已经作出的决定，不替代实现文档，也不用于记录迁移日志或每次代码变更的过程。

## 现有 ADR

ADR 编号按创建时间递增，不因条目删除而重排——001~004 因对应系统（管道 / 三阶段输出）已移除而不再列出，从 005 起保留编号语义（被删除条目的编号空缺以避免交叉引用失锚）；030（观众画像系统）因被当时的主播记忆改造（场次档案 + 观众画像）取代而删除，编号空缺同理保留；042（场次档案 + 观众画像）、051（长期笔记 MEMORY.md）、058（长期记忆条目化与淡出）因被 [ADR-065](065-memory-record-shadow-run.md)、[ADR-066](066-memory-injection-switch.md)、[ADR-067](067-irreversible-memory-cleanup.md) 整篇取代而删除，编号空缺同理保留；059（与 MaiBot 共用长期笔记、正本放插件）因被 [ADR-063](063-maibot-interop-published-views.md) 整篇取代而删除，编号空缺同理保留。

- [ADR-005：v2.0.0 采用 Agent + 工具 + 存储 + 编排架构](005-v2-agent-tool-architecture.md)
- [ADR-006：LLM 模拟器是官方开发基础设施，mock 采集器仅承担确定性回放](006-simulator-is-dev-infrastructure.md)
- [ADR-007：TTS 作为配置驱动基础设施（reply → utterance 事件 → 引擎）](007-tts-infrastructure-pipeline.md)
- [ADR-008：主播思考流旁路通道（控制台侧流式 / 播出侧整段）](008-streamer-thinking-stream-bypass.md)
- [ADR-009：Agent 私有 MCP 与工具归属限定（位置即归属，装配即声明）](009-agent-owned-mcp.md)（2026-09-11 修订：归属 + 名单双轴）
- [ADR-010：工具可用性手动操作（手动重连）](010-tool-availability-reconnect.md)
- [ADR-011：Rundown 流程单取代 Agenda 编排子系统](011-rundown-replaces-agenda.md)
- [ADR-012：工具可见名单机制（注册处生产侧声明）](012-tool-visibility-list.md)
- [ADR-013：异步任务基建与 Agent 委派原语](013-async-task-infrastructure-and-delegation.md)
- [ADR-014：配置体系六文件重构](014-config-six-file-refactor.md)
- [ADR-015：live_chat 单一事实源，删除 ContextService](015-live-chat-single-source.md)
- [ADR-016：版本号与发布模型（pyproject 单一声明 + tag 事实源 + main 发布线）](016-versioning-and-release-model.md)
- [ADR-017：主播 Agent 分包按接缝抽厚簇（执行抽、调度不抽）](017-streamer-agent-seam-split.md)
- [ADR-018：游戏无关边界——框架与主播侧不出现具体游戏名](018-game-agnostic-boundary.md)
- [ADR-019：ToolRegistry Provider 常驻登记与工具集刷新（工具页注册表驱动）](019-tool-registry-provider-refresh.md)
- [ADR-020：dashboard 服务层分层（api 协议转换 / services 业务逻辑 / schemas 契约）](020-dashboard-service-layer.md)
- [ADR-021：全站时间字段毫秒统一（Unix epoch 毫秒 int，原子切换）](021-millisecond-time-unification.md)
- [ADR-022：列表型配置是一等公民——整值编辑与索引回填](022-list-config-as-first-class.md)
- [ADR-023：虚拟形象平台无关边界——平台差异全关进适配器](023-avatar-platform-agnostic-boundary.md)
- [ADR-024：口型帧级通道——AudioSink 分接 + 共享分析器 + 平台渲染器](024-lipsync-frame-channel.md)
- [ADR-025：字幕单一源——装配期择流 + Warudo 字幕显示位置退役](025-subtitle-single-source.md)
- [ADR-026：虚拟形象工具清单契约——语义参数、发现协议与结构类型规范](026-avatar-tool-surface-contract.md)
- [ADR-027：动态配置段统一注册表机制——工具提供者 config 纳入校验与默认值补全](027-dynamic-config-section-registry.md)
- [ADR-028：avatar 配置迁出 tools 域——第七配置文件与虚拟形象配置结构](028-avatar-domain-config-graduation.md)
- [ADR-029：观众身份复合键与平台虚拟货币口径（platform+user_id、金瓜子标价口径、源受限实付价例外、raw 可复现性原则）](029-viewer-identity-key-and-currency-unit.md)
- [ADR-031：组件间通信通道指派规则（五维框架 + 四角落裁决 + 两阶段装配）](031-communication-channel-doctrine.md)
- [ADR-032：LLM 运行时边界与入口收口（generate 双方法 / 绑定在代码 / 用途封闭）](032-llm-runtime-boundary-and-entry.md)
- [ADR-033：LLM 思考强度控制三原则（设了才发 / 自由字符串 / 方言逃生舱）](033-llm-reasoning-effort-three-principles.md)
- [ADR-034：Agent 干预原语三件套（递话/硬取消/运营直派，传输同路记录分开）](034-agent-intervention-primitives.md)
- [ADR-035：escalation 记录状态语义修正（failed 终态改写 waiting_for_decision）](035-escalation-record-semantics.md)
- [ADR-036：Skill 系统——Agent 侧玩法经验文档（目录常驻 + 正文按需 + 环境门控）](036-skill-system.md)
- [ADR-037：视觉直连——工具图像进对话观察（内部契约带图 / 翻译层拆分 / 能力协商按需 VLM）](037-vision-direct-tool-image-observation.md)
- [ADR-038：Agent 附属采集器——只对某个 Agent 有意义的流随它一同开关](038-agent-companion-collectors.md)
- [ADR-039：场次回看事件侧以诊断事件流为事实源（默认不滚删 / 删除即降级 / 思考按请求指针懒取）](039-event-replay-diagnostics-source.md)
- [ADR-040：上下文分层与检查点（按窗口比例定预算 / 只追加 / 按章压缩 / 图只挂尾部）](040-context-layering-and-checkpoints.md)
- [ADR-041：直播画面做成采集流（变化才发布 / 事件只带句柄 / 决策回合首请求尾部看一眼）](041-live-frame-stream.md)
- [ADR-043：游戏 Agent 的两种交互形态（委派型 / 遥控型——工具清单自带玩法说明、命令可映射为工具调用、留空目标只认可接收名册）](043-game-agent-interaction-shapes.md)
- [ADR-044：玩法技能随 Mod 发布，直播策略留宿主（skill:// 资源 + 本地策略）](044-skills-over-mcp.md)
- [ADR-045：直播近况推给 MaiBot（回顾写好补事实事件 / 出站上报器推完整快照 / 插件在规划与回复前注入）](045-live-status-sync-to-maibot.md)
- [ADR-046：直播内容进 MaiBot 长期记忆（草案，暂定：整场记录回放进固定的直播间会话 / 主播的话以麦麦身份发出以触发聊天摘要）](046-live-transcript-to-maibot-memory.md)
- [ADR-047：观众身份映射（取代 ADR-029 身份键一节：账号 ID 与开放平台 ID 同行 / 同平台按昵称关联 / 超出时限转人工确认）](047-viewer-identity-mapping.md)
- [ADR-048：组件身份单一源——装配层目录表（登记点四处并两处 / registry 降纯 Schema 容器 / 漏登记失败形态改变）](048-component-identity-catalog.md)
- [ADR-049：热重载回调接缝退役（infra 归入重启段 / 零订阅者的静默假生效 / 组件重建是唯一热生效形态）](049-hot-reload-seam-retirement.md)
- [ADR-050：场次分正式与彩排（取代 ADR-006 数据治理一条的落地方式：真假按场分流 / 记忆两条线 / 模拟观众只进彩排场）](050-session-kind-live-and-rehearsal.md)
- [ADR-052：虚拟形象由面捕合成器逐帧驱动（部分取代 ADR-023 / ADR-026：平台适配器缩成驱动 / 表情跟着播放起落 / VTS 先行）](052-avatar-tracking-synthesizer.md)
- [ADR-053：主播的形象工具收成一个 avatar_act（部分取代 ADR-026 / ADR-052：平台只登记片段 / 心情慢变 / 按句情绪落地）](053-avatar-act-tool.md)
- [ADR-054：面捕合成器改用面捕规范词表（取代 ADR-052 的通用通道一条：ARKit 52 系数 + VRM 口型 / VTS 驱动照 VBridger 规范输出）](054-avatar-standard-face-vocabulary.md)
- [ADR-055：LLM 调用默认一直等，晚了就没用的用途设放弃等待时长（取代 ADR-032 运行时韧性一节的硬超时一条：按用途 give_up_ms / 到点收回切下一个模型 / 只给台词与决策设）](055-llm-give-up-wait.md)
- [ADR-056：面捕合成器加一组风格化标记（扩展 ADR-054 的词表：漫符自定名 / 配方照惯例挂 / 平台配置登记对应资源）](056-avatar-style-markers.md)
- [ADR-057：Warudo、VRChat、表情差分图也改由面捕合成器驱动（收尾 ADR-052 / ADR-053 的过渡安排：Warudo 伪装成 iFacialMocap / VRChat 走官方眼动与 VRCFaceTracking 参数 / 删掉旧的情绪订阅与前缀工具）](057-avatar-platform-drivers.md)
- [ADR-060：面捕合成器加一层身体动作（部分取代 ADR-057 的 Warudo 动作片段：站姿跟着持续的情绪自动换 / 说话时偶尔叠一个身体动作 / 手势由事件与主播点名触发 / 各平台各自翻译、做不到的跳过）](060-avatar-body-layer.md)
- [ADR-061：QQ 群里只留 QQ 麦麦一张嘴（主播托话代替直接发群：主播给要点、QQ 麦麦决定怎么说 / 直接发群与水群接管改为可选、默认关）](061-qq-group-single-voice.md)
- [ADR-062：拟人与账号运营归 MaiBot，Amaidesu 只管直播（按谁常驻划分 / 直播记忆留在 Amaidesu / 粉丝群消息由 QQ 麦麦挑了递给直播（已由 ADR-063 搁置） / 开播提示延迟确认）](062-persona-and-ops-belong-to-maibot.md)
- [ADR-063：两个身体之间只交换发布出来的东西（取代 ADR-059：笔记正本留在 Amaidesu 本地 / 发布给 QQ 麦麦看的那份 / QQ 里的约定先进插件的待收清单 / 搁置 ADR-062 的粉丝群消息递给直播）](063-maibot-interop-published-views.md)
- [ADR-064：按昵称关联观众默认关（部分取代 ADR-047 的自动关联默认：时限默认 0 / 同名一律转待确认 / 想要自动关联的人自己把天数调回来）](064-viewer-name-match-off-by-default.md)
- [ADR-065：主播记忆改按承诺表与场次档案记录（下播整理三次调用 / 承诺与场次档案两张表 / 先只写不读跑一段）](065-memory-record-shadow-run.md)
- [ADR-066：记忆注入切到记忆摘要（记忆摘要 + 线索推送 + memory_recall / 旧三份记忆停写并退出提示词）](066-memory-injection-switch.md)
- [ADR-067：清掉旧记忆的存储遗留（删三处旧结构 / 把库文件旁的旧笔记目录移进迁移备份 / 复盘页可按句删除）](067-irreversible-memory-cleanup.md)
- [ADR-068：观众数据可自行删除与保留期（忘了我命令 / 宽限删除 / 不记录名单 / 保留期默认不删）](068-memory-privacy-retention-and-forget.md)
- [ADR-069：游戏里的记忆按存档分开（细化 ADR-066 的挂游戏口径：游戏 Agent 报眼下的存档 / 整理时按台词时刻记下存档 / 别的存档里的事不催、不当成眼前的事）](069-game-memory-per-save.md)
- [ADR-070：MC 上下文由模型在后台主动折叠（扩展 ADR-040 的工作层整理：同前缀整理请求 / 原文进块库可取回 / 到预算线先收起不等摘要）](070-minecraft-background-fold.md)
- [ADR-071：场次档案改为档案快照（修改 ADR-066 记忆摘要的档案口径：快照只引用原行 / 模型只挑不改写 / 超出上限按固定规则取舍 / 冷启动接住升级前几场）](071-rolling-session-archive.md)
- [ADR-072：直播记忆的混合检索与被动想起（取代主播记忆边界里"不做语义检索、不做 embedding"：派生索引 / 关键词与语义两路按名次融合 / 每批决策前按地点、触发词、意思相近推记忆线索 / 语义一路配置了才开）](072-memory-hybrid-search-and-passive-recall.md)
- [ADR-073：整理结果的人工审核（整理照旧自动生效 / 人改过的行只有人能动 / 放回的行排在快照最前 / 每次改动留记录 / 整理单独一个模型档位）](073-settlement-human-review.md)
- [ADR-074：观众定下的事经人批准进记忆（修改设计公理 1：观众的话只有经人批准、且她当场接受过，才进跨场记忆 / 她说欠着、承诺表里找不到的事同样只列候选）](074-viewer-defined-memory-needs-approval.md)
- [ADR-075：游戏里的人按 UUID 认（玩家表放 Amaidesu / 只自动记她亲身经历的互动 / 对某位玩家的承诺按两条证据路径核对 / 玩家与观众对号由运营者确认且永不告诉她 / 删玩家与游戏公屏"忘了我"）](075-game-players-by-uuid.md)
- [ADR-076：委派改为一件在做、其余待办，换活必须结单（废除急件暂放恢复 / 按短编号结单 / 主播规划器与即时反应共读同一份委派记录）](076-delegation-one-in-hand-and-settle-on-switch.md)
- [ADR-077：记忆摘要按种类分区、开播接上次收尾、承诺过期搁置与场内更正（部分取代 ADR-066 / ADR-071 的名额与轮播规则 / 整理逐调用断点续跑）](077-memory-zones-opening-wrapup-ttl-and-in-stream-correction.md)
- [ADR-078：游戏社交事实的定位、与三类记忆的分工边界及证据隐私治理（对齐 ADR-068 / ADR-074）](078-game-social-facts-boundaries-and-governance.md)
- [ADR-079：记忆检索抗干扰降噪、双侧记忆桥接与档案名场面分层（扩展 ADR-071 / ADR-072 / ADR-077 / ADR-078）](079-memory-anti-noise-cross-agent-bridge-and-highlights.md)
- [ADR-080：思考节拍与发言节拍解耦（开窗连续 / 发言侧限速 / 队列上限 / 核对器三选一与独立档）](080-speech-thinking-cadence-decouple.md)
- [ADR-081：游玩期动态主从移交与两级语音打断（新增自主领航型游戏形态 / LeadCoordinator 交权收权 / 单向实况解说与非强杀建议 / 四档两级语音打断）](081-dynamic-lead-handover.md)
- [ADR-082：记忆摘要按表快照逐决策回合重渲（取代 ADR-066 的"整场不变" / 表没变则逐字节相同，前缀缓存照常命中）](082-brief-re-render-per-decision-window.md)
- [ADR-083：通过 MaiGO 打通跨端日内经历与显式确权熟人关联（部分取代 ADR-075 第 5 条，引入可选 [maigo_sync] 开播签出与下播整理后签入）](083-maigo-cross-channel-sync.md)
- [ADR-084：准备下播——运营发起、主播自行收尾并结束场次（live.wrapup.* 两事件、live.ended 增 in_wrapup、streamer_end_session 结束工具、主控期收尾通知与交权门禁）](084-streamer-wrapup.md)
- [ADR-085：场次标题由模型在下播整理后生成并无条件覆盖（后端生成默认时间名根治分钟错位 / 弹窗去输入框 / 概览压成一句标题）](085-session-title-auto-generation.md)
- [ADR-086：跨端约定结案统一写本地订正表（只记录不落本地行 / target_number 存 MaiGO 侧编号 / 正则归 refs）](086-cross-promise-correction-trace.md)
- [ADR-087：游戏 Agent 的问题反馈：本地记录与问题反馈推送（她自记三项加程序附证据 / 推送结果逐次落表 / 失败不自动重试 / 归属人判 / 不做当场 AI 审查）](087-game-problem-feedback.md)
- [ADR-088：收尾期游戏侧解说改入笔记（部分取代 ADR-084 决策 5 的"游戏侧经 framework_commentary 说一声"：收尾守卫一律拒回 / 通知与提示词改停手待命+收尾安排入笔记）](088-wrapup-commentary-gate.md)
- [ADR-089：开播前候场倒计时与直播中临时维护（PreliveCoordinator 不建场次 / 归属阻断 / 主播静默 / MaiGO 预签出与认领 / live.prelive.* 与 live.maintenance.* / OBS 三场景）](089-prelive-countdown-and-maintenance.md)
- [ADR-090：运行总览首页退役，根路径跳转直播控制台（取代 ADR-077 的「首页顶部常驻提醒」一节：`/` redirect `/live`、致命故障横幅迁控制台、轮询所有权迁壳层布局，其余首页内容删除不迁移）](090-dashboard-homepage-retirement.md)
- [ADR-091：游戏上下文与模型自主性（保留近期对话、按需取回原文、对照验证折叠策略）](091-game-context-and-autonomy.md)
- [ADR-092：游戏工作、行动归属与委派交付](092-game-work-lifecycle.md)
