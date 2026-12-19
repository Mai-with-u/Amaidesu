/**
 * 场次复盘页选场器状态机（单选，仅单场分析）
 *
 * 协调四方输入：场次列表装载、默认"最新已结束正式场"、`?session=` 深链、页头
 * 选场控件（上一场 / 场次下拉 / 下一场 / 回到最新），外加 keep-alive 切回页面的
 * 静默刷新。规则：
 * - 首次挂载：优先应用 `?session=` 深链，否则默认选最新已结束正式场（ADR-050：
 *   统计复盘只认正式场；全无正式场回退最新已结束）；同时跳过紧随首次挂载触发的
 *   那一次 `onActivated`，避免双发请求；
 * - 切回页面（或手动刷新）时静默刷新列表：带入新深链则切到目标场次；用户仍停在
 *   旧的自动默认场次（或尚无选择且未手动改过）时自动跟进到最新已结束场次；
 *   手动选定与已应用深链一律保留不覆盖；
 * - 上一场/下一场按开播时间在已结束场次序列里移动（进行中场次不参与换班，
 *   避免跳进没有复盘数据的一场）；"回到最新"回到自动默认口径的最新已结束正式场。
 *
 * keep-alive 生命周期语义：本组合式在 setup 期注册 onMounted / onActivated，
 * 依赖外层路由 `<keep-alive>`；不含定时器、事件订阅或 WebSocket。
 */
import { computed, onActivated, onMounted, ref, type Ref } from 'vue';
import { useRoute } from 'vue-router';
import { liveSessionsApi } from '@/api';
import type { LiveSessionItem } from '@/types';
import { getApiErrorMessage } from '@/utils/apiError';
import { formatDateTimeMinute } from '@/utils/format';
import { parseSessionDeepLink } from '@/utils/sessionDeepLink';
import { sessionSummary } from '@/utils/sessionManager';

export interface UseSessionSelectionOptions {
  /** 页面级错误横幅：列表加载失败写入、成功清空（与复盘聚合错误共用一格） */
  errorMessage: Ref<string>;
}

export type SessionListLoadMode = 'initial' | 'activated' | 'manual';

/**
 * 选场器选项第一行文案：开播时间（定长到分）在前保证各选项时间列对齐，
 * 后接标题；彩排标注与进行中标注贴近标题不变语义。
 * 纯函数置于模块级，供选场选项组件（SessionSelectOption）与组合式共用同一口径。
 */
export function sessionLabel(item: LiveSessionItem): string {
  const title = item.title || `场次 #${item.live_session_id}`;
  // 彩排场显式标注（默认选中不会落在它上面，选中即用户显式行为）
  const rehearsal = item.kind === 'rehearsal' ? '彩排 · ' : '';
  // 进行中场次在列表中显式标注，避免被误当历史场次深链回看
  const ongoing = item.ended_at_ms === null ? '（进行中）' : '';
  return `${formatDateTimeMinute(item.started_at_ms)} · ${rehearsal}${title}${ongoing}`;
}

export function useSessionSelection(options: UseSessionSelectionOptions) {
  const { errorMessage } = options;
  const route = useRoute();

  const sessions = ref<LiveSessionItem[]>([]);
  const sessionsLoading = ref(false);
  /** 当前选中的单场（null=尚无选择） */
  const selectedId = ref<number | null>(null);

  /** 已结束场次按开播时间正序排列，供上一场/下一场换班（进行中场次不参与） */
  const endedOrdered = computed<LiveSessionItem[]>(() =>
    sessions.value
      .filter(item => item.ended_at_ms !== null)
      .sort((a, b) => a.started_at_ms - b.started_at_ms),
  );

  /** 场次列表请求序号：并发或快速切页时只认最后发起的响应 */
  let sessionsSeq = 0;
  /** 当前选中是否停留在页面自动选中的"最新已结束场次"；用户手动改动或深链命中后置 null */
  let autoSelectedDefaultId: number | null = null;
  /** 用户是否主动操作过选场控件，用于区分"从未选过"与"用户主动改选" */
  let userTouchedSelection = false;
  /** 最近一次已应用的 ?session= 深链原始字符串，用于识别切回页面时是否带入了新的深链 */
  let appliedDeepLinkQuery = '';
  /** Vue keep-alive 首次挂载后会紧接着触发一次 onActivated：置 true 跳过这次重复拉取 */
  let skipNextActivated = false;

  /** 用户手动改选场次：标记为手动选择并清除已应用深链记录，后续静默刷新不再覆盖 */
  function select(id: number | null): void {
    userTouchedSelection = true;
    autoSelectedDefaultId = null;
    appliedDeepLinkQuery = '';
    selectedId.value = id;
  }

  /** 上一场/下一场换班属手动改选：走同一标记路径（静默刷新不覆盖用户位置） */
  function selectNeighbor(offset: -1 | 1): void {
    if (selectedId.value === null) return;
    const index = endedOrdered.value.findIndex(item => item.live_session_id === selectedId.value);
    if (index < 0) return;
    const target = endedOrdered.value[index + offset];
    if (target) select(target.live_session_id);
  }

  /** "回到最新"：按自动默认口径（最新已结束正式场，全无正式场回退最新已结束） */
  function goLatest(): void {
    const ended = sessions.value.filter(item => item.ended_at_ms !== null);
    const latest = ended.find(item => item.kind === 'live') ?? ended[0];
    if (latest) select(latest.live_session_id);
  }

  /**
   * 加载场次列表并按来源模式更新选中态。
   *
   * - initial（首次挂载）：优先应用 ?session= 深链，否则默认选最新已结束场次；
   * - activated（keep-alive 切回静默刷新）/ manual（点工具栏刷新）：
   *   若带入新的 ?session= 深链则切到目标场次；若仍停留在旧自动默认场次（或此前
   *   尚无已结束场次且用户未手动改过）且列表出现更新的已结束场次，自动跟进到
   *   最新已结束场次；用户手动选定的特定场次或已有深链保持不动。
   */
  async function loadSessions(mode: SessionListLoadMode = 'initial'): Promise<boolean> {
    const seq = ++sessionsSeq;
    // 切回静默刷新时若已有数据则不闪加载态，首次与手动刷新正常展示
    const showSpinner = mode !== 'activated' || sessions.value.length === 0;
    if (showSpinner) sessionsLoading.value = true;
    try {
      const resp = await liveSessionsApi.list({ limit: 200 });
      if (seq !== sessionsSeq) return false;
      errorMessage.value = '';
      const items = resp.data.items;
      sessions.value = items;

      const rawDeepLink = String(route.query.session ?? '').trim();
      const hasNewDeepLink =
        rawDeepLink.length > 0 && (mode === 'initial' || rawDeepLink !== appliedDeepLinkQuery);
      if (hasNewDeepLink) {
        const deepLinkIds = parseSessionDeepLink(rawDeepLink);
        // 单选语义：多值深链只取第一个（历史多选格式的残留参数不再展开合并）
        const linkedId = deepLinkIds.find(id => items.some(item => item.live_session_id === id));
        appliedDeepLinkQuery = rawDeepLink;
        if (linkedId != null) {
          autoSelectedDefaultId = null;
          selectedId.value = linkedId;
          return true;
        }
        if (mode !== 'initial') return true;
      }

      // 默认选中只认正式场（ADR-050：统计复盘只认正式场，彩排场观众侧数据为模拟）；
      // 全无正式场时回退最新已结束，避免空选场器无可选项
      const ended = items.filter(item => item.ended_at_ms !== null);
      const latestEnded = ended.find(item => item.kind === 'live') ?? ended[0];
      if (mode === 'initial') {
        if (latestEnded) {
          autoSelectedDefaultId = latestEnded.live_session_id;
          selectedId.value = latestEnded.live_session_id;
        }
        return true;
      }

      // 切回页面或点刷新：仅当用户仍停在旧自动默认场次（或初始无可选场次且未手动改过）时，
      // 自动跟进到最新已结束场次；手动选择或深链场次一律尊重用户当前选择
      const stayingOnAutoDefault =
        autoSelectedDefaultId !== null && selectedId.value === autoSelectedDefaultId;
      const waitingForFirstEnded = !userTouchedSelection && selectedId.value === null;
      if ((stayingOnAutoDefault || waitingForFirstEnded) && latestEnded) {
        if (latestEnded.live_session_id !== selectedId.value) {
          autoSelectedDefaultId = latestEnded.live_session_id;
          selectedId.value = latestEnded.live_session_id;
        }
      }
      return true;
    } catch (error) {
      if (seq !== sessionsSeq) return false;
      errorMessage.value = getApiErrorMessage(error, '场次列表加载失败');
      return false;
    } finally {
      if (seq === sessionsSeq) sessionsLoading.value = false;
    }
  }

  onMounted(() => {
    skipNextActivated = true;
    void loadSessions('initial');
  });

  onActivated(() => {
    if (skipNextActivated) {
      skipNextActivated = false;
      return;
    }
    void loadSessions('activated');
  });

  /**
   * 选场器选项第二行文案（这场发生了什么）：运营备注优先、模型概览兜底，
   * 选场器选项第二行文案（这场发生了什么）：运营备注优先、模型概览兜底，
   * 取值口径与场次管理页共用同一份 sessionSummary；两者皆空返回空串（该行不渲染）。
   */
  function sessionOverviewText(item: LiveSessionItem): string {
    return sessionSummary(item).text;
  }

  /** 下拉搜索关键词（el-select filterable 的自定义匹配交本组合式过滤） */
  const sessionFilterQuery = ref('');

  /** 下拉搜索回调：只记录关键词，过滤结果由 filteredSessions 计算得出 */
  function filterSessions(query: string): void {
    sessionFilterQuery.value = query;
  }

  /**
   * 下拉当前应展示的场次：按关键词匹配 时间 + 标题 + 备注/概览文本（大小写
   * 不敏感）；空关键词（含下拉刚打开时的重置）展示全部。
   */
  const filteredSessions = computed<LiveSessionItem[]>(() => {
    const query = sessionFilterQuery.value.trim().toLowerCase();
    if (!query) return sessions.value;
    return sessions.value.filter(item =>
      `${sessionLabel(item)} ${sessionOverviewText(item)}`.toLowerCase().includes(query),
    );
  });

  return {
    sessions,
    filteredSessions,
    filterSessions,
    sessionsLoading,
    selectedId,
    endedOrdered,
    select,
    goPrev: () => selectNeighbor(-1),
    goNext: () => selectNeighbor(1),
    goLatest,
    loadSessions,
    sessionLabel,
    sessionOverviewText,
  };
}
