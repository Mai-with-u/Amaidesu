/**
 * 时间线内容合成：实时缓冲（暂停冻结 / 清空游标 / 条目重建节流）+
 * 场次回看（REST 明细映射）+ 双来源按时间归并后的统一展示条目。
 *
 * 页面私有状态，由 useTimelineSources 装配。思考行与隐藏游标由
 * useThinkingStream 持有、参数注入：本组合式函数只读思考行引用，清空时推进
 * 游标（只写这一处）。场次模式与选中场次由 useLiveSessions 持有、参数注入
 * （回看加载的触发源）。来源过滤与放映激活也是注入态：过滤态由本模块与回放
 * 状态机共用，放映激活经 browseDeferred 挂起回看加载——两者都只读，不感知
 * 对方的存在。
 */

import { computed, onScopeDispose, ref, watch, type Ref } from 'vue';
import { storeToRefs } from 'pinia';
import { ElMessage } from 'element-plus';
import { useEventsStore } from '@/stores';
import { liveSessionsApi } from '@/api';
import { getApiErrorMessage } from '@/utils/apiError';
import { buildReplayEntries } from '@/utils/replayFeed';
import type { SegmentBoundary } from '@/utils/liveLanes';
import {
  MAX_ENTRIES,
  agentGroupOf,
  buildLiveEntries,
  mergeEntriesByTime,
  type AgentGroup,
  type FeedEvent,
  type ShowEntry,
} from '@/utils/liveFeed';
import type { LiveSessionItem, SessionTimelineItem } from '@/types';

export interface UseLiveTimelineOptions {
  /** 实时思考行（useThinkingStream.liveThinkingRows） */
  liveThinkingRows: Ref<ShowEntry[]>;
  /** 思考行隐藏游标（useThinkingStream.thinkingHiddenBeforeMs）；清空时间线时推进 */
  thinkingHiddenBeforeMs: Ref<number>;
  /** 场次模式（useLiveSessions.sessionMode） */
  sessionMode: Ref<'live' | 'replay'>;
  /** 回看中的场次（useLiveSessions.selectedSession） */
  selectedSession: Ref<LiveSessionItem | null>;
  /**
   * 回看加载挂起开关（回放放映态）：为真期间切到回看模式不拉归档，避免放映与
   * 回看对同一场各拉一轮；翻假后本 watch 再触发加载，落回看视图。不传=不挂起。
   * 开关在 watch 派发时现读：同一同步批里刚写入的放映激活态也生效。
   */
  browseDeferred?: () => boolean;
  /**
   * 来源过滤（'all' 或 Agent 组别名）：useTimelineSources 持有的共享态，
   * 与回放调试（useTimelineReplay）共用同一份；实时/回看条目按它过滤展示
   * （观众消息与场次边界始终可见）。
   */
  agentFilter: Ref<'all' | AgentGroup>;
}

export function useLiveTimeline(options: UseLiveTimelineOptions) {
  const { liveThinkingRows, thinkingHiddenBeforeMs, sessionMode, selectedSession } = options;
  const { events } = storeToRefs(useEventsStore());

  const paused = ref(false);
  /** 清空游标：记下当时缓冲区里的事件 id，之后重建时永久跳过（store 仍不丢数据） */
  const hiddenIds = ref<Set<string>>(new Set());
  const liveEntries = ref<ShowEntry[]>([]);

  /** 暂停期思考行快照：暂停时锁存当前思考行，恢复后回到实时
   *  （事件流靠 watch 跳过重建实现冻结，思考行是 computed、需单独锁存） */
  const frozenThinkingRows = ref<ShowEntry[] | null>(null);

  /** 时间线显示模式：timeline=单列沿脊线；chat=会话模式（观众左/主播右气泡对齐，
   * 原独立会话调试页的显示形态） */

  /** 来源过滤：按 Agent 组别过滤展示条目（观众消息与场次边界不过滤——观众始终
   *  可见）；与回放调试共用 useTimelineSources 持有的同一份（注入态） */
  const agentFilter = options.agentFilter;

  /** chips 点击处理：el-check-tag 在「勾选→取消勾选」时都会触发 change；
   *  排他语义下只接受「点亮」动作，避免误触把已选中态切走 */
  function handleAgentChip(value: 'all' | AgentGroup, checked: boolean): void {
    if (checked) agentFilter.value = value;
  }

  /** 条目重建节流：每条事件到达都会触发 buildLiveEntries 全量折叠，复杂任务期间
   * 工具结果高频涌入时按固定间隔合并重建（尾沿触发，静默后最终态仍会落地） */
  const REBUILD_INTERVAL_MS = 250;
  let rebuildTimer: ReturnType<typeof setTimeout> | null = null;
  let lastRebuildMs = 0;
  let pendingRebuild: Array<FeedEvent[]> | null = null;
  let pendingHidden: Set<string> | null = null;

  watch(
    [events, paused, hiddenIds],
    ([list, isPaused, hidden]) => {
      if (isPaused) return;
      pendingRebuild = [list as FeedEvent[]];
      pendingHidden = hidden;
      if (rebuildTimer) return;
      const wait = Math.max(0, REBUILD_INTERVAL_MS - (Date.now() - lastRebuildMs));
      rebuildTimer = setTimeout(() => {
        rebuildTimer = null;
        lastRebuildMs = Date.now();
        // 暂停期不重建（冻结语义）；恢复时 watch 会再排程
        if (paused.value || !pendingRebuild || pendingHidden === null) return;
        liveEntries.value = buildLiveEntries(pendingRebuild[0], pendingHidden);
      }, wait);
    },
    { immediate: true },
  );

  // 回看时间线：REST 明细 → ShowEntry（映射规则见 utils/replayFeed.ts）；
  // 事件侧由后端从诊断文件 ∪ 环形缓冲收集，游标向前翻页加载更早条目

  const replayEntries = ref<ShowEntry[]>([]);
  /** 回看原始明细（未映射）：原始事件流视图按原样呈现，不走卡片投影 */
  const replayRawItems = ref<SessionTimelineItem[]>([]);
  const replayLoading = ref(false);
  /** 是否还有更早条目（后端 has_more，"加载更早"按钮的显示依据） */
  const replayHasMore = ref(false);
  /** 诊断天目录缺失（被清理）：回看头部降级提示的数据源 */
  const replayPruned = ref(false);
  const replayLoadingMore = ref(false);
  /**
   * 本场流程单的环节执行事实（环节名 + 起止时刻）：回看窗口落在某环节内时，
   * 用它判断窗口内容属于哪个环节。空数组表示查过但没有环节事实。
   */
  const replaySegmentBoundaries = ref<SegmentBoundary[]>([]);

  /**
   * 环节执行事实：接口不可用或本场没有流程单事实时返回空数组，不影响时间线
   * 本身的加载（缺这份事实只影响分节头的命名，不影响内容展示）。
   */
  async function loadSegmentBoundaries(sessionId: number): Promise<SegmentBoundary[]> {
    try {
      const response = await liveSessionsApi.rundownExecution(sessionId);
      return response.data.segments.map(segment => ({
        title: segment.seg_title,
        startMs: segment.entered_at_ms,
        endMs: segment.left_at_ms,
      }));
    } catch {
      return [];
    }
  }

  async function loadReplayTimeline(item: LiveSessionItem): Promise<void> {
    replayLoading.value = true;
    try {
      const [response, boundaries] = await Promise.all([
        liveSessionsApi.timeline(item.live_session_id),
        loadSegmentBoundaries(item.live_session_id),
      ]);
      replayEntries.value = buildReplayEntries(response.data.items);
      replayRawItems.value = response.data.items;
      replayHasMore.value = response.data.has_more;
      replayPruned.value = response.data.events_pruned;
      replaySegmentBoundaries.value = boundaries;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '回看加载失败'));
      replayEntries.value = [];
      replayHasMore.value = false;
      replayPruned.value = false;
      replaySegmentBoundaries.value = [];
    } finally {
      replayLoading.value = false;
    }
  }

  /** 加载更早一页：以当前最旧条目时刻为游标，结果按时间前插 */
  async function loadOlderReplay(): Promise<void> {
    const item = selectedSession.value;
    if (
      sessionMode.value !== 'replay' ||
      !item ||
      !replayHasMore.value ||
      replayLoadingMore.value
    ) {
      return;
    }
    const oldestTs = replayEntries.value[0]?.tsMs;
    if (oldestTs === undefined) return;
    replayLoadingMore.value = true;
    try {
      const response = await liveSessionsApi.timeline(item.live_session_id, {
        before_timestamp_ms: oldestTs,
      });
      const older = buildReplayEntries(response.data.items);
      replayEntries.value = [...older, ...replayEntries.value];
      replayRawItems.value = [...response.data.items, ...replayRawItems.value];
      replayHasMore.value = response.data.has_more;
      replayPruned.value = replayPruned.value || response.data.events_pruned;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '更早内容加载失败'));
    } finally {
      replayLoadingMore.value = false;
    }
  }

  watch(
    [sessionMode, selectedSession, () => options.browseDeferred?.() ?? false],
    ([mode, selected, deferred]) => {
      // 放映挂起期间不拉回看归档（放映状态机自己拉全量），翻假后这里补触发
      if (mode === 'replay' && selected && !deferred) {
        void loadReplayTimeline(selected);
      }
    },
    { immediate: true },
  );

  /** 展示条目：两个模式都把 Agent 产生的卡过 agentFilter（观众消息与场次
   *  边界（room 组）始终可见）。实时模式先归并思考行；回看模式没有思考行
   *  （思考流不落库，思考正文按请求指针在卡片上懒取）。事件条目本身已按
   *  MAX_ENTRIES 限长，但思考行归并会突破上限（实测长任务 805/400）；
   *  展示条目统一限长保尾，与计数显示口径一致 */
  const entries = computed<ShowEntry[]>(() => {
    if (sessionMode.value === 'replay') {
      return agentFilter.value === 'all'
        ? replayEntries.value
        : replayEntries.value.filter(
            entry => agentGroupOf(entry) === 'room' || agentGroupOf(entry) === agentFilter.value,
          );
    }
    const thinkingRows = paused.value ? (frozenThinkingRows.value ?? []) : liveThinkingRows.value;
    const list = mergeEntriesByTime(liveEntries.value, thinkingRows);
    const filtered =
      agentFilter.value === 'all'
        ? list
        : list.filter(
            entry => agentGroupOf(entry) === 'room' || agentGroupOf(entry) === agentFilter.value,
          );
    return filtered.slice(-MAX_ENTRIES);
  });

  /** 未过滤条目：决策轨迹与原始事件流按全量口径呈现，来源过滤只作用于直播流 */
  const allEntries = computed<ShowEntry[]>(() => {
    if (sessionMode.value === 'replay') return replayEntries.value;
    const thinkingRows = paused.value ? (frozenThinkingRows.value ?? []) : liveThinkingRows.value;
    return mergeEntriesByTime(liveEntries.value, thinkingRows).slice(-MAX_ENTRIES);
  });

  function togglePause(): void {
    const next = !paused.value;
    // 暂停沿锁存当前思考行，恢复沿放回实时流（事件条目的冻结由 watch 跳过重建实现）
    frozenThinkingRows.value = next ? liveThinkingRows.value : null;
    paused.value = next;
  }

  function clearTimeline(): void {
    hiddenIds.value = new Set(events.value.map(event => event.id));
    liveEntries.value = [];
    // 思考行按时间游标隐藏（与 hiddenIds 同语义：只藏不删）
    const rows = paused.value ? (frozenThinkingRows.value ?? []) : liveThinkingRows.value;
    thinkingHiddenBeforeMs.value = rows.reduce(
      (max, row) => Math.max(max, row.tsMs),
      thinkingHiddenBeforeMs.value,
    );
  }

  onScopeDispose(() => {
    if (rebuildTimer) clearTimeout(rebuildTimer);
  });

  return {
    paused,
    agentFilter,
    handleAgentChip,
    entries,
    allEntries,
    replayRawItems,
    togglePause,
    clearTimeline,
    replayHasMore,
    replayPruned,
    replayLoadingMore,
    replaySegmentBoundaries,
    loadOlderReplay,
  };
}
