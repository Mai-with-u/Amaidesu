/**
 * 「Maigo 同步」页同步内容页签的数据面：内容源 → 条目。
 *
 * 对外只给"哪些内容源、各源下是什么条目"的视图模型，格式化与类型分流收在
 * 内部（``maigoEntries.ts`` 的适配器），页面与列表组件不接触原始响应形状。
 *
 * 内容源分三类：场次（按时间，左列主轴）、存档级内容桶（社交事实、世界笔记
 * 与同伴名册——它们没有场次归属）、留档（签入与接收，只覆盖留档上线之后）。
 *
 * 生命周期语义：页面在 keep-alive 内，但本组合式不含定时器/订阅/WebSocket——
 * 内容页签首次激活时 ensureLoaded() 拉一次，之后靠手动刷新，不自动轮询。
 * 场次级原件明细按需懒取；每个列表与每场明细各带请求序号，先发后到的响应
 * 直接丢弃。错误与空态分开：error 非空由页面渲染错误，不把空列表当"没有内容"。
 */
import { computed, ref, watch } from 'vue';
import { maigoSyncApi } from '@/api/maigoSync';
import {
  SYNC_ENTRY_LABELS,
  toCheckinEntries,
  toInteractionEntries,
  toL0Entries,
  toL1Entries,
  toReceivedEntries,
  toSessionSource,
  toSocialFactEntries,
  toWorldEntries,
} from '@/components/maigo/maigoEntries';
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
  SyncContentSource,
  SyncEntry,
  SyncEntryKind,
} from '@/types/maigoSync';
import { getApiErrorMessage } from '@/utils/apiError';

export const MAIGO_CONTENT_PAGE_SIZE = 200;

/** 接收留档的类型过滤项（与后端留档 kind 值一一对应） */
export const MAIGO_RECEIVED_KINDS = [
  { value: '', label: '全部' },
  { value: 'checkout_brief', label: '开播简报' },
  { value: 'signal', label: '跨端便条' },
  { value: 'topic_used', label: '话头选用' },
  { value: 'board_message', label: '留言板留言' },
] as const;

export function useMaigoContent() {
  const available = ref(true);
  const loading = ref(false);
  const loadError = ref('');

  const l1Items = ref<MaigoPushedL1Item[]>([]);
  const l0Sessions = ref<MaigoL0SessionItem[]>([]);
  const l2Interactions = ref<MaigoL2InteractionItem[]>([]);
  const l2SocialFacts = ref<MaigoL2SocialFactItem[]>([]);
  const l2World = ref<MaigoWorldRecordItem[]>([]);
  const checkins = ref<MaigoCheckinSummaryItem[]>([]);
  const received = ref<MaigoReceivedItem[]>([]);
  const receivedKind = ref('');

  /** 场次级原件明细缓存：sid → 原件行（null = 已知无明细或读取失败） */
  const l0RecordsBySid = ref<Record<number, MaigoL0RecordItem[] | null>>({});
  /** 签入留档详情缓存：sid → 留档详情（null = 无留档） */
  const checkinDetailBySid = ref<Record<number, MaigoCheckinDetailResponse | null>>({});
  /** 明细级错误（某场明细读不到）；与列表级 loadError 分开，避免一处的失败盖住整页 */
  const detailError = ref('');

  /** 当前选中的内容源（默认第一个场次） */
  const selectedSourceKey = ref('');

  let listSeq = 0;
  let loadedOnce = false;
  const l0DetailSeqs: Record<number, number> = {};
  const checkinDetailSeqs: Record<number, number> = {};

  async function loadLists(): Promise<void> {
    const seq = ++listSeq;
    loading.value = true;
    loadError.value = '';
    const [l1Res, l0Res, l2Res, checkinsRes, receivedRes] = await Promise.allSettled([
      maigoSyncApi.listPushedL1(),
      maigoSyncApi.listPushedL0Sessions(),
      maigoSyncApi.listPushedL2(),
      maigoSyncApi.listCheckins(),
      maigoSyncApi.listReceived(receivedKind.value),
    ]);
    if (seq !== listSeq) return;
    let firstError = '';
    const apply = <T>(
      result: PromiseSettledResult<T>,
      applyFn: (data: T) => void,
      fallback: string,
    ) => {
      if (result.status === 'fulfilled') {
        applyFn(result.value);
      } else {
        firstError ||= getApiErrorMessage(result.reason, fallback);
      }
    };
    apply(
      l1Res,
      d => {
        available.value = d.available !== false;
        l1Items.value = d.items;
      },
      '已回填主线事件读取失败',
    );
    apply(
      l0Res,
      d => {
        l0Sessions.value = d.items;
      },
      '已回填场次读取失败',
    );
    apply(
      l2Res,
      d => {
        l2Interactions.value = d.data.interactions;
        l2SocialFacts.value = d.data.social_facts;
        l2World.value = d.data.world;
      },
      '已回填图谱内容读取失败',
    );
    apply(
      checkinsRes,
      d => {
        checkins.value = d.items;
      },
      '签入留档读取失败',
    );
    apply(
      receivedRes,
      d => {
        received.value = d.items;
      },
      '接收留档读取失败',
    );
    loadError.value = firstError;
    loadedOnce = true;
    loading.value = false;
    ensureSelection();
  }

  /** 选定一个内容源（场次或存档级桶） */
  function selectSource(key: string): void {
    if (selectedSourceKey.value === key) return;
    selectedSourceKey.value = key;
    const source = sources.value.find(item => item.key === key);
    if (source && source.group === 'session') {
      void loadL0Records(source.liveSessionId);
    }
  }

  /** 拉取某场的原件明细（懒取，已缓存的不重复请求） */
  async function loadL0Records(liveSessionId: number): Promise<void> {
    if (liveSessionId in l0RecordsBySid.value) return;
    const seq = (l0DetailSeqs[liveSessionId] ?? 0) + 1;
    l0DetailSeqs[liveSessionId] = seq;
    try {
      const response = await maigoSyncApi.getPushedL0Records(liveSessionId);
      if (l0DetailSeqs[liveSessionId] !== seq) return;
      l0RecordsBySid.value = {
        ...l0RecordsBySid.value,
        [liveSessionId]: response.data.records ?? [],
      };
    } catch (err) {
      if (l0DetailSeqs[liveSessionId] !== seq) return;
      l0RecordsBySid.value = { ...l0RecordsBySid.value, [liveSessionId]: null };
      detailError.value = getApiErrorMessage(err, '本场原件明细读取失败');
    }
  }

  /** 拉取某场的签入留档详情（懒取） */
  async function loadCheckinDetail(liveSessionId: number): Promise<void> {
    if (liveSessionId in checkinDetailBySid.value) return;
    const seq = (checkinDetailSeqs[liveSessionId] ?? 0) + 1;
    checkinDetailSeqs[liveSessionId] = seq;
    try {
      const response = await maigoSyncApi.getCheckin(liveSessionId);
      if (checkinDetailSeqs[liveSessionId] !== seq) return;
      checkinDetailBySid.value = {
        ...checkinDetailBySid.value,
        [liveSessionId]: response.data ?? null,
      };
    } catch (err) {
      if (checkinDetailSeqs[liveSessionId] !== seq) return;
      checkinDetailBySid.value = { ...checkinDetailBySid.value, [liveSessionId]: null };
      detailError.value = getApiErrorMessage(err, '本场签入留档读取失败');
    }
  }

  /** 切换接收留档的类型过滤后重拉该列表 */
  async function filterReceived(kind: string): Promise<void> {
    receivedKind.value = kind;
    const seq = ++listSeq;
    loading.value = true;
    try {
      const response = await maigoSyncApi.listReceived(kind);
      if (seq !== listSeq) return;
      received.value = response.items;
    } catch (err) {
      if (seq !== listSeq) return;
      loadError.value = getApiErrorMessage(err, '接收留档读取失败');
    } finally {
      if (seq === listSeq) loading.value = false;
    }
  }

  // ---- 视图模型：内容源与条目 ----

  const l1Entries = computed(() => toL1Entries(l1Items.value));

  /**
   * 场次视图里的主线条目：只留承诺。
   *
   * L1 的档案行里程碑与 L0 原件里的档案行是同一批内容（回填时同一行既推
   * L1 主线也推 L0 原件），在场次视图里显示两遍是重复。L1 全量（含里程碑）
   * 另有独立源可查。
   */
  const l1Promises = computed(() => l1Entries.value.filter(e => e.kind === 'promise'));

  /** 每个场次下的条目数（该场的承诺 + 玩家互动；原件明细另计） */
  const sessionCounts = computed(() => {
    const counts = new Map<number, number>();
    for (const entry of l1Promises.value) {
      if (!entry.liveSessionId) continue;
      counts.set(entry.liveSessionId, (counts.get(entry.liveSessionId) ?? 0) + 1);
    }
    for (const entry of toInteractionEntries(l2Interactions.value)) {
      if (!entry.liveSessionId) continue;
      counts.set(entry.liveSessionId, (counts.get(entry.liveSessionId) ?? 0) + 1);
    }
    return counts;
  });

  /** 左列的内容源：场次（按开播时刻倒序）+ 存档级内容桶 + 留档 */
  const sources = computed<SyncContentSource[]>(() => {
    const counts = sessionCounts.value;
    const startedAt = new Map(l0Sessions.value.map(s => [s.id, s.started_at_ms]));
    const sessions: SyncContentSource[] = l0Sessions.value
      .map(session => toSessionSource(session, counts.get(session.id) ?? 0))
      .sort(
        (a, b) => (startedAt.get(b.liveSessionId) ?? 0) - (startedAt.get(a.liveSessionId) ?? 0),
      );
    const buckets: SyncContentSource[] = [];
    if (l1Entries.value.length) {
      buckets.push({
        key: 'bucket:l1',
        label: '主线事件全量',
        hint: '承诺与里程碑逐条',
        count: l1Entries.value.length,
        liveSessionId: 0,
        group: 'bucket',
      });
    }
    if (l2SocialFacts.value.length) {
      buckets.push({
        key: 'bucket:social_facts',
        label: '社交事实',
        hint: '存档级',
        count: l2SocialFacts.value.length,
        liveSessionId: 0,
        group: 'bucket',
      });
    }
    if (l2World.value.length) {
      buckets.push({
        key: 'bucket:world',
        label: '世界笔记与同伴',
        hint: '存档级',
        count: l2World.value.length,
        liveSessionId: 0,
        group: 'bucket',
      });
    }
    const journals: SyncContentSource[] = [];
    if (checkins.value.length) {
      journals.push({
        key: 'journal:checkins',
        label: '签入留档',
        hint: '只含留档上线后的场次',
        count: checkins.value.length,
        liveSessionId: 0,
        group: 'journal',
      });
    }
    if (received.value.length) {
      journals.push({
        key: 'journal:received',
        label: '从 Maigo 收到',
        hint: '简报 / 便条 / 话头 / 留言',
        count: received.value.length,
        liveSessionId: 0,
        group: 'journal',
      });
    }
    return [...sessions, ...buckets, ...journals];
  });

  /** 默认选中第一个有内容的场次 */
  function ensureSelection(): void {
    if (selectedSourceKey.value && sources.value.some(s => s.key === selectedSourceKey.value))
      return;
    const first = sources.value.find(s => s.group === 'session' && s.count > 0) ?? sources.value[0];
    if (!first) {
      selectedSourceKey.value = '';
      return;
    }
    selectedSourceKey.value = first.key;
    if (first.group === 'session') {
      void loadL0Records(first.liveSessionId);
    }
  }

  const selectedSource = computed(
    () => sources.value.find(s => s.key === selectedSourceKey.value) ?? null,
  );

  /** 当前选中源下的条目（未按类型过滤的全集） */
  const allEntries = computed<SyncEntry[]>(() => {
    const source = selectedSource.value;
    if (!source) return [];
    if (source.group === 'bucket') {
      if (source.key === 'bucket:l1') return l1Entries.value;
      if (source.key === 'bucket:social_facts') return toSocialFactEntries(l2SocialFacts.value);
      return toWorldEntries(l2World.value);
    }
    if (source.group === 'journal') {
      if (source.key === 'journal:checkins') return toCheckinEntries(checkins.value);
      return toReceivedEntries(received.value);
    }
    // 场次：承诺 + 玩家互动 + 该场原件明细（档案行只从 L0 出，避与 L1 里程碑重复）
    const sid = source.liveSessionId;
    const l0 = l0RecordsBySid.value[sid];
    return [
      ...l1Promises.value.filter(entry => entry.liveSessionId === sid),
      ...toInteractionEntries(l2Interactions.value).filter(entry => entry.liveSessionId === sid),
      ...toL0Entries(l0 ?? []),
    ];
  });

  /**
   * 当前源的类别页签（按条数倒序）。
   *
   * 一场 350 条里七成是游戏事件流水，直接平铺会把"这场的结论"与"她的原话"
   * 挤到屏幕外——按类别分页签让人自己挑，默认落在最有价值的那类。
   */
  const kindTabs = computed<{ kind: SyncEntryKind; label: string; count: number }[]>(() => {
    const counts = new Map<SyncEntryKind, number>();
    for (const entry of allEntries.value) {
      counts.set(entry.kind, (counts.get(entry.kind) ?? 0) + 1);
    }
    // 结论类排前面：档案行是"这场的结论"，主播原话是"她说了什么"
    const order: SyncEntryKind[] = ['archive_line', 'speech', 'promise', 'interaction'];
    return [...counts.entries()]
      .map(([kind, count]) => ({ kind, label: SYNC_ENTRY_LABELS[kind] ?? kind, count }))
      .sort((a, b) => {
        const ai = order.indexOf(a.kind);
        const bi = order.indexOf(b.kind);
        if (ai !== bi) return (ai === -1 ? 99 : ai) - (bi === -1 ? 99 : bi);
        return b.count - a.count;
      });
  });

  /** 当前选中的类别页签 */
  const activeKind = ref<SyncEntryKind | ''>('');

  /** 类别页签切换（源变化时回到默认类别） */
  function selectKind(kind: SyncEntryKind | ''): void {
    activeKind.value = kind;
  }

  /** 切源后重置到该源的默认类别 */
  watch(selectedSourceKey, () => {
    activeKind.value = '';
  });

  /** 当前页签下的条目；未选类别时取默认类别（首个页签） */
  const entries = computed<SyncEntry[]>(() => {
    const tabs = kindTabs.value;
    if (!tabs.length) return allEntries.value;
    const kind = activeKind.value || tabs[0].kind;
    return allEntries.value.filter(entry => entry.kind === kind);
  });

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

  return {
    available,
    loading,
    loadError,
    sources,
    selectedSourceKey,
    selectedSource,
    entries,
    allEntries,
    kindTabs,
    activeKind,
    receivedKind,
    l0RecordsBySid,
    checkinDetailBySid,
    detailError,
    selectSource,
    selectKind,
    loadL0Records,
    loadCheckinDetail,
    filterReceived,
    refresh,
    ensureLoaded,
  };
}

/** 组合式返回状态（页面持有单实例，经 prop 传给内容面板） */
export type MaigoContentState = ReturnType<typeof useMaigoContent>;
