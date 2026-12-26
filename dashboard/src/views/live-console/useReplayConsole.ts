/**
 * 回放周边的页面级组合式（直播控制台）：错过计数、读屏播报、退出确认与
 * 回放位置深链（?rp=<场次id>&rpt=<游标时刻毫秒>）。
 *
 * 回放状态机本身在 composables/live/useTimelineReplay，这里只做包裹它的
 * 页面体验层。深链就地实现而非复用 useStreamPageQuery：后者回写时会整表
 * 替换 query（只保留注册字段），会抹掉本页既有的 ?session=&at= 回看深链；
 * 此处在原 query 上只增删自己的两个键，两套深链互不踩踏。
 */

import { computed, ref, watch, type Ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { ElMessage } from 'element-plus';

import { useEventsStore } from '@/stores';
import { confirmAction } from '@/utils/confirmAction';
import type { LiveSessionItem } from '@/types';

/** 回放位置深链的 query 键：场次 id 与游标时刻（毫秒） */
const REPLAY_QUERY_SESSION = 'rp';
const REPLAY_QUERY_CURSOR = 'rpt';

export interface UseReplayConsoleOptions {
  /** 回放状态机的激活态（错过计数的快照触发） */
  replayActive: Ref<boolean>;
  /** 回放中的场次（深链回写） */
  replaySession: Ref<LiveSessionItem | null>;
  /** 场次标题取值（读屏播报文案，与侧栏卡片同一口径） */
  sessionTitle: (item: LiveSessionItem | null) => string;
  /** 游标处条目时刻（深链回写值；null 表示游标无效） */
  replayCursorTsMs: Ref<number | null>;
  /** 页面模式：退出回放后落点文案用它区分回看与实时流 */
  sessionMode: Ref<'live' | 'replay'>;
  /** 场次列表（深链还原时按 rp 查目标场次） */
  sessions: Ref<LiveSessionItem[]>;
  /** 选中该场次并进入回放（深链还原复用页面入口） */
  startReplay: (item: LiveSessionItem) => Promise<void>;
  /** 回放状态机的退出入口（确认通过后调用） */
  exitReplayState: () => void;
  /** 回放状态机的时刻跳转（深链还原落游标） */
  jumpToTime: (tsMs: number) => void;
}

export function useReplayConsole(options: UseReplayConsoleOptions): {
  /** 回放期间已缓冲的实时事件数（进入回放时快照，差值即错过量） */
  bufferedCount: Ref<number>;
  /** 回放态切换的读屏播报文本 */
  announcement: Ref<string>;
  /** 退出回放：确认后离开回放态并对错过量如实提示 */
  exitReplay: () => Promise<void>;
  /**
   * 深链还原：rp 指向的历史场次存在则进入回放并跳到 rpt 游标时刻。
   * 返回 true=已进入回放（含选中场次），false=rp 缺失或没命中可回放场次未还原。
   */
  restoreReplayFromQuery: () => Promise<boolean>;
} {
  const eventsStore = useEventsStore();
  const router = useRouter();
  const route = useRoute();

  // 回放期间到达的实时事件数：进入回放时快照事件缓冲长度，退出时差值即错过量
  // （events store 全程缓冲不丢，退出回放不需要补拉请求）
  const replayMissedSnapshot = ref(0);
  watch(options.replayActive, active => {
    if (active) replayMissedSnapshot.value = eventsStore.events.length;
  });

  /** 回放期间已缓冲的实时事件数：回放中就看得见，不必等退出时才告知 */
  const bufferedCount = computed<number>(() =>
    options.replayActive.value
      ? Math.max(0, eventsStore.events.length - replayMissedSnapshot.value)
      : 0,
  );

  /** 回放态切换的读屏播报（界面另有整条着色，这里只把状态变化念出来） */
  const announcement = ref('');
  watch(options.replayActive, active => {
    announcement.value = active
      ? `进入回放：${options.sessionTitle(options.replaySession.value)}`
      : '已退出回放';
  });

  /**
   * 退出回放：确认后离开回放态，落到退出前所在的模式（从场次卡进回放与深链
   * 还原都会先选中场次，退出后落该场的回看视图）；有错过条数时如实说明它们在哪。
   */
  async function exitReplay(): Promise<void> {
    if (!options.replayActive.value) return;
    const missed = bufferedCount.value;
    const landsIn = options.sessionMode.value === 'replay' ? '这场直播的回看视图' : '实时流';
    const confirmed = await confirmAction(
      missed > 0
        ? `退出回放？将回到${landsIn}。回放期间到达的 ${missed} 条实时事件已缓存在后台，切回实时流后可见。`
        : `退出回放？将回到${landsIn}。`,
      '退出回放',
    );
    if (!confirmed) return;
    options.exitReplayState();
    if (missed > 0) {
      ElMessage.info(`已退出回放，缓冲中的 ${missed} 条实时事件在切回实时流后可见`);
    }
  }

  // 回放位置深链：回放场次或游标推进即回写（replace 不产生历史记录，缺值删键）；
  // 刷新页面按 query 还原：载归档后 jumpToTime 落回原游标位置
  watch([options.replaySession, options.replayCursorTsMs], () => {
    const sid = options.replaySession.value?.live_session_id;
    const ts = options.replayCursorTsMs.value;
    const query: Record<string, string> = {};
    for (const [key, value] of Object.entries(route.query)) {
      if (typeof value === 'string') query[key] = value;
    }
    if (sid != null) query[REPLAY_QUERY_SESSION] = String(sid);
    else delete query[REPLAY_QUERY_SESSION];
    if (ts != null) query[REPLAY_QUERY_CURSOR] = String(ts);
    else delete query[REPLAY_QUERY_CURSOR];
    void router.replace({ query });
  });

  /**
   * 深链还原：rp 指向的历史场次存在则选中该场次并进入回放，载归档完成后跳到
   * rpt 游标时刻。返回 true=已进入回放，false=rp 缺失或没命中可回放场次未还原
   * （调用方据此决定是否继续尝试回看深链）。
   */
  async function restoreReplayFromQuery(): Promise<boolean> {
    const sid = Number(route.query[REPLAY_QUERY_SESSION]);
    if (!Number.isFinite(sid) || sid <= 0) return false;
    const target = options.sessions.value.find(
      item => item.live_session_id === sid && !item.is_active,
    );
    if (!target) return false;
    // 游标时刻必须在 await 之前取：startReplay 载入归档期间，URL 回写钩子见游标
    // 时刻为空会把 rpt 从地址栏删掉，等 await 返回再读就读不到了
    const ts = Number(route.query[REPLAY_QUERY_CURSOR]);
    await options.startReplay(target);
    if (Number.isFinite(ts) && ts > 0) options.jumpToTime(ts);
    return true;
  }

  return { bufferedCount, announcement, exitReplay, restoreReplayFromQuery };
}
