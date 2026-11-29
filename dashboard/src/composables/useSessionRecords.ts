/**
 * 切片页"本场记录"数据面组合式：单场时间线记录的加载、向前翻页与整场搜索。
 *
 * 数据源是回看端点 GET /live-sessions/{id}/timeline（明细行 + 事件侧合并，
 * before_timestamp_ms 游标向前翻页）。单页 400 条——事件侧映射链路有 400 条
 * 保尾截断（liveFeed MAX_ENTRIES），页尺寸不越过它才不会丢页首事件；开场自动
 * 向前翻几页凑出常见场次的全量，更大的场次靠"加载更早"续翻。
 *
 * 本组合式只做取数，无定时器与订阅，不需要 keep-alive 生命周期语义；
 * 切场竞态用受理序号守卫（慢响应不得覆盖新场次）。
 */
import { computed, ref } from 'vue';
import { ElMessage } from 'element-plus';
import { liveSessionsApi } from '@/api';
import { getApiErrorMessage } from '@/utils/apiError';
import { buildClipRecords, type ClipRecord } from '@/utils/clipRecords';

/** 单页条数；压着事件侧映射的 400 条保尾截断，页内事件不会丢 */
const PAGE_LIMIT = 400;
/** 开场自动向前翻的页数（上限 2000 条）；更早的内容靠"加载更早"按钮续翻 */
const AUTO_PAGES = 5;

export function useSessionRecords() {
  /** 已加载记录（升序；新页向前拼接保持升序） */
  const records = ref<ClipRecord[]>([]);
  const loading = ref(false);
  const loadingOlder = ref(false);
  /** 还有更早的记录没加载（后端 has_more） */
  const hasMoreOlder = ref(false);
  /** 诊断天目录缺失（被清理）：事件侧记录不全的降级提示数据源 */
  const eventsPruned = ref(false);

  /** 整场搜索结果；null = 非搜索态（正常记录流） */
  const searchResults = ref<ClipRecord[] | null>(null);
  const searching = ref(false);

  // 受理序号：快速切场时丢弃过期响应（慢响应不得覆盖新场次）
  let openSeq = 0;
  let activeSessionId: number | null = null;

  function reset(): void {
    records.value = [];
    hasMoreOlder.value = false;
    eventsPruned.value = false;
    searchResults.value = null;
  }

  /** 打开一场：自动向前翻页凑出记录流（进行中场次取到当前时刻为止） */
  async function openSession(sessionId: number): Promise<void> {
    const seq = ++openSeq;
    activeSessionId = sessionId;
    reset();
    loading.value = true;
    try {
      let cursor: number | undefined = undefined;
      let more = false;
      const accumulated: ClipRecord[] = [];
      for (let page = 0; page < AUTO_PAGES; page++) {
        const response = await liveSessionsApi.timeline(
          sessionId,
          cursor === undefined
            ? { limit: PAGE_LIMIT }
            : { limit: PAGE_LIMIT, before_timestamp_ms: cursor },
        );
        if (seq !== openSeq) return;
        // 每页内部升序；向前翻页要拼到已加载内容的前面
        accumulated.unshift(...buildClipRecords(response.data.items));
        more = response.data.has_more;
        eventsPruned.value = eventsPruned.value || response.data.events_pruned;
        const oldest = response.data.items[0]?.ts_ms;
        if (!more || oldest === undefined) break;
        cursor = oldest;
      }
      if (seq !== openSeq) return;
      records.value = accumulated;
      hasMoreOlder.value = more;
    } catch (error) {
      if (seq !== openSeq) return;
      ElMessage.error(getApiErrorMessage(error, '本场记录加载失败'));
    } finally {
      if (seq === openSeq) loading.value = false;
    }
  }

  /** 加载更早一页：以当前最旧记录时刻为游标，结果向前拼接 */
  async function loadOlder(): Promise<void> {
    const sessionId = activeSessionId;
    if (
      sessionId === null ||
      !hasMoreOlder.value ||
      loadingOlder.value ||
      searchResults.value !== null
    ) {
      return;
    }
    const oldest = records.value[0]?.tsMs;
    if (oldest === undefined) return;
    loadingOlder.value = true;
    try {
      const response = await liveSessionsApi.timeline(sessionId, {
        limit: PAGE_LIMIT,
        before_timestamp_ms: oldest,
      });
      if (sessionId !== activeSessionId) return;
      records.value = [...buildClipRecords(response.data.items), ...records.value];
      hasMoreOlder.value = response.data.has_more;
      eventsPruned.value = eventsPruned.value || response.data.events_pruned;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '更早的记录加载失败'));
    } finally {
      if (sessionId === activeSessionId) loadingOlder.value = false;
    }
  }

  /** 整场搜索（明细行 + 事件侧全文命中，不限已加载窗口）；空查询不发起 */
  async function runSearch(keyword: string): Promise<void> {
    const sessionId = activeSessionId;
    const trimmed = keyword.trim();
    if (sessionId === null || trimmed === '') return;
    searching.value = true;
    try {
      const response = await liveSessionsApi.search(sessionId, { q: trimmed, limit: 200 });
      if (sessionId !== activeSessionId) return;
      searchResults.value = buildClipRecords(response.data.items);
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '搜索失败'));
    } finally {
      if (sessionId === activeSessionId) searching.value = false;
    }
  }

  /** 退出搜索态，回到记录流 */
  function exitSearch(): void {
    searchResults.value = null;
  }

  /** 时间轴素材轨标记：礼物/醒目留言/上舰/游戏事件的时刻（随已加载记录补全） */
  const materialMarkers = computed<ClipRecord[]>(() =>
    records.value.filter(
      r =>
        r.type === 'gift' ||
        r.type === 'super_chat' ||
        r.type === 'guard' ||
        r.type === 'game_event',
    ),
  );

  return {
    records,
    loading,
    loadingOlder,
    hasMoreOlder,
    eventsPruned,
    searchResults,
    searching,
    openSession,
    loadOlder,
    runSearch,
    exitSearch,
    materialMarkers,
  };
}
