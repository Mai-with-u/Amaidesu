"""
事件名称常量定义

使用常量替代魔法字符串，提供 IDE 自动补全和重构支持。

命名规范：
- 格式: 域.主体.动作（点分隔）
- 域为语义域（live / room / game / rundown / planner / tool / streamer），不是阶段（input / decision / output）
- 通配订阅：``*``=单层 ``#``=多层（MQTT 风格）
"""


class CoreEvents:
    """核心事件名称常量"""

    # ========== Core: 核心系统事件 ==========
    CORE_STARTUP = "core.startup"
    CORE_SHUTDOWN = "core.shutdown"
    CORE_ERROR = "core.error"

    # ========== v2 语义域事件（live 场次生命周期） ==========
    # 发布者：LiveSessionManager（场次管理唯一事实源）。
    # 场次 = 一段有开始/结束边界的直播时间段；房间是场次之上的静态属性。
    LIVE_STARTED = "live.started"
    LIVE_ENDED = "live.ended"
    # 准备下播（运营发起后、由主播自行收尾并结束场次的阶段）。发布者同为
    # LiveSessionManager；进入/取消各发一条（判别字段 action 区分）。场次结束
    # 时状态清零，结束事实仍走 live.ended（载荷 in_wrapup 标记结束那一刻
    # 是否处于准备下播中）。
    LIVE_WRAPUP_STARTED = "live.wrapup.started"
    LIVE_WRAPUP_CANCELLED = "live.wrapup.cancelled"
    # 开播前候场倒计时：进入、延长、切维护/恢复、取消等状态变化各发一条
    # （判别字段 action 区分）。发布者：PreliveCoordinator；候场不建正式场次。
    LIVE_PRELIVE_CHANGED = "live.prelive.changed"
    # 直播中临时维护（LLM 卡住/游戏崩溃/采集出错时切到维护场景处理）：
    # 进入与结束各一条，主播据此暂停/恢复决策。发布者：PreliveCoordinator。
    LIVE_MAINTENANCE_STARTED = "live.maintenance.started"
    LIVE_MAINTENANCE_ENDED = "live.maintenance.ended"

    # ========== v2 语义域事件（room.message.* 直播间行为流） ==========
    # 行为流（发生的事）。注意：room.state.* 是状态子层（当前属性快照，
    # 与行为流分属不同子层、禁止平铺同层）；曾整体预留，现随房间统计类
    # 推送启用首个成员 watched_count，其余仍预留。
    ROOM_MESSAGE_DANMAKU = "room.message.danmaku"
    ROOM_MESSAGE_GIFT = "room.message.gift"
    ROOM_MESSAGE_SUPER_CHAT = "room.message.super_chat"
    # 上舰（舰长/提督/总督，付费消息），下游可按此识别做优先回应
    ROOM_MESSAGE_GUARD = "room.message.guard"
    ROOM_MESSAGE_ENTER = "room.message.enter"
    # 点赞（B 站按 2 秒聚合推送，载荷带本次点赞次数）：交往记账与态势窗口两路消费，
    # 不进决策缓冲——低信息量高频行为，不促发决策
    ROOM_MESSAGE_LIKE = "room.message.like"
    # 联动对象发言（房间里第三个说话者——非弹幕、非主播）。落 live_chat
    # 时 sender_role="partner"，不计观众统计。
    ROOM_MESSAGE_PARTNER_SPEECH = "room.message.partner_speech"

    # ========== v2 语义域事件（room.state.* 直播间状态快照） ==========
    # 状态子层首个成员：房间统计类状态推送（非行为流——无发送者、无内容，
    # 值即当前状态）。发布者：B 站采集器（WATCHED_CHANGE 累计观看人次，
    # 变化即推）；订阅者：主播侧 RoomState（更新快照供后台记录写 live_sessions）。
    # open-live 协议无"当前在线人数"推送，累计口径是与协议唯一对得上的真值。
    ROOM_STATE_WATCHED_COUNT = "room.state.watched_count"

    # ========== v2 语义域事件（game.* 游戏里程碑） ==========
    # 低频、只发重大变化。四类：milestone / attention_required / error / report。
    # report 是游戏 Agent 主动向派发方（主播）的上报通道：交付总结（delivery）
    # / 升级决策（escalation）——见 GamePayload.report_kind。
    GAME_MILESTONE = "game.milestone"
    GAME_ATTENTION_REQUIRED = "game.attention_required"
    GAME_ERROR = "game.error"
    GAME_REPORT = "game.report"

    # 进程内游戏状态高频快照（首个发布者：game_2048 每步落子）。
    # 刻意用三层名：``game.*`` 是单层通配（存储记录器借它落 game_events 低频表），
    # 三层名天然不被它接住——高频快照是呈现流（widget 桥 → 透明页），不进存储；
    # 同款先例见上方 game.body.* 族。
    GAME_STATE_CHANGED = "game.state.changed"

    # 游戏里一个记住的地点的动静：记住、忘掉（世界记忆改了），速览时走近、离开（角色眼下在哪）。
    # 只给下播整理认"这句话是在哪个地点说的"：存储记录器显式订阅后落 game_events；主播不订阅——
    # 不进对话时间线、不促发决策，免得她念叨"我记住了某某地方"。三层名避开 game.* 单层通配。
    GAME_PLACE_NOTED = "game.place.noted"

    # 别的玩家和 AI 玩家的一次互动（打招呼、送东西、切磋），按游戏给的 UUID 认人。只给记忆落库：
    # 存储记录器显式订阅后记进玩家表与互动表；主播不订阅——同一个动作她已从肢体动作那条叙事知道了，
    # 不进对话时间线、不促发决策。三层名避开 game.* 单层通配，也不放在主播订阅的 game.chat.# 下。
    GAME_PLAYER_INTERACTED = "game.player.interacted"

    # AI 玩家自己在游戏公屏打出去的一句话（交出去了的才算）。存储记录器记进游戏公屏，用来认"她在回应
    # 哪位玩家"、找她在游戏公屏答应玩家的事；主播记成"我在某游戏公屏说"进对话时间线（游戏那一面会自己找
    # 玩家搭话，她得知道自己刚问过什么），不促发决策。不放在主播订阅的 game.chat.# 下，免得被当成别人的聊天。
    GAME_SELF_CHATTED = "game.self.chatted"
    # AI 玩家对自身的背包/主手读数（observe self）。只给存储落成游戏证据，供下播核对当前持有、
    # 不唤醒主播也不进时间线；三层名避开 game.* 单层里程碑通配。
    GAME_SELF_OBSERVED = "game.self.observed"

    # 游戏 Agent 挂起等目标事件时的无进展看门狗：站桩超过上限（默认 30 秒）没有任何目标状态
    # 变化，叫醒模型重新评估（继续等/取消/换事做）。发布者：游戏 Agent（宿主侧看门狗）。
    # 复盘哨兵据此统计"长挂站桩次数与合计时长"——这是发呆治理的验收指标。
    GAME_SUSPEND_NO_PROGRESS = "game.suspend.no_progress"

    # 游戏 Agent 解说前提守卫拒回事件：宿主侧守卫在 framework_commentary 提交前因刚下达未落稳
    # 或本步推理期间目标刚变终态而拒回时发布。三层名避开 game.* 单层通配（不落 game_events
    # 里程碑表、不唤醒主播决策），由事件历史记录器自动落诊断事件流供复盘统计。
    GAME_COMMENTARY_REJECTED = "game.commentary.rejected"

    # 游戏 Agent 的问题反馈记录事实：她调 minecraft_problem_feedback 把工具/能力层面的
    # 问题（附程序自动采集的证据）落库成功时发布。记录编号是键，完整证据按它查库；
    # 只推给管理后台弹通知与页面查看——不唤醒主播决策、不落 game_events 里程碑表
    # （三层名避开 game.* 单层通配）。
    GAME_PROBLEM_FEEDBACK_RECORDED = "game.problem_feedback.recorded"

    # 一次问题反馈推送结束的事实（往开发群发消息或开 GitHub issue）：成与不成都发。
    # 发布者：问题反馈推送部件（写完结果行后发布，行编号按 feedback_id 关联结果表）。
    # 只推给管理后台（没推成时弹右上角通知，问题反馈页显示推送结果）——不唤醒主播决策、
    # 不落 game_events（三层名避开 game.* 单层通配）。
    GAME_PROBLEM_FEEDBACK_DELIVERY_FINISHED = "game.problem_feedback.delivery_finished"

    # ========== 流程单（Rundown）子系统事件 ==========
    # 唯一发布者：``RundownState`` 变更边界。``rundown.changed`` 涵盖
    # load / goto / next（含 finish）/ pause / resume 五种状态变更；
    # by 字段区分 agent/human/system；finish 时 segment_id="" 且 index==total。
    RUNDOWN_CHANGED = "rundown.changed"

    # ========== v2 语义域事件（task 异步任务生命周期） ==========
    # 唯一发布者：任务记录表（``src/modules/tools/tasks.py``）的写入边界——
    # 状态**真的变化**时发一条（同状态幂等不重发）。payload 带 task_id /
    # 状态 / 摘要 / 发起方 / 执行者；镜像 ``rundown.changed`` 的单事件 +
    # payload 判别形态。BaseAgent 默认按 ``payload.initiator == self.name``
    # 过滤唤醒（跨 Agent 委派与回执型工具共用）。
    TASK_CHANGED = "task.changed"

    # ========== v2 语义域事件（background 后台长任务可见性） ==========
    # 唯一发布者：BackgroundTaskRegistry（``src/modules/background/``）——进程内
    # "有开始、有结束、可报进度"的长任务（下播整理、记忆索引补算）在登记/更新
    # 进度/注销时各发一条，载荷带该任务完整现状；终态任务随即从注册表移除，
    # 历史由事件查看器与应用日志兜底。镜像 task.changed / rundown.changed 的
    # 单事件 + 载荷判别惯例。
    BACKGROUND_TASK_CHANGED = "background.task.changed"

    # ========== v2 语义域事件（planner 决策轮记录） ==========
    # 每轮两阶段决策结束发一条（成功/失败/静默全覆盖），观察器的
    # 决策卡数据源；round_id 为本轮弹幕批次/决策/发言/工具结果的共同关联键。
    PLANNER_DECISION = "planner.decision"
    # 裁决时刻即时事件：reply 工具被调用（Planner 决定回应）时发一条，
    # 表达生成之前到达；观察器实时渲染裁决卡，轮末 decision 按轮回填统计。
    PLANNER_VERDICT = "planner.verdict"

    # ========== v2 语义域事件（streamer 决策管线阶段状态） ==========
    # 决策管线阶段变化即发射（planning/replying/idle），观察器状态条数据源：
    # LLM 挂起时状态条停格即证据。
    STREAMER_STAGE = "streamer.stage"

    # ========== v2 语义域事件（tts 一次发声实例生命周期） ==========
    # 由 TTS 工具自身发布（已持有 event_bus 的 create_xxx_provider 既有签名）。
    # 三个事件描述"同一次发声实例"在不同时间点的状态，ut utterance_id 串联为全链路关联键。
    # started 触发于"开始出声"时刻：流式引擎=合成开始前发布（首块 PCM 尚未在手，
    # duration_ms=None），全量引擎=play_audio 调用。
    # finished 触发于播放完成时刻（百毫秒级精度，硬件声卡缓冲残余不在信号内）。
    # failed 触发于合成或播放失败时刻。
    # 这些事件是终点广播：消费者不得触发新决策（防环约束）。
    TTS_UTTERANCE_STARTED = "tts.utterance.started"
    TTS_UTTERANCE_FINISHED = "tts.utterance.finished"
    TTS_UTTERANCE_FAILED = "tts.utterance.failed"
    # 播放队列确知这句没送到观众面前（关停清队、停机拒收、段落插断、过期作废），且未出字幕
    TTS_UTTERANCE_DROPPED = "tts.utterance.dropped"
    # 播放音频里检出一句发声后的静音间隙（播放路径边播边检测）：间隙达到
    # 检测阈值（约 200ms）后不立即发布，等声音恢复才发——发布时刻即真实
    # 停顿的结束点，载荷带 gap_duration_ms。字幕 follower 据此把上屏文本切
    # 到下一段并维护说话进度钟；segment_index 是本次发声内已发布的间隙序号
    # （从 1 起计），只作核对辅助。
    TTS_UTTERANCE_SENTENCE_BOUNDARY = "tts.utterance.sentence_boundary"
    # 首个音频块写进声卡（真正出声）的时刻，由播放路径分接在首次递入时发布。
    # 流式引擎的 started 在合成前发布，从 started 到真正出声隔着整段合成首块
    # 延迟——字幕 follower 把分段估算时钟的零点锚到本事件，估算节奏不再跑在
    # 出声之前。播放路径未挂分接时本事件缺席（消费方须自带兜底）。
    TTS_UTTERANCE_PLAYBACK_STARTED = "tts.utterance.playback_started"
    # 播放进入静音停顿 / 声音恢复（播放路径静音检测分接发布）：pause_started
    # 在静音攒到检测阈值（约 200ms）时发，pause_ended 在声音恢复时发——
    # 不论停顿是否达到 sentence_boundary 的发布下限都发布（碎停顿也成对）。
    # 字幕 follower 用这对事件在静音期间挂起/重挂段切换兜底定时：停顿可能
    # 被句间缓冲节流拉长到数秒，静音里墙钟到点会把下一段提前上屏。段切换
    # 仍只属于 sentence_boundary，这对事件不承担切段。分接未挂时缺席。
    TTS_UTTERANCE_PAUSE_STARTED = "tts.utterance.pause_started"
    TTS_UTTERANCE_PAUSE_ENDED = "tts.utterance.pause_ended"

    # ========== v2 语义域事件（streamer 主播发言业务事实） ==========
    # 主播 Agent 已生成一条发言的业务事实：与 TTS 启用与否正交，下游消费者
    # （Simulator 节奏唤醒、存储记录器落库、字幕器、未来回放）拿到
    # 同一份业务信号，不依赖声卡/TTS 引擎是否存在。
    # utterance_id 与 tts.utterance.* 共用同一关联键（编排层生成，全链路串联）。
    STREAMER_SPEECH = "streamer.speech"

    # ========== v2 语义域事件（streamer 递话到达事实） ==========
    # 主播 Agent 的 receive_prompt 受理递话成功即发一条（含全文原文，不截断——
    # 应用日志只留 60 字符，全文以本事件为准）。与 agent.prompted（只读观察者）互补：
    # 本事件兼作续播重放的数据源——进程重启接回场次时，从诊断事件流文件回读
    # 上一进程窗口的递话补进提醒队列，重启不再吞掉运营留言。
    STREAMER_PROMPT_RECEIVED = "streamer.prompt_received"
    # 递话送进决策回合即发一条（决策执行器开窗取空提醒队列的那一刻，载荷是这一窗取走的
    # 全部递话原文）。续播重放按"收到 − 已送达"核对，只补重启时还没送出去的那几条。
    STREAMER_PROMPT_DELIVERED = "streamer.prompt_delivered"

    # ========== v2 语义域事件（streamer 观众话题摘要更新） ==========
    # 后台维护器每轮话题摘要落地（写入 timeline_summary/topics）后发一条：
    # 一句话概括观众弹幕在聊什么。长时间无观众弹幕走清空路径时同样发一条、
    # text 为空串——订阅方按"text 为空 = 回到无摘要空态"处理。与 Planner
    # 决策载荷里的 topic_summary（发言要点，主播这轮要说什么）是两个概念。
    STREAMER_AUDIENCE_TOPIC_SUMMARY = "streamer.audience_topic_summary"

    # ========== v2 语义域事件（tool 异步工具结果通配订阅模式） ==========
    # **这是通配订阅模式专用**，不是被 emit 的具体事件名。emit 时使用具体名
    # 如 "tool.result.minecraft_chat_send"/"tool.result.minecraft_todo"。
    # 订阅者可以 `event_bus.on("tool.result.#", ...)` 一站式监听所有工具结果。
    TOOL_RESULT_WILDCARD = "tool.result.#"

    # ========== v2 语义域事件（tool 健康状态变更通配订阅模式） ==========
    # **这是通配订阅模式专用**，不是被 emit 的具体事件名。emit 时使用具体名
    # 如 "tool.health.minecraft_chat_send"。仅在状态切换时发射：连续失败达阈值熔断（open）、
    # 探活通过或冷却期满恢复（closed）。
    # Dashboard 转发层订阅 `event_bus.on("tool.health.#", ...)` 一站式监听。
    TOOL_HEALTH_WILDCARD = "tool.health.#"

    # ========== v2 语义域事件（直播间行为流通配订阅模式） ==========
    # 与 TOOL_RESULT_WILDCARD 同性质的通配订阅标识，不是被 emit 的具体事件名。
    # 覆盖 room.message.danmaku / gift / super_chat / guard / enter / like / partner_speech 七类；
    # 持久层订阅 `event_bus.on(CoreEvents.ROOM_MESSAGE_WILDCARD, ...)`
    # 一站式落业务表。
    ROOM_MESSAGE_WILDCARD = "room.message.#"

    # ========== v2 语义域事件（game.body.* AI 玩家身体事件） ==========
    # 上游是 MaiCraft 的任务事件流，由 maicraft_attention 采集器分类：
    # 只把"值得向观众叙述的遭遇"转成下面 14 个事件，遥测（血量/坐标/游标）不入事件。
    # kind 是判别字段（与事件名末段一致），未知上游类型归 game.body.unknown 并留
    # source_event_type——所以事件类型集合不随上游漂移。
    # 用三层名而非 "game.*"：单层通配是游戏 Agent 的低频里程碑通道（落 game_events、
    # 进主播叙事缓冲），身体事件是流，不与之混层。
    GAME_BODY_ATTACKED = "game.body.attacked"
    GAME_BODY_ATTACK_ENDED = "game.body.attack_ended"
    GAME_BODY_DIED = "game.body.died"
    GAME_BODY_RESPAWNED = "game.body.respawned"
    GAME_BODY_REFLEX_STARTED = "game.body.reflex_started"
    GAME_BODY_REFLEX_FINISHED = "game.body.reflex_finished"
    GAME_BODY_DIMENSION_CHANGED = "game.body.dimension_changed"
    # 角色自己处理不了的生存需求（饿了没吃上、封顶没封上……），需要主播或游戏 Agent 拿主意
    GAME_BODY_NEED_UNHANDLED = "game.body.need_unhandled"
    GAME_BODY_UNKNOWN = "game.body.unknown"
    # 语义稳定、值得独立成事件的上游种类：在用的装备耐久打空、探索途中的发现、
    # 跟随中的处境变化、天色变化（天黑/天亮/下雨/雨停）
    GAME_BODY_GEAR_BROKEN = "game.body.gear_broken"
    GAME_BODY_DISCOVERED = "game.body.discovered"
    GAME_BODY_FOLLOW_STATUS = "game.body.follow_status"
    GAME_BODY_SKY_CHANGED = "game.body.sky_changed"
    # 别的玩家冲 AI 玩家做的肢体动作（蹲起、挥手、拍一下、扔东西过来）：是有人找它玩，不是挨打；
    # 和 Mod 的事件种类同名，两边搜同一个词就对得上
    GAME_BODY_PLAYER_BODY_LANGUAGE = "game.body.player_body_language"
    # 别的玩家用了一下机器与机关（拉了拉杆、按了按钮、开了机器或箱子的界面）：有人动了机器，不是威胁类
    # 遭遇；Mod 按人与方块合并（2 秒内连点攒次数，一分钟 12 条再多的合成一条只写总次数），谁动的、
    # 对哪格方块、手持什么在事件附带的 player_block_use 事实里。和 Mod 的事件种类同名
    GAME_BODY_PLAYER_BLOCK_USE = "game.body.player_block_use"
    # 动了别人的东西：拿了别人家的吃的、动了别人放的容器或方块（上游是两种任务事件，
    # 叙事面各给专名；kind 与事件名末段一致）
    GAME_BODY_OTHERS_FOOD_TAKEN = "game.body.others_food_taken"
    GAME_BODY_OTHERS_THINGS_TOUCHED = "game.body.others_things_touched"
    # 角色在眼前视野里亲眼撞见罕见目标（Boss 级强敌或露出的天然稀有矿脉）
    GAME_BODY_RARE_SIGHTED = "game.body.rare_sighted"
    # 角色朝目标玩家或地面扔出物品（物品交付事实：存储记录器落 game_events 供回执与下播核对，不混入低频里程碑通配）
    GAME_BODY_ITEMS_TOSSED = "game.body.items_tossed"

    # ========== v2 语义域事件（game.body.* 通配订阅模式） ==========
    # **这是通配订阅模式专用**，不是被 emit 的具体事件名：订阅方用它一站式
    # 监听上面全部具体身体事件（emit 时用具体常量）。
    GAME_BODY_WILDCARD = "game.body.#"

    # ========== v2 语义域事件（game.chat.* 游戏内聊天） ==========
    # 游戏世界里别人说的话（其他玩家的聊天、服务器系统消息），由游戏专属采集器转出；
    # AI 玩家自己发出、被服务器回显的话在采集层就滤掉，不发事件。
    # 与 game.body.* 同理用三层名：聊天是流，不进 game.* 单层里程碑通道。
    GAME_CHAT_RECEIVED = "game.chat.received"
    # 通配订阅专用，不是被 emit 的具体事件名
    GAME_CHAT_WILDCARD = "game.chat.#"

    # ========== v2 语义域事件（agent 控制类事实） ==========
    # 递话受理即发一条（运营 REST 与跨 Agent 原语两条调用面同点收口）：
    # 只读观察者据此渲染递话行与最近递话。递话不进委派记录（记录分家），
    # 本事件只做观测，不承载唤醒语义。
    AGENT_PROMPTED = "agent.prompted"
    # 命令驱动型 Agent 每步推理产生响应正文即发一条（中间工具调用步骤；
    # 自然终止轮的正文走 game.report 交付卡，不重复发）。正文无其它事件
    # 通道（思考流只转发 reasoning），本事件是"游戏 Agent 每步说了什么"
    # 的唯一只读观察者；llm_request_id 供只读观察者懒取缓存/Token/上下文统计。
    AGENT_REPLIED = "agent.replied"
    # 动态主从切换事实：主控权在主播（"streamer"）与自主游戏 Agent 之间发生交接或
    # 收回时发一条。由 LeadCoordinator 唯一发布，供只读观察者（Dashboard 时间线 / 状态栏）
    # 与复盘记录消费；不作为跨 Agent 决策唤醒总线（跨 Agent 联动走 LeadCoordinator 回调）。
    AGENT_LEAD_CHANGED = "agent.lead.changed"
    # 游戏侧实况解说提交事实：游戏 Agent 向 LeadCoordinator 提交一条实况解说并得到
    # 受理结果时发一条（受理成功与每种失败都算事实）。由 LeadCoordinator 唯一发布，
    # 供直播控制台观测游戏侧解说了什么、是否被转给主播发言管线；只做观测，
    # 不承载唤醒语义。
    AGENT_LEAD_COMMENTARY = "agent.lead.commentary"
    # 非强杀建议转达事实：一条建议经 LeadCoordinator 转达并得到受理结果时发一条
    # （含拒收）。发起方可为游戏 Agent 或运营（REST 建议通道），供直播控制台观测
    # 建议内容与受理结果；建议不打断在跑目标、不建委派记录，只做观测。
    AGENT_LEAD_SUGGESTION = "agent.lead.suggestion"

    @classmethod
    def get_all_events(cls) -> tuple[str, ...]:
        """
        获取所有定义的事件名

        通过反射自动收集所有符合命名规范的事件常量。
        筛选条件：
        1. 不以下划线开头（排除私有属性）
        2. 值为字符串
        3. 值为小写（排除类名等）
        4. 包含点号（事件特征）
        """
        return tuple(
            value
            for name, value in vars(cls).items()
            if not name.startswith("_") and isinstance(value, str) and value.islower() and ("." in value)
        )

    # 所有事件名集合（用于事件验证等）
    # 模块加载时自动更新
    ALL_EVENTS: tuple[str, ...] = ()  # 占位符，模块末尾会被更新


# 在类定义后，模块级别自动更新 ALL_EVENTS
CoreEvents.ALL_EVENTS = CoreEvents.get_all_events()
