/** 记忆数据接口类型（承诺 / 场次档案 / 候选审核 / 游戏玩家 / 下播整理）。 */
// ===== 记忆数据（/api/v1/memory/commitments|archive|settle） =====

/** 承诺状态：open 未了结 / closed 已了结 / void 判误记 */
export type CommitmentStatus = 'open' | 'closed' | 'void';

/** 承诺表一行（GET /api/v1/memory/commitments） */
export interface CommitmentItem {
  id: number;
  /** 动作标题（1..60 字） */
  what: string;
  /** 她播出原句的逐字片段；手工登记的承诺为空串 */
  quote: string;
  /** 对某位观众（内部观众 ID）；null = 不针对具体人 */
  viewer_id: number | null;
  /** 那位观众当前的昵称（读不到时为 null） */
  viewer_name: string | null;
  /** 挂在哪个游戏；null = 不挂 */
  game: string | null;
  /** 答应时角色所在的游戏存档编号；空串 = 不分存档或存档不明 */
  save_id: string;
  /** 那个存档给人看的名字（只显示） */
  save_name: string;
  status: CommitmentStatus;
  /** 登记它的场次；手工登记的承诺为 null */
  created_session_id: number | null;
  /** 了结那句的原话 */
  close_quote: string | null;
  created_at_ms: number;
  updated_at_ms: number;
}

/** 承诺列表：筛选后的行与两个计数（页面顶部与筛选按钮用） */
export interface CommitmentListResponse {
  items: CommitmentItem[];
  /** 当前筛选条件下的条数 */
  total: number;
  open_count: number;
  void_count: number;
}

/** 手工登记承诺请求体 */
export interface CommitmentCreatePayload {
  /** 动作标题（1..60 字） */
  what: string;
  /** 她当时说的原话（可空） */
  quote?: string;
  viewer_id?: number | null;
  game?: string | null;
}

/** 标为了结请求体（了结依据原话可空） */
export interface CommitmentClosePayload {
  close_quote?: string;
}

/** 承诺记录写操作统一回执（标为了结 / 判误记 / 删除 / 删档案行 / 重新整理共用） */
export interface CommitmentMutationResponse {
  success: boolean;
  detail: string;
}

/** 场次档案的一行：标题加她说的原话 */
export interface ArchiveLineItem {
  id: number;
  live_session_id: number;
  /** 标题（游戏相关的写上游戏名） */
  text: string;
  /** 她播出原句的逐字片段 */
  quote: string;
  /** 原话所在的台词行 */
  evidence_chat_id: number;
  /** 写的是哪个游戏里的事；null = 与游戏无关 */
  game: string | null;
  /** 那件事发生时角色所在的游戏存档编号；空串 = 不分存档或存档不明 */
  save_id: string;
  /** 那个存档给人看的名字（只显示） */
  save_name: string;
  /** 人改过标题或稳定标记、或是人新增的：之后的整理不能去掉或替换 */
  human_locked: boolean;
  /** 在最新一份快照里：下一场开播会记得 */
  in_snapshot: boolean;
  /** 最新快照里标的是名字、住处、关系这类稳定的事 */
  lasting: boolean;
  /** 人放回或新增进最新快照的行：整理取舍时排最前、不挤掉 */
  pinned: boolean;
}

/** 某一场的档案行（按写入顺序），连同这一场的审核状态与最新一份快照的概况 */
export interface ArchiveListResponse {
  live_session_id: number;
  items: ArchiveLineItem[];
  /** 标已审的时刻；null = 待审 */
  reviewed_at_ms: number | null;
  /** 这一场整理完了没有（没整理完不能新增、标已审） */
  settled: boolean;
  /** 最新一份快照所在的场次；null = 还没有存下的快照（放回、标稳定、新增做不了） */
  snapshot_session_id: number | null;
  /** 最新快照里人放回、新增的行数 */
  snapshot_pinned_count: number;
  /** 一份快照里人放回、新增的行至多几行；满了要先取消一条才能再放回或新增 */
  snapshot_pinned_max: number;
}

/** 从这一场她播出的一句台词里截原话、写标题，新增一行档案 */
export interface ArchiveLineCreatePayload {
  evidence_chat_id: number;
  /** 从那句台词里逐字截取（至多 80 字） */
  quote: string;
  /** 标题（至多 30 字） */
  text: string;
  lasting: boolean;
}

/** 整理时没能登记的条目类型：承诺 / 档案行 / 观众候选 / 社交事实 / 玩家互动 */
export type UnregisteredKind =
  | 'commitment'
  | 'archive'
  | 'candidate'
  | 'social_fact'
  | 'interaction';

/** 观众候选类型：观众定下的 / 她说欠着的 / 老观众近况 */
export type CandidateKind = 'viewer_defined' | 'claimed_missing' | 'viewer_self';

/** 观众候选状态：待审 / 已批 / 已驳回 */
export type CandidateStatus = 'pending' | 'approved' | 'rejected';

/** 记录里和"她说欠着的"那件事字面最接近的一条承诺 */
export interface NearCommitment {
  id: number;
  what: string;
  status: CommitmentStatus;
}

/** 观众候选的一行：人批准才生效 */
export interface CandidateItem {
  id: number;
  live_session_id: number;
  kind: CandidateKind;
  /** 标题（不写观众昵称） */
  title: string;
  /** 老观众近况所属观众当前昵称；其余候选为空 */
  viewer_name?: string | null;
  /** 观众那条弹幕里定下这件事的那一段（已知昵称已遮成某位观众）；她说欠着的一类可能为空 */
  viewer_quote: string;
  /** 她那句回应（或说欠着的那句）的逐字片段 */
  reply_quote: string;
  game: string | null;
  save_name: string;
  status: CandidateStatus;
  created_at_ms: number;
  decided_at_ms: number | null;
  archive_line_id: number | null;
  commitment_id: number | null;
  /** 她说欠着的一类（待审时）：记录里未了结、已了结里最接近的至多 3 条 */
  nearest_commitments?: NearCommitment[];
}

/** 观众候选列表与待审数 */
export interface CandidateListResponse {
  items: CandidateItem[];
  pending_count: number;
}

/** 玩家的互动种类：打招呼（按场计）/ 送东西 / 切磋 / 一起做事 / 帮过忙 */
export type PlayerInteractionKind = 'greet' | 'gift' | 'spar' | 'together' | 'helped';

/** 运营者确认过和这位玩家是同一个人的直播间观众（只用来连带删除，从不告诉她） */
export interface PlayerLinkedViewer {
  viewer_id: number;
  /** 观众当前昵称；读不到为空 */
  user_name: string;
  confirmed_at_ms: number;
}

/** 见过这位玩家的一个存档；online_mode 是那台服务器验不验正版账号（off 时按名字认人） */
export interface PlayerSave {
  save_id: string;
  save_name: string;
  online_mode: 'on' | 'off' | 'unknown';
}

/** 记忆页"游戏里的人"的一行：她在游戏里遇到过的一位玩家 */
export interface PlayerItem {
  id: number;
  game: string;
  /** 游戏给这个账号的 UUID（删玩家按它进不记录名单） */
  uuid: string;
  /** 最近一次见到时的名字 */
  name: string;
  former_names: string[];
  /** 运营者维护的纯游戏侧常用称呼（与观众对号彻底无关） */
  aliases: string[];
  /** 见过他的存档，按第一次见到的先后 */
  saves: PlayerSave[];
  first_seen_ms: number;
  last_seen_ms: number;
  /** 互动条数（按种类；没出现的种类就是 0） */
  interactions: Partial<Record<PlayerInteractionKind, number>>;
  linked_viewers: PlayerLinkedViewer[];
  /** 他在游戏公屏发"忘了我"的时刻；宽限期满后自动删除 */
  forget_requested_at_ms: number | null;
}

/** 玩家列表（最近见到的在前） */
export interface PlayerListResponse {
  items: PlayerItem[];
}

/** 玩家自述的一行：他在游戏公屏说的关于他自己的事、她当场接住了，人批准才进他的玩家线索 */
export interface PlayerCandidateItem {
  id: number;
  live_session_id: number;
  player_id: number;
  /** 这位玩家最近一次见到时的名字；读不到为空 */
  player_name: string;
  /** 标题（用"他"指他） */
  title: string;
  /** 他那句游戏公屏的逐字片段 */
  player_quote: string;
  /** 她回他的那句的逐字片段 */
  reply_quote: string;
  /** 她在哪儿回的：游戏公屏 / 直播里 */
  reply_in: 'game_chat' | 'speech';
  status: CandidateStatus;
  created_at_ms: number;
  decided_at_ms: number | null;
}

/** 玩家自述列表与待审数 */
export interface PlayerCandidateListResponse {
  items: PlayerCandidateItem[];
  pending_count: number;
}

/** 确认这位玩家是直播间的哪位观众 */
export interface PlayerLinkPayload {
  viewer_id: number;
}

/** 运营者更新一位玩家的纯游戏侧常用称呼 */
export interface PlayerAliasesUpdatePayload {
  aliases: string[];
}

/** 更新玩家常用称呼后的回执（返回清洗落库后的最终列表） */
export interface PlayerAliasesResponse {
  id: number;
  name: string;
  aliases: string[];
}

/** 批准一条候选：可改标题；观众定下的可标稳定 */
export interface CandidateApprovePayload {
  title?: string;
  lasting?: boolean;
}

/** 整理时看懂了却没能登记的条目：留原话给运营者判断要不要手工登记 */
export interface UnregisteredItem {
  kind: UnregisteredKind;
  what: string;
  quote: string;
  /** 没登记的原因（代码给的固定措辞） */
  reason: string;
}

/** 整理对档案快照的一处改动：去掉 / 换成本场新写的一行 / 超出上限被挤出 / 没采纳的操作 */
export type SnapshotChangeAction = 'drop' | 'replace' | 'evicted' | 'refused';

/** 整理对上一份档案快照做的一处改动，给运营者核对去掉的理由与证据 */
export interface SnapshotChange {
  action: SnapshotChangeAction;
  /** 被动到的那一行旧档案的标题 */
  what: string;
  reason: string;
  /** 本场作证据的那句台词原文（去掉、替换时） */
  quote: string;
}

/** 一场的整理报告：失败原因，或成功时那些没能登记的条目与档案快照的改动 */
export interface SettleReport {
  /** 整理失败的原因；成功时为 null */
  failure_reason: string | null;
  unregistered: UnregisteredItem[];
  snapshot_changes: SnapshotChange[];
  /** 这一场列进待审区的观众候选数（按类型） */
  /** 列进待审区的条数：观众候选按类型，玩家自述记在 player_self */
  candidates_listed?: Partial<Record<CandidateKind | 'player_self', number>>;
  /** 因含观众个人信息被代码丢掉的候选数（内容不写进报告） */
  candidates_personal_dropped?: number;
  /** 写进档案、标了“游戏记录里没核实到”的完成说法几条（她说游戏里做成了，记录里对不上） */
  unverified_claims?: number;
  /** 行号引错但引文逐字正确、经全场台词检索收档的条目留痕（大量命中说明行号已系统性错位） */
  quote_rescues?: string[];
  /** 这一场的唠叨指标；本场没点名旧事也没推卡时为 null */
  side_effects?: SideEffectStats | null;
}

/** 一类记忆线索这一场推了几张、她点名用上几张 */
export interface CardKindStat {
  pushed: number;
  used: number;
}

/** 一场的唠叨指标：只有编号和数字，和召回成对看 */
export interface SideEffectStats {
  /** 台词点名旧事的次数（一句点两条算两次） */
  mentions: number;
  /** 被点名的不同条目数 */
  items: number;
  /** 同一条被点名最多的次数与那条的编号 */
  max_per_item: number;
  max_item: string;
  p95_per_item: number;
  /** 没人问时主动点名的次数与每小时次数 */
  unprompted: number;
  unprompted_per_hour: number;
  /** 任意 30 分钟里被点名 3 次及以上的条目数 */
  circling_items: number;
  /** 记忆线索按卡类推了几张、用上几张 */
  cards: Record<string, CardKindStat>;
  /** 只由她自己的台词触发的卡数 */
  self_triggered_cards: number;
  /** 同一位游戏玩家被推卡最多的张数 */
  max_cards_per_player: number;
}

/** 一场正式场的整理状态（GET /api/v1/memory/settle） */
export interface SettleSessionItem {
  live_session_id: number;
  title: string | null;
  started_at_ms: number;
  ended_at_ms: number | null;
  /** 整理完成时刻；null = 待整理 */
  settled_at_ms: number | null;
  /** 自动重试次数 */
  settle_attempts: number;
  settle_report: SettleReport | null;
  /** 本场写了几行档案 */
  archive_count: number;
  /** 标已审的时刻；null = 待审 */
  reviewed_at_ms: number | null;
}

/** 整理状态列表：待整理场数与最近的正式场整理状态 */
export interface SettleListResponse {
  /** 待整理（且自动重试没用完）的正式场数 */
  pending_count: number;
  /** 自动重试用尽、停在未整理的正式场数 */
  failed_count?: number;
  /** 当前正在跑下播整理的场数 */
  running_count?: number;
  /** 自动重试上限 */
  max_attempts: number;
  /** 列出的场次里整理完了、还没标已审的场数 */
  review_pending_count: number;
  /** 最近的正式场，新的在前 */
  items: SettleSessionItem[];
}
