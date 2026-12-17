/** 编排页提问箱 / 话题卡接口类型（`/api/v1/talk-cards*`）。 */
// 编排页提问箱 / 话题卡（`/api/v1/talk-cards*`）

/** 话题卡种类：marshmallow 提问箱 / episode 往场趣事 / opinion 二选一态度。 */
export type TalkCardKind = 'marshmallow' | 'episode' | 'opinion';

/** 新建 / 导入话题卡的请求体。 */
export interface NewTalkCard {
  kind: TalkCardKind;
  title: string;
  body?: string;
  asker?: string;
  tags?: string[];
  enabled?: boolean;
}

/** 落库后的话题卡（`used_in_session_id` 为空 = 没用过）。 */
export interface TalkCard extends Required<NewTalkCard> {
  id: number;
  used_in_session_id: number | null;
  used_at_ms: number | null;
  created_at_ms: number;
  updated_at_ms: number;
}

/** `GET /api/v1/talk-cards` 响应。 */
export interface TalkCardListResponse {
  success: boolean;
  message: string;
  cards: TalkCard[];
}

/** 话题卡写操作统一响应。 */
export interface TalkCardMutateResponse {
  success: boolean;
  message: string;
  cards: TalkCard[];
  affected: number;
}
