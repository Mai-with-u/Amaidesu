/**
 * 「Maigo 同步」页同步内容页签的数据面：出账三层（L1/L0/L2）、签入留档、接收留档。
 *
 * 生命周期语义：页面在 keep-alive 内，但本组合式不含定时器/订阅/WebSocket——
 * 内容页签首次激活时 loadAll() 拉一次全量列表，之后靠手动刷新，不自动轮询。
 * 场次级明细（L0 原件、签入载荷）点开时按需懒取；每个列表与每场明细各带请求
 * 序号，先发后到的响应直接丢弃。错误与空态分开：error 非空由面板渲染错误，
 * 不把空列表当"没有同步内容"。
 */
import { ref } from 'vue';
import { maigoSyncApi } from '@/api/maigoSync';
import type {
  MaigoCheckinDetailResponse,
  MaigoCheckinSummaryItem,
  MaigoL0RecordItem,
  MaigoL0SessionItem,
  MaigoL2InteractionItem,
  MaigoL2SocialFactItem,
  MaigoPushedL1Item,
  MaigoReceivedItem,
  MaigoWorldRecordItem,
} from '@/types/maigoSync';
import { getApiErrorMessage } from '@/utils/apiError';

export const MAIGO_CONTENT_PAGE_SIZE = 50;

/** 接收留档的类型过滤项（与后端留档 kind 值一一对应） */
export const MAIGO_RECEIVED_KINDS = [
  { value: '', label: '全部' },
  { value: 'checkout_brief', label: '开播简报' },
  { value: 'signal', label: '跨端便条' },
  { value: 'topic_used', label: '话头选用' },
] as const;

export function useMaigoContent() {
  const available = ref(true);
  const loading = ref(false);
  const loadError = ref('');

  const l1Items = ref<MaigoPushedL1Item[]>([]);
  const l1Total = ref(0);
  const l0Sessions = ref<MaigoL0SessionItem[]>([]);
  const l0Total = ref(0);
  const l2Interactions = ref<MaigoL2InteractionItem[]>([]);
  const l2InteractionsTotal = ref(0);
  const l2SocialFacts = ref<MaigoL2SocialFactItem[]>([]);
  const l2SocialFactsTotal = ref(0);
  const l2World = ref<MaigoWorldRecordItem[]>([]);
  const l2WorldTotal = ref(0);
  const checkins = ref<MaigoCheckinSummaryItem[]>([]);
  const checkinsTotal = ref(0);
  const received = ref<MaigoReceivedItem[]>([]);
  const receivedTotal = ref(0);
  const receivedKind = ref('');

  /** 场次级明细缓存：sid → 原件明细（null = 已知无留档/未回填） */
  const l0RecordsBySid = ref<Record<number, MaigoL0RecordItem[] | null>>({});
  const checkinDetailBySid = ref<Record<number, MaigoCheckinDetailResponse | null>>({});

  let listSeq = 0;
  let loadedOnce = false;
  const l0DetailSeqs: Record<number, number> = {};
  const checkinDetailSeqs: Record<number, number> = {};

  async function loadLists(): Promise<void> {
    const seq = ++listSeq;
    loading.value = true;
    loadError.value = '';
    const pageSize = MAIGO_CONTENT_PAGE_SIZE;
    const [l1Res, l0Res, l2Res, checkinsRes, receivedRes] = await Promise.allSettled([
      maigoSyncApi.listPushedL1(pageSize, 0),
      maigoSyncApi.listPushedL0Sessions(pageSize, 0),
      maigoSyncApi.listPushedL2(pageSize, 0),
      maigoSyncApi.listCheckins(pageSize, 0),
      maigoSyncApi.listReceived(pageSize, 0, receivedKind.value),
    ]);
    if (seq !== listSeq) return;
    let firstError = '';
    const apply = <T>(
      result: PromiseSettledResult<{ data: T }>,
      applyFn: (data: T) => void,
      fallback: string,
    ) => {
      if (result.status === 'fulfilled') {
        applyFn(result.value.data);
      } else {
        firstError ||= getApiErrorMessage(result.reason, fallback);
      }
    };
    apply(
      l1Res,
      d => {
        available.value = d.available;
        l1Items.value = d.items;
        l1Total.value = d.total;
      },
      '已回填主线事件读取失败',
    );
    apply(
      l0Res,
      d => {
        l0Sessions.value = d.items;
        l0Total.value = d.total;
      },
      '已回填场次读取失败',
    );
    apply(
      l2Res,
      d => {
        l2Interactions.value = d.interactions;
        l2InteractionsTotal.value = d.interactions_total;
        l2SocialFacts.value = d.social_facts;
        l2SocialFactsTotal.value = d.social_facts_total;
        l2World.value = d.world;
        l2WorldTotal.value = d.world_total;
      },
      '已回填图谱内容读取失败',
    );
    apply(
      checkinsRes,
      d => {
        checkins.value = d.items;
        checkinsTotal.value = d.total;
      },
      '签入留档读取失败',
    );
    apply(
      receivedRes,
      d => {
        received.value = d.items;
        receivedTotal.value = d.total;
      },
      '接收留档读取失败',
    );
    loadError.value = firstError;
    loadedOnce = true;
    loading.value = false;
  }

  /** 手动刷新：重拉当前过滤下的五个列表（明细缓存保留） */
  async function refresh(): Promise<void> {
    await loadLists();
  }

  /** 首次进入内容页签时调用一次；重复调用不重拉 */
  async function ensureLoaded(): Promise<void> {
    if (!loadedOnce) {
      await loadLists();
    }
  }

  async function loadL0Records(liveSessionId: number): Promise<void> {
    const seq = (l0DetailSeqs[liveSessionId] ?? 0) + 1;
    l0DetailSeqs[liveSessionId] = seq;
    try {
      const response = await maigoSyncApi.getPushedL0Records(liveSessionId);
      if (l0DetailSeqs[liveSessionId] !== seq) return;
      l0RecordsBySid.value = { ...l0RecordsBySid.value, [liveSessionId]: response.data.records };
    } catch (err) {
      if (l0DetailSeqs[liveSessionId] !== seq) return;
      l0RecordsBySid.value = { ...l0RecordsBySid.value, [liveSessionId]: null };
      loadError.value = getApiErrorMessage(err, '本场原件明细读取失败');
    }
  }

  async function loadCheckinDetail(liveSessionId: number): Promise<void> {
    const seq = (checkinDetailSeqs[liveSessionId] ?? 0) + 1;
    checkinDetailSeqs[liveSessionId] = seq;
    try {
      const response = await maigoSyncApi.getCheckin(liveSessionId);
      if (checkinDetailSeqs[liveSessionId] !== seq) return;
      checkinDetailBySid.value = { ...checkinDetailBySid.value, [liveSessionId]: response.data };
    } catch (err) {
      if (checkinDetailSeqs[liveSessionId] !== seq) return;
      checkinDetailBySid.value = { ...checkinDetailBySid.value, [liveSessionId]: null };
      loadError.value = getApiErrorMessage(err, '本场签入留档读取失败');
    }
  }

  /** 切换接收留档的类型过滤后重拉该列表 */
  async function filterReceived(kind: string): Promise<void> {
    receivedKind.value = kind;
    const seq = ++listSeq;
    loading.value = true;
    try {
      const response = await maigoSyncApi.listReceived(MAIGO_CONTENT_PAGE_SIZE, 0, kind);
      if (seq !== listSeq) return;
      received.value = response.data.items;
      receivedTotal.value = response.data.total;
    } catch (err) {
      if (seq !== listSeq) return;
      loadError.value = getApiErrorMessage(err, '接收留档读取失败');
    } finally {
      if (seq === listSeq) loading.value = false;
    }
  }

  return {
    available,
    loading,
    loadError,
    l1Items,
    l1Total,
    l0Sessions,
    l0Total,
    l2Interactions,
    l2InteractionsTotal,
    l2SocialFacts,
    l2SocialFactsTotal,
    l2World,
    l2WorldTotal,
    checkins,
    checkinsTotal,
    received,
    receivedTotal,
    receivedKind,
    l0RecordsBySid,
    checkinDetailBySid,
    loadAll: loadLists,
    refresh,
    ensureLoaded,
    loadL0Records,
    loadCheckinDetail,
    filterReceived,
  };
}

/** 组合式返回状态（页面持有单实例，经 prop 传给三个内容面板） */
export type MaigoContentState = ReturnType<typeof useMaigoContent>;
