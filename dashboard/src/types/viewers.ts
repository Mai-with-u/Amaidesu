/** 观众接口类型（列表 / 分析 / 档案 / 身份人工处理）。 */
/** 观众身份确认状态：confirmed=已确认 / pending=与老观众同名、待人工确认是不是同一个人 */
export type ViewerLinkStatus = 'confirmed' | 'pending';

/** 单行观众统计（viewers 表行投影） */
export interface ViewerListItem {
  /** 内部观众 ID：档案页与各单观众接口按它定位 */
  viewer_id: number;
  platform: string;
  /** 代表外部 ID（账号 ID 优先，其次开放平台 ID；没有真实 ID 时为空），只作展示 */
  user_id: string;
  user_name: string;
  /** 头像图床 URL（如 B 站 uface）；空串表示未采集到，回退首字圆徽 */
  avatar_url: string;
  link_status: ViewerLinkStatus;
  /** 该观众是否为模拟观众（回放造的数据） */
  simulated: boolean;
  message_count: number;
  gift_count: number;
  replied_count: number;
  interaction_count: number;
  /** 付费次数 = 礼物 + SC + 上舰（B 站不计银瓜子免费礼物） */
  paid_count: number;
  /** 付费总额（金瓜子，展示层 ÷1000 = 元） */
  paid_amount: number;
  last_active_ms: number;
  sessions_count?: number;
  forget_requested_at_ms?: number | null;
}

export interface ViewerListResponse {
  /** 命中搜索条件的全量行数（分页器 total） */
  total: number;
  items: ViewerListItem[];
}

/** 按天弹幕量点（本地日期 YYYY-MM-DD） */
export interface DailyDanmakuPoint {
  day: string;
  count: number;
}

/** 逐日发言计数点（本地日期 YYYY-MM-DD，无消息的日子补零） */
export interface ActivityDayPoint {
  day: string;
  count: number;
}

/** 观众逐日发言计数（连续序列，日期正序；档案页热力图数据源） */
export interface ViewerActivityDays {
  days: number;
  items: ActivityDayPoint[];
}

/** 互动分析聚合（GET /api/v1/viewers/insights）；活跃分桶互斥 */
export interface ViewerInsights {
  total_viewers: number;
  active_today: number;
  active_week: number;
  active_month: number;
  active_older: number;
  never_replied: number;
  gift_viewers: number;
  daily_danmaku: DailyDanmakuPoint[];
}

/** 观众用过的一个昵称及其最早、最晚出现时刻 */
export interface ViewerNameItem {
  user_name: string;
  first_seen_ms: number;
  last_seen_ms: number;
}

/** 另一位观众的简要信息（并入建议等） */
export interface ViewerBrief {
  viewer_id: number;
  user_name: string;
}

/** 单观众档案（GET /api/v1/viewers/{viewerId}） */
/** 确认过和这位观众是同一个人的游戏玩家（删观众时一并删除） */
export interface ViewerLinkedPlayer {
  player_id: number;
  game: string;
  /** 玩家最近一次见到时的名字 */
  name: string;
}

export interface ViewerDetail {
  viewer_id: number;
  platform: string;
  /** 代表外部 ID（账号 ID 优先） */
  user_id: string;
  /** 平台账号 ID（B 站 uid） */
  account_id: string | null;
  /** 开放平台 ID（B 站 open_id） */
  open_id: string | null;
  /** 发出 open_id 的开放平台应用；空串 = 存量数据不明 */
  open_app_id: string | null;
  user_name: string;
  /** 头像图床 URL（如 B 站 uface）；空串表示未采集到，回退首字圆徽 */
  avatar_url: string;
  /** 用过的昵称（含当前昵称），最近在前 */
  names: ViewerNameItem[];
  link_status: ViewerLinkStatus;
  /** 待确认时建议并入的老观众 */
  link_candidate: ViewerBrief | null;
  message_count: number;
  gift_count: number;
  replied_count: number;
  interaction_count: number;
  /** 付费次数 = 礼物 + SC + 上舰 */
  paid_count: number;
  /** 付费总额（金瓜子，展示层 ÷1000 = 元） */
  paid_amount: number;
  last_active_ms: number;
  first_seen_ms: number | null;
  gift_total_count: number;
  sc_total_amount: number;
  sc_total_count: number;
  session_count: number;
  sessions_count?: number;
  forget_requested_at_ms?: number | null;
  forget_due_at_ms?: number | null;
  /** 确认过关联的游戏玩家：删这位观众时一并删除 */
  linked_players?: ViewerLinkedPlayer[];
}

/** 对话交织行：viewer=观众消息 / reply=主播对其的回复 */
export interface ViewerDialogueItem {
  id: number;
  kind: 'viewer' | 'reply';
  content: string;
  timestamp_ms: number;
  live_session_id: number | null;
  message_type: string | null;
  message_id: string | null;
  reply_to_message_id: string | null;
  simulated: boolean;
}

export interface ViewerDialogueResponse {
  items: ViewerDialogueItem[];
  /** 下一批游标（观众消息主轴），无更多为 null */
  next_before: number | null;
}

export interface ViewerGiftItem {
  timestamp_ms: number;
  live_session_id: number | null;
  gift_name: string;
  gift_count: number;
  /** 标价总额（金瓜子，展示层 ÷1000 = 元） */
  total_price: number;
  simulated: boolean;
}

export interface ViewerSuperChatItem {
  timestamp_ms: number;
  live_session_id: number | null;
  amount: number;
  message: string;
  simulated: boolean;
}

/** 观众贡献：汇总 + 明细（GET /api/v1/viewers/{viewerId}/contributions） */
export interface ViewerContributions {
  gift_total_count: number;
  sc_total_amount: number;
  sc_total_count: number;
  gifts: ViewerGiftItem[];
  super_chats: ViewerSuperChatItem[];
}

/** 观众参与的单个场次聚合行 */
export interface ViewerSessionItem {
  live_session_id: number;
  title: string | null;
  message_count: number;
  first_ms: number;
  last_ms: number;
}

export interface ViewerSessionsResponse {
  items: ViewerSessionItem[];
}

/** 一位待确认观众：新建的这一位 + 建议并入的老观众，供人工比对 */
export interface PendingViewerItem {
  viewer_id: number;
  platform: string;
  user_name: string;
  /** 头像图床 URL（如 B 站 uface）；空串表示未采集到，回退首字圆徽 */
  avatar_url: string;
  account_id: string | null;
  open_id: string | null;
  message_count: number;
  interaction_count: number;
  /** 付费总额（金瓜子） */
  paid_amount: number;
  last_active_ms: number;
  candidate: ViewerBrief | null;
  candidate_account_id: string | null;
  candidate_open_id: string | null;
  /** 候选观众头像；候选已不存在为 null */
  candidate_avatar_url: string | null;
  /** 老观众最近一次以该昵称出现的时刻 */
  candidate_name_seen_ms: number;
  candidate_message_count: number;
  candidate_interaction_count: number;
  candidate_paid_amount: number;
  candidate_last_active_ms: number;
  /** 老观众用过的昵称（最近在前） */
  candidate_names: string[];
}

export interface PendingViewersResponse {
  total: number;
  items: PendingViewerItem[];
}

/** 观众身份人工处理的结果：处理后应查看的观众（合并的目标 / 拆出的新观众 / 原观众） */
export interface ViewerIdentityActionResponse {
  viewer_id: number;
}

export interface ViewerDeleteResponse {
  deleted: boolean;
  added_to_forget_list: boolean;
}

export interface ForgetListCountResponse {
  count: number;
}

export interface ForgetListRemoveResponse {
  removed: boolean;
  count: number;
}
