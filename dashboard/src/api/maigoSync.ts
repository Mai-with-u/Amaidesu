/**
 * Maigo 同步 API 客户端：桥接器运行态 / 历史回填 / 待补推欠账 / 分支在线态，
 * 以及同步内容页签（出账回填明细 / 签入留档 / 接收留档）。
 *
 * 独立成模块沿用 api/clips.ts 的拆域先例：本域端点只服务「Maigo 同步」页，
 * 复用共享 axios 实例（超时与全局行为一致），仅按域收拢端点定义。
 */
import api from '@/api';
import type {
  MaigoBackfillStatus,
  MaigoCheckinDetailResponse,
  MaigoCheckinsResponse,
  MaigoL0RecordsResponse,
  MaigoL0SessionsResponse,
  MaigoL2InteractionItem,
  MaigoL2Response,
  MaigoL2SocialFactItem,
  MaigoPendingCheckinItem,
  MaigoPushedL1Response,
  MaigoReceivedResponse,
  MaigoRemoteOverview,
  MaigoSyncStatus,
  MaigoWorldRecordItem,
} from '@/types/maigoSync';

/** 单页条数（后端每页上限 200） */
const PAGE_SIZE = 200;

/** 分页拉全的上限页数（防接口分页异常时无限拉取） */
const MAX_PAGES = 50;

/**
 * 逐页拉全一个分页端点。
 *
 * 内容浏览要看到全部已同步条目，单页拉取会在条目涨过 200 后静默截断——把
 * 截断藏在"看起来还有更多"的假象里比慢一点更难查。这里按 total 翻页直到取完。
 */
async function fetchAll<T>(
  fetchPage: (
    limit: number,
    offset: number,
  ) => Promise<{ data: { items: T[]; total: number; available?: boolean } }>,
): Promise<{ items: T[]; total: number; available: boolean; truncated: boolean }> {
  const items: T[] = [];
  let total = 0;
  let available = true;
  let truncated = false;
  for (let page = 0; page < MAX_PAGES; page += 1) {
    const response = await fetchPage(PAGE_SIZE, page * PAGE_SIZE);
    total = response.data.total;
    if (response.data.available === false) available = false;
    items.push(...response.data.items);
    if (items.length >= total || response.data.items.length === 0) break;
  }
  // 翻到上限页仍未取齐，或整页空导致提前停时，如实标记截断，不让调用方把半份当全量
  truncated = items.length < total;
  return { items, total, available, truncated };
}

/**
 * 逐页拉全 L2 三桶（玩家互动 / 社交事实 / 世界记录）。
 *
 * 该端点三桶共用同一 limit/offset 分页，响应拍平为三桶数组加各自 total；
 * 单页拉取会在任一桶涨过页大小时静默藏条目，这里三桶同 offset 推进、
 * 各自累计，直到三桶都取齐或整页三桶全空。
 */
async function fetchAllL2(
  fetchPage: (limit: number, offset: number) => Promise<{ data: MaigoL2Response }>,
): Promise<{
  available: boolean;
  interactions: MaigoL2InteractionItem[];
  interactionsTotal: number;
  socialFacts: MaigoL2SocialFactItem[];
  socialFactsTotal: number;
  world: MaigoWorldRecordItem[];
  worldTotal: number;
  truncated: boolean;
}> {
  const interactions: MaigoL2InteractionItem[] = [];
  const socialFacts: MaigoL2SocialFactItem[] = [];
  const world: MaigoWorldRecordItem[] = [];
  let interactionsTotal = 0;
  let socialFactsTotal = 0;
  let worldTotal = 0;
  let available = true;
  let truncated = false;
  for (let page = 0; page < MAX_PAGES; page += 1) {
    const response = await fetchPage(PAGE_SIZE, page * PAGE_SIZE);
    const data = response.data;
    if (data.available === false) available = false;
    interactionsTotal = data.interactions_total;
    socialFactsTotal = data.social_facts_total;
    worldTotal = data.world_total;
    interactions.push(...data.interactions);
    socialFacts.push(...data.social_facts);
    world.push(...data.world);
    const allCaughtUp =
      interactions.length >= interactionsTotal &&
      socialFacts.length >= socialFactsTotal &&
      world.length >= worldTotal;
    const emptyPage =
      data.interactions.length === 0 && data.social_facts.length === 0 && data.world.length === 0;
    if (allCaughtUp || emptyPage) break;
  }
  truncated =
    interactions.length < interactionsTotal ||
    socialFacts.length < socialFactsTotal ||
    world.length < worldTotal;
  return {
    available,
    interactions,
    interactionsTotal,
    socialFacts,
    socialFactsTotal,
    world,
    worldTotal,
    truncated,
  };
}

// 全部端点只读；[maigo_sync] 未启用或读取服务未接线时按 available=false 降级，不会 4xx/5xx
export const maigoSyncApi = {
  getStatus: () => api.get<MaigoSyncStatus>('/maigo-sync/status'),
  getBackfill: () => api.get<MaigoBackfillStatus>('/maigo-sync/backfill'),
  listPending: () => api.get<{ items: MaigoPendingCheckinItem[] }>('/maigo-sync/pending'),
  getRemoteOverview: () => api.get<MaigoRemoteOverview>('/maigo-sync/remote-overview'),

  // 同步内容页签：内容浏览要看到全部条目，故逐页拉全（单页截断会藏内容）
  listPushedL1: () =>
    fetchAll<MaigoPushedL1Response['items'][number]>((limit, offset) =>
      api.get<MaigoPushedL1Response>('/maigo-sync/content/backfill/l1', {
        params: { limit, offset },
      }),
    ),
  listPushedL0Sessions: () =>
    fetchAll<MaigoL0SessionsResponse['items'][number]>((limit, offset) =>
      api.get<MaigoL0SessionsResponse>('/maigo-sync/content/backfill/l0', {
        params: { limit, offset },
      }),
    ),
  getPushedL0Records: (liveSessionId: number) =>
    api.get<MaigoL0RecordsResponse>(
      `/maigo-sync/content/backfill/l0/${encodeURIComponent(liveSessionId)}`,
    ),
  listPushedL2: () =>
    fetchAllL2((limit, offset) =>
      api.get<MaigoL2Response>('/maigo-sync/content/backfill/l2', {
        params: { limit, offset },
      }),
    ),
  listCheckins: () =>
    fetchAll<MaigoCheckinsResponse['items'][number]>((limit, offset) =>
      api.get<MaigoCheckinsResponse>('/maigo-sync/content/checkins', {
        params: { limit, offset },
      }),
    ),
  getCheckin: (liveSessionId: number) =>
    api.get<MaigoCheckinDetailResponse>(
      `/maigo-sync/content/checkins/${encodeURIComponent(liveSessionId)}`,
    ),
  listReceived: (kind = '') =>
    fetchAll<MaigoReceivedResponse['items'][number]>((limit, offset) =>
      api.get<MaigoReceivedResponse>('/maigo-sync/content/received', {
        params: { limit, offset, kind },
      }),
    ),
};
