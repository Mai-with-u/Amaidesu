/**
 * 时间线模式感知数据源（直播控制台）：按 实时 / 回看 / 放映 三态统一导出
 * 页面各消费面要用的数据——展示条目、双轨分节边界、任务事实、会话主键等。
 * 三态分派知识只落在本模块一处，页面不再自己写分支。
 *
 * 三态语义（mode 的取值，放映优先于场次模式）：
 * - live 实时：场次模式为 live 且未在放映。条目读事件缓冲（暂停冻结、清空
 *   游标语义在 useLiveTimeline），任务事实读实时事件，环节边界没有信息渠道
 *   （不传）；可检索与环节横幅的场次 = 进行中场次。
 * - browse 回看：场次模式为 replay 且未在放映。条目读该场归档（REST 明细
 *   映射），任务事实读归档原始明细；环节边界按场次查流程单执行事实；
 *   可检索与环节横幅的场次 = 所选场次。
 * - showing 放映：回放调试激活（useTimelineReplay）。可见条目、任务区间、
 *   环节分节都按游标前缀截断（游标未就位时为空）；可检索场次 = 回放场次。
 *
 * 接线（原来散在页面的声明顺序环在这里收口）：本模块持有共享来源过滤
 * agentFilter（三态共用一份，room 组与观众消息始终可见），先建放映状态机、
 * 后建时间线合成；放映激活经闭包 getter 作为回看加载挂起开关传给时间线
 * （getter 在 watch 派发时现读，同一同步批里刚写入的放映激活态也生效），
 * 页面不再中转共享状态。
 */

import { computed, ref, type Ref } from 'vue';
import { useEventsStore } from '@/stores';
import { useLiveTimeline } from '@/views/live-console/useLiveTimeline';
import { useTimelineReplay } from '@/composables/live/useTimelineReplay';
import { EVENT } from '@/types/events';
import { taskFactOf, type SegmentBoundary, type TaskFact } from '@/utils/liveLanes';
import type { AgentGroup, ShowEntry } from '@/utils/liveFeed';
import type { LiveSessionItem } from '@/types';

/** 控制台时间线的三态：live 实时 / browse 回看 / showing 放映 */
export type TimelineMode = 'live' | 'browse' | 'showing';

export interface UseTimelineSourcesOptions {
  /** 实时思考行（useThinkingStream.liveThinkingRows） */
  liveThinkingRows: Ref<ShowEntry[]>;
  /** 思考行隐藏游标（useThinkingStream.thinkingHiddenBeforeMs）；清空时间线时推进 */
  thinkingHiddenBeforeMs: Ref<number>;
  /** 场次模式（useLiveSessions.sessionMode） */
  sessionMode: Ref<'live' | 'replay'>;
  /** 回看中的场次（useLiveSessions.selectedSession） */
  selectedSession: Ref<LiveSessionItem | null>;
  /** 进行中场次主键（useLiveSessions.activeSessionId） */
  activeSessionId: Ref<number | null>;
}

export function useTimelineSources(options: UseTimelineSourcesOptions) {
  const {
    liveThinkingRows,
    thinkingHiddenBeforeMs,
    sessionMode,
    selectedSession,
    activeSessionId,
  } = options;
  const eventsStore = useEventsStore();

  // 共享来源过滤：放映状态机与时间线合成消费同一份（接线理由见头注释）
  const agentFilter = ref<'all' | AgentGroup>('all');

  const replay = useTimelineReplay({ agentFilter });
  const timeline = useLiveTimeline({
    liveThinkingRows,
    thinkingHiddenBeforeMs,
    sessionMode,
    selectedSession,
    agentFilter,
    browseDeferred: () => replay.active.value,
  });

  /** 当前三态：放映优先于场次模式（进入放映总是先选中场次；放映期间改选
   *  其他场次只动场次模式，数据仍按放映态取，直到退出放映） */
  const mode = computed<TimelineMode>(() => {
    if (replay.active.value) return 'showing';
    return sessionMode.value === 'replay' ? 'browse' : 'live';
  });

  /**
   * 喂给时间线的展示条目：放映=归档可见前缀（与游标同一口径）；其余两态=
   * 实时/回看缓冲（内容投影由三档视图各自决定，观众口径在 liveFeed.AUDIENCE_KINDS）
   */
  const displayEntries = computed<ShowEntry[]>(() =>
    mode.value === 'showing' ? replay.visibleEntries.value : timeline.entries.value,
  );

  /**
   * 后台视角与决策轨迹共用的条目流：放映态切到归档可见前缀（与观众视角同一
   * 游标口径），其余两态用实时/回看的全量缓冲
   */
  const laneEntries = computed<ShowEntry[]>(() =>
    mode.value === 'showing' ? replay.visibleEntries.value : timeline.allEntries.value,
  );

  /**
   * 未过滤条目（实时/回看缓冲的全量口径，不随放映切换）：决策轨迹与内容
   * 检索按全量呈现，来源过滤只作用于直播流
   */
  const allEntries = timeline.allEntries;

  /**
   * 双轨分节的环节边界：放映=回放自带的环节事实按游标前缀截断；回看=按场次
   * 查到的流程单执行事实；实时没有这个信息渠道（undefined，分节头沿用旧文案）。
   * 放映游标未就位（尚未开始步进）时无环节可断，给空数组
   */
  const laneBoundaries = computed<SegmentBoundary[] | undefined>(() => {
    if (mode.value === 'showing') {
      const cursorTs = replay.cursorTsMs.value;
      return replay.segmentBoundaries.value.filter(
        boundary => cursorTs !== null && boundary.startMs <= cursorTs,
      );
    }
    return mode.value === 'browse' ? timeline.replaySegmentBoundaries.value : undefined;
  });

  /**
   * 游戏侧任务事实：`task.changed` 的受理与终态各一条，配成"这次工具调用从
   * 几点到几点"。放映=放映归档按游标前缀截断（区间被游标截断的进行中任务
   * 如实显示为进行中）；回看=归档原始明细（看历史场次时事件缓冲里没有那场
   * 的数据）；实时=事件缓冲（三者同形状的载荷）
   */
  const taskFacts = computed<TaskFact[]>(() => {
    if (mode.value === 'showing') {
      const cursorTs = replay.cursorTsMs.value;
      if (cursorTs === null) return [];
      return replay.rawItems.value
        .filter(
          item => item.event_type === EVENT.taskChanged && item.data && item.ts_ms <= cursorTs,
        )
        .map(item => taskFactOf(item.data as Record<string, unknown>, item.ts_ms));
    }
    if (mode.value === 'browse') {
      return timeline.replayRawItems.value
        .filter(item => item.event_type === EVENT.taskChanged && item.data)
        .map(item => taskFactOf(item.data as Record<string, unknown>, item.ts_ms));
    }
    return eventsStore.events
      .filter(event => event.type === EVENT.taskChanged)
      .map(event => taskFactOf(event.data, event.timestamp_ms));
  });

  /**
   * 可检索的场次主键：实时=进行中场次（整场落库内容）；回看=所选场次；
   * 放映=回放场次（该档不显示搜索条，跳转会打乱放映游标）
   */
  const searchSessionId = computed<number | null>(() => {
    if (mode.value === 'showing') return replay.session.value?.live_session_id ?? null;
    if (mode.value === 'browse') return selectedSession.value?.live_session_id ?? null;
    return activeSessionId.value;
  });

  /**
   * 环节横幅的数据源场次：按场次取流程单事实——实时看进行中的场次，回看
   * 看正在回看的那场（事件流不带场次范围，按事件取会对错场）。放映态不在此
   * 特判：进入放映总是先选中场次，场次模式随之变为 replay，横幅自然指向
   * 被放映的那场
   */
  const rundownSessionId = computed<number | null>(() =>
    sessionMode.value === 'replay'
      ? (selectedSession.value?.live_session_id ?? null)
      : activeSessionId.value,
  );

  return {
    // —— 三态与模式感知数据（本模块的分派面） ——
    mode,
    displayEntries,
    laneEntries,
    allEntries,
    laneBoundaries,
    taskFacts,
    searchSessionId,
    rundownSessionId,

    // —— 实时缓冲（useLiveTimeline 透传：暂停/清空与回看翻页仍由页面编排） ——
    paused: timeline.paused,
    togglePause: timeline.togglePause,
    clearTimeline: timeline.clearTimeline,
    replayHasMore: timeline.replayHasMore,
    replayPruned: timeline.replayPruned,
    replayLoadingMore: timeline.replayLoadingMore,
    loadOlderReplay: timeline.loadOlderReplay,

    // —— 回放调试状态机（useTimelineReplay 透传：控制条/快捷键/深链消费） ——
    phase: replay.phase,
    session: replay.session,
    playing: replay.playing,
    pace: replay.pace,
    speed: replay.speed,
    active: replay.active,
    cursor: replay.cursor,
    cursorTsMs: replay.cursorTsMs,
    archiveStartMs: replay.archiveStartMs,
    archiveEndMs: replay.archiveEndMs,
    pruned: replay.pruned,
    truncated: replay.truncated,
    totalCount: replay.totalCount,
    start: replay.start,
    exit: replay.exit,
    togglePlay: replay.togglePlay,
    pause: replay.pause,
    stepForward: replay.stepForward,
    stepBack: replay.stepBack,
    setPace: replay.setPace,
    setSpeed: replay.setSpeed,
    jumpToTime: replay.jumpToTime,
  };
}
