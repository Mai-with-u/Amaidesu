<template>
  <div class="sessions-page">
    <!-- 页面头：这一页管"有哪些场、什么状态、要处置哪些" -->
    <header class="page-header">
      <div class="header-left">
        <h1 class="page-title">场次管理</h1>
        <p class="page-subtitle">找一场，或处理下播后没自动完成的事</p>
      </div>
      <div class="header-actions">
        <el-input
          v-model="list.query.value"
          class="search-input"
          placeholder="搜索概要、备注或标题"
          clearable
          aria-label="搜索概要、备注或标题"
        />
        <el-button class="refresh-button" :loading="list.loading.value" @click="refresh"
          >刷新</el-button
        >
      </div>
    </header>

    <!-- 需要你处理：置顶一条，没有需处理场次时不渲染（加载期由筛选片的"…"承担） -->
    <NeedsAttentionBar
      v-if="list.attentionItems.value.length"
      :items="list.attentionItems.value"
      :now-ms="nowTick"
      @resettle="item => detail.resettle(item)"
      @discard="item => detail.discardResidual(item)"
      @open-settle-report="goSettleReport"
    />

    <!-- 两栏：左列表右详情；窄屏（<1180px）选中后详情替换列表 -->
    <div class="sessions-columns" :class="{ 'is-narrow': isNarrow }">
      <div v-show="!isNarrow || detail.selectedId.value == null" class="col-list">
        <SessionDatePanel
          :daily-buckets="list.dailyBuckets.value"
          :summary="list.summary.value"
          :now-ms="nowTick"
          :selected-date="selectedDate"
          @pick-day="pickHeatmapDay"
        />
        <SessionListPanel
          class="list-panel"
          :items="list.items.value"
          :total="list.total.value"
          :loading="list.loading.value"
          :has-more="list.hasMore.value"
          :selected-id="detail.selectedId.value"
          :selected-ids="list.selectedIds.value"
          :loaded="initialLoaded"
          :attention-total="list.attentionTotal.value"
          :all-total="list.summary.value.count"
          :rehearsal-count="list.summary.value.kindCounts.rehearsal"
          :state-filter="list.stateFilter.value"
          :kind-filter="list.kindFilter.value"
          :months="months"
          :max-settle-attempts="list.maxSettleAttempts.value"
          :now-ms="nowTick"
          @select="id => detail.select(id)"
          @toggle="id => list.toggleSelection(id)"
          @load-more="() => list.loadMore()"
          @clear-selection="() => list.clearSelection()"
          @set-state-filter="value => (list.stateFilter.value = value)"
          @set-kind-filter="value => (list.kindFilter.value = value)"
          @batch-set-kind="kind => runBatch(detail.batchSetKind(list.selectedIds.value, kind))"
          @batch-export="downloadExport"
          @batch-delete="() => runBatch(detail.batchDelete(list.selectedIds.value))"
        />
      </div>
      <SessionDetailPanel
        v-show="!isNarrow || detail.selectedId.value != null"
        class="col-detail"
        :record="detail.record.value"
        :loading="detail.recordLoading.value"
        :missing="detail.recordMissing.value"
        :now-ms="nowTick"
        :show-back="isNarrow"
        :regenerating="detail.regenerating.value"
        @save-title="(item, title) => detail.saveTitle(item, title)"
        @save-notes="(item, notes) => detail.saveNotes(item, notes)"
        @regenerate-overview="item => detail.regenerateOverview(item)"
        @change-kind="item => detail.changeKind(item)"
        @remove="item => detail.removeSession(item)"
        @export="downloadExport"
        @back="backToList"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
/**
 * 场次管理页：左列表右详情 + 顶部"需要你处理"。
 *
 * 数据流与分工：清单侧（筛选 / 加载更多 / 多选 / 需处理清单 / 未筛选汇总）在
 * useSessionList，单场侧（深链选中 / 记录 / 各处置动作）在 useSessionDetail，
 * 显示口径在 utils/sessionManager——页面只做装配。"标记已审"不在这页（它是
 * 记忆账本审核动作的收尾）。
 *
 * keep-alive 生命周期语义：页面被 keep-alive 缓存；onActivated 时刷新清单与
 * 需处理清单（记录由路由参数 watch 驱动自会跟上）。窄屏监听 matchMedia，
 * 随页面激活常驻（页面隐藏时 matchMedia 事件不触发，无额外开销）。
 */
import { computed, onActivated, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import NeedsAttentionBar from '@/components/session-manager/NeedsAttentionBar.vue';
import SessionListPanel, {
  type SessionMonth,
} from '@/components/session-manager/SessionListPanel.vue';
import SessionDatePanel from '@/components/session-manager/SessionDatePanel.vue';
import SessionDetailPanel from '@/components/session-manager/SessionDetailPanel.vue';
import { useSessionList } from '@/composables/session-manager/useSessionList';
import { useSessionDetail } from '@/composables/session-manager/useSessionDetail';
import { useNowTick } from '@/composables/useNowTick';
import { formatDateYMD } from '@/utils/format';
import { dayStart } from '@/utils/sessionManager';

const route = useRoute();
const router = useRouter();
const nowTick = useNowTick();

const list = useSessionList();
const detail = useSessionDetail({
  onChanged: () => {
    void list.refreshAll();
  },
});

/** 窄屏（内容区放不下两栏）：详情替换列表，带"返回场次列表" */
const narrowQuery = window.matchMedia('(max-width: 1179px)');
const isNarrow = ref(narrowQuery.matches);
function onNarrowChange(event: MediaQueryListEvent): void {
  isNarrow.value = event.matches;
}
narrowQuery.addEventListener('change', onNarrowChange);
onBeforeUnmount(() => narrowQuery.removeEventListener('change', onNarrowChange));

// -------------------- 挂载与 keep-alive --------------------

const initialLoaded = ref(false);
/** 用户点过"返回场次列表"后不再自动选中第一行（否则回列表又被顶回详情） */
let userClearedSelection = false;

onMounted(() => {
  list.applyQueryFromUrl();
  void list.refreshAll().then(() => {
    initialLoaded.value = true;
  });
});

/** keep-alive 的页面首次挂载后紧跟着就会激活一次；那一次 onMounted 刚取过数，不重复请求 */
let skipNextActivated = true;
onActivated(() => {
  if (skipNextActivated) {
    skipNextActivated = false;
    return;
  }
  void refresh();
});

/** 手动刷新：清单、需处理清单、未筛选汇总与当前选中场次的记录一起重取 */
async function refresh(): Promise<void> {
  await Promise.all([list.refreshAll(), detail.reloadRecord()]);
}

/** 当前地址是否还在场次页（列表或单场详情）；离开本页的路由过渡期间为假 */
function isOnSessionsRoute(): boolean {
  return route.path === '/sessions' || route.path.startsWith('/sessions/');
}

/**
 * 进 /sessions 没有 id 时，清单取回后自动选中第一行。窄屏下不自动选：窄屏选中即
 * 显示详情，一进来就选中会让人直接落在某一场里、看不到清单；等窗口变宽再选。
 * 只在本页地址上生效：点"去复盘 / 去切片"等出口离开时，路由里的场次参数会先
 * 消失，这时若补选第一行会把导航改写回本页，人就被弹回来了。
 */
watch(
  [() => list.items.value, () => detail.selectedId.value, initialLoaded, isNarrow],
  () => {
    if (!isOnSessionsRoute()) return;
    if (!initialLoaded.value || userClearedSelection || isNarrow.value) return;
    if (detail.selectedId.value == null && list.items.value.length) {
      detail.select(list.items.value[0]!.live_session_id);
    }
  },
  { deep: false },
);

function backToList(): void {
  userClearedSelection = true;
  detail.select(null);
}

/** 批量处置收尾：动作本身汇报结果，这里只清掉勾选 */
function runBatch(action: Promise<void>): void {
  void action.then(() => list.clearSelection());
}

function goSettleReport(): void {
  void router.push({ path: '/memory', query: { tab: 'settle' } });
}

// -------------------- 月份导航（未筛选汇总聚合） --------------------

const months = computed<SessionMonth[]>(() => {
  const byMonth = new Map<string, number>();
  for (const day of list.dailyBuckets.value) {
    const key = day.date.slice(0, 7);
    byMonth.set(key, (byMonth.get(key) ?? 0) + day.count);
  }
  return [...byMonth.entries()]
    .sort((a, b) => (a[0] < b[0] ? 1 : -1))
    .map(([key, count]) => ({ key, label: `${Number(key.slice(5))}月`, count }));
});

// -------------------- 热力图点格子按那天筛 --------------------

/** 时刻 → 当天零点（本地时区），与筛选区间的自然日口径一致 */
function startOfDay(at: Date): number {
  return new Date(at.getFullYear(), at.getMonth(), at.getDate()).getTime();
}

/** 点格子 = 按那天的开播日期筛；已选中的同一天再点一次即取消 */
function pickHeatmapDay(date: string): void {
  const startOfDayMs = dayStart(date);
  const current = list.dateRange.value;
  const isPicked =
    current !== null &&
    current.length === 2 &&
    startOfDay(current[0]) === startOfDayMs &&
    startOfDay(current[1]) === startOfDayMs;
  list.dateRange.value = isPicked ? null : [new Date(startOfDayMs), new Date(startOfDayMs)];
}

/** 当天筛中的日期串（yyyy-MM-DD）；跨天区间或没有按天筛时为 null（日历不高亮） */
const selectedDate = computed<string | null>(() => {
  const current = list.dateRange.value;
  if (!current || current.length !== 2) return null;
  const from = startOfDay(current[0]);
  const to = startOfDay(current[1]);
  if (from !== to) return null;
  return formatDateYMD(from);
});

// -------------------- 导出 --------------------

/** 导出所选（勾选优先，否则当前选中那场）：地址由导出端点拼，浏览器接管下载 */
function downloadExport(): void {
  const url = detail.exportUrl(list.selectedIds.value);
  if (!url) return;
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.rel = 'noopener';
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
}
</script>

<style scoped>
.sessions-page {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.page-header {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: var(--spacing-md);
}

.page-title {
  margin: 0;
  font-size: 22px;
  font-weight: 650;
  color: var(--text-primary);
}

.page-subtitle {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--text-secondary);
}

.header-actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.search-input {
  width: 240px;
}

/* 两栏：左列表固定宽、右详情自适应；内容区不设 max-width */
.sessions-columns {
  display: grid;
  grid-template-columns: 330px minmax(0, 1fr);
  gap: var(--spacing-md);
  align-items: start;
}

/* 两栏占满视口剩余高度：扣掉壳的头尾留白、页头与间距（空态条不渲染；
   有需处理条时页面整体可滚，不挤压清单） */
.col-list {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  height: calc(100vh - 260px);
  min-height: 360px;
}

/* 清单吸收日期块之下的剩余高度，内部自己滚动 */
.list-panel {
  flex: 1;
  min-height: 0;
}

.col-detail {
  max-height: calc(100vh - 260px);
}

@media (max-width: 1179px) {
  .sessions-columns {
    grid-template-columns: minmax(0, 1fr);
  }

  .col-list {
    height: auto;
    max-height: none;
  }

  .col-detail {
    max-height: none;
  }
}
</style>
