<!--
  场次管理页左栏：清单头（计数 / 筛选片 / 月份导航）、按月分组的场次行、
  加载更多与空态。

  行的显示规则：有内容标题的行首行是状态点+标题（超长省略，悬停给全文）+
  用时，第二行是开播时刻和备注或概要（备注优先，来自备注时带"备注"小标）；
  没标题的行开播时刻自己当首行身份，第二行只有概要，都没有显示"没有概览"。
  判定与取舍来自 utils/sessionManager.ts 的纯映射，这里只做装配。月份导航按
  未筛选汇总的按日分布聚合，点击滚动到对应分组。
-->
<template>
  <aside class="session-list-panel" aria-label="场次清单">
    <header class="list-head">
      <div class="list-count-row">
        <span class="list-count mono">{{ total }} 场</span>
        <span class="grow" />
        <el-button v-if="selectedIds.length" size="small" link @click="emit('clearSelection')">
          取消选择
        </el-button>
      </div>
      <div class="list-chips">
        <button
          type="button"
          class="filter-chip"
          :class="[{ 'is-active': stateFilter === 'needs_attention' }, 'is-danger']"
          @click="chipClick('needs_attention')"
        >
          需处理 {{ loaded ? attentionTotal : '…' }}
        </button>
        <button
          type="button"
          class="filter-chip"
          :class="{ 'is-active': stateFilter === 'all' && kindFilter === 'all' }"
          @click="chipClick('all')"
        >
          全部 {{ loaded ? allTotal : '…' }}
        </button>
        <button
          type="button"
          class="filter-chip"
          :class="{ 'is-active': kindFilter === 'rehearsal' }"
          @click="chipClick('rehearsal')"
        >
          彩排 {{ loaded ? rehearsalCount : '…' }}
        </button>
      </div>
      <div v-if="months.length" class="month-nav" aria-label="按月份跳转">
        <span class="month-item">
          <button
            v-for="month in months"
            :key="month.key"
            type="button"
            class="month-link"
            @click="scrollToGroup(month.key)"
          >
            {{ month.label }} {{ month.count }}
          </button>
        </span>
      </div>
    </header>

    <!-- 批量条：勾选后出现 -->
    <div v-if="selectedIds.length" class="batch-bar">
      <span class="batch-count">已选 {{ selectedIds.length }} 场</span>
      <el-button size="small" @click="emit('batchSetKind', 'live')">批量改正式</el-button>
      <el-button size="small" @click="emit('batchSetKind', 'rehearsal')">批量改彩排</el-button>
      <el-button size="small" @click="emit('batchExport')">导出数据包</el-button>
      <el-button size="small" type="danger" plain @click="emit('batchDelete')">批量删除</el-button>
    </div>

    <div v-if="loading && !items.length" class="list-loading">
      <el-skeleton :rows="5" animated />
    </div>
    <div v-else-if="!items.length" class="list-empty">
      {{
        allTotal === 0
          ? '还没有场次。开播后这里会出现第一场。'
          : '没有匹配的场次——放宽筛选或清掉条件再试'
      }}
    </div>
    <div v-else class="list-scroll">
      <section
        v-for="group in groups"
        :id="`sm-group-${group.key}`"
        :key="group.key"
        class="month-group"
      >
        <h3 class="group-title">{{ group.label }} {{ group.items.length }} 场</h3>
        <ul class="session-rows" :class="{ 'is-selecting': selectedIds.length > 0 }">
          <li
            v-for="item in group.items"
            :key="item.live_session_id"
            class="session-row"
            :class="{
              'is-selected': item.live_session_id === selectedId,
              'has-check': selectedIds.includes(item.live_session_id),
            }"
            role="option"
            :aria-selected="item.live_session_id === selectedId"
            tabindex="0"
            @click="emit('select', item.live_session_id)"
            @keydown.enter.prevent="emit('select', item.live_session_id)"
            @keydown.space.prevent="emit('select', item.live_session_id)"
          >
            <el-checkbox
              class="row-check"
              :model-value="selectedIds.includes(item.live_session_id)"
              aria-label="勾选这场"
              @click.stop
              @change="emit('toggle', item.live_session_id)"
            />
            <div class="row-main">
              <!-- 有标题：标题当身份，时刻退到第二行；没标题：开播时刻自己当身份 -->
              <div class="row-line1">
                <span class="state-dot" :class="`tone-${stateTone(item)}`" aria-hidden="true" />
                <span v-if="item.title" class="row-title" :title="item.title ?? undefined">
                  {{ item.title }}
                </span>
                <span v-else class="row-when mono">{{ dateLine(item.started_at_ms) }}</span>
                <span class="row-duration mono">{{ durationLabel(item) }}</span>
              </div>
              <div class="row-line2">
                <template v-if="item.title">
                  <span class="row-when mono">{{ dateLine(item.started_at_ms) }}</span>
                  <span v-if="rowSummary(item).fromNotes" class="meta-chip">备注</span>
                </template>
                <span v-if="rowSummary(item).text" class="row-overview">
                  {{ rowSummary(item).text }}
                </span>
                <span v-else class="row-overview is-none">没有概览</span>
              </div>
            </div>
          </li>
        </ul>
      </section>
      <div v-if="hasMore" class="load-more">
        <el-button size="small" :loading="loading" @click="emit('loadMore')">加载更多</el-button>
      </div>
    </div>
  </aside>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import {
  SESSION_FILTER_ALL,
  WEEKDAY_NAMES_CN,
  sessionStateLabel,
  sessionSummary,
} from '@/utils/sessionManager';
import { formatElapsedMs } from '@/utils/format';
import type { LiveSessionItem, SessionKind } from '@/types';
import type { SessionStateFilter } from '@/types/session';

/** 月份导航的一项（由未筛选汇总的按日分布聚合而来） */
export interface SessionMonth {
  /** yyyy-MM */
  key: string;
  /** 短标签（10月） */
  label: string;
  count: number;
}

const props = defineProps<{
  items: LiveSessionItem[];
  /** 筛选后总数 */
  total: number;
  loading: boolean;
  hasMore: boolean;
  selectedId: number | null;
  selectedIds: number[];
  /** 首次取数是否已回来：没回来时筛选片的计数显示省略号，不先显示 0 */
  loaded: boolean;
  /** 需处理清单的数量（需处理片的计数） */
  attentionTotal: number;
  /** 未筛选的总场数（全部片的计数） */
  allTotal: number;
  /** 未筛选的彩排场数（彩排片的计数） */
  rehearsalCount: number;
  stateFilter: string;
  kindFilter: string;
  months: SessionMonth[];
  /** 自动整理重试上限（状态标签的"最多 M 次"） */
  maxSettleAttempts: number;
  /** 当前时刻（共享时钟，毫秒） */
  nowMs: number;
}>();

const emit = defineEmits<{
  select: [id: number];
  toggle: [id: number];
  loadMore: [];
  clearSelection: [];
  /** 点筛选片：needs_attention / 全部（清空） */
  setStateFilter: [value: SessionStateFilter | typeof SESSION_FILTER_ALL];
  setKindFilter: [value: SessionKind | typeof SESSION_FILTER_ALL];
  batchSetKind: [kind: SessionKind];
  batchExport: [];
  batchDelete: [];
}>();

/** 点筛选片：再次点已选中的片即取消该筛选（回到全部） */
function chipClick(kind: 'needs_attention' | 'all' | 'rehearsal'): void {
  if (kind === 'all') {
    emit('setStateFilter', 'all');
    emit('setKindFilter', 'all');
    return;
  }
  if (kind === 'rehearsal') {
    emit('setKindFilter', props.kindFilter === 'rehearsal' ? 'all' : 'rehearsal');
    emit('setStateFilter', 'all');
    return;
  }
  emit('setStateFilter', props.stateFilter === 'needs_attention' ? 'all' : 'needs_attention');
}

// -------------------- 按开播月分组 --------------------

const groups = computed<{ key: string; label: string; items: LiveSessionItem[] }[]>(() => {
  const byMonth = new Map<string, LiveSessionItem[]>();
  for (const item of props.items) {
    const at = new Date(item.started_at_ms);
    const key = `${at.getFullYear()}-${String(at.getMonth() + 1).padStart(2, '0')}`;
    const bucket = byMonth.get(key);
    if (bucket) bucket.push(item);
    else byMonth.set(key, [item]);
  }
  return [...byMonth.entries()].map(([key, monthItems]) => ({
    key,
    label: `${key.slice(0, 4)} 年 ${Number(key.slice(5))} 月`,
    items: monthItems,
  }));
});

/** 月份导航点击 → 滚动到对应分组（组锚点由本组件自己渲染） */
function scrollToGroup(key: string): void {
  document
    .getElementById(`sm-group-${key}`)
    ?.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

// -------------------- 行的显示 --------------------

/**
 * 行的显示口径（内容标题判定、备注或概要的取舍）来自 utils/sessionManager.ts
 * 的纯映射，这里按场缓存，模板里同一行不重复计算。
 */
const summaryById = computed(
  () => new Map(props.items.map(item => [item.live_session_id, sessionSummary(item)])),
);

/** 当前行的备注或概要展示值（清单数据来源就是 props.items，必有缓存） */
function rowSummary(item: LiveSessionItem) {
  return summaryById.value.get(item.live_session_id)!;
}

/** MM-DD 周X HH:mm（列表行的日期身份，等宽字体） */
function dateLine(ms: number): string {
  const at = new Date(ms);
  const pad = (n: number): string => String(n).padStart(2, '0');
  return `${pad(at.getMonth() + 1)}-${pad(at.getDate())} ${WEEKDAY_NAMES_CN[at.getDay()] ?? ''} ${pad(at.getHours())}:${pad(at.getMinutes())}`;
}

/** 列表行用时：固定带小时位（0:57:09 与 1:22:05 形状一致，不会把分钟误读成小时） */
function durationLabel(item: LiveSessionItem): string {
  if (item.is_active) {
    return formatElapsedMs(props.nowMs - item.started_at_ms, { alwaysHours: true });
  }
  if (item.ended_at_ms == null) return '—';
  return formatElapsedMs(item.ended_at_ms - item.started_at_ms, { alwaysHours: true });
}

function stateTone(item: LiveSessionItem): string {
  return sessionStateLabel(item.state, item.settle_attempts, props.maxSettleAttempts).tone;
}
</script>

<style scoped>
.session-list-panel {
  display: flex;
  flex-direction: column;
  min-height: 0;
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
  background: var(--bg-card);
  overflow: hidden;
}

.list-head {
  padding: 10px 12px 8px;
  border-bottom: 1px solid var(--border-color-light);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.list-count-row {
  display: flex;
  align-items: baseline;
}

.list-count {
  font-size: 13px;
  font-weight: 650;
  color: var(--text-primary);
}

.grow {
  flex: 1;
}

.list-chips {
  display: flex;
  gap: 6px;
}

.filter-chip {
  padding: 2px 10px;
  border: 1px solid var(--border-color);
  border-radius: 999px;
  background: var(--bg-card);
  font-size: 12px;
  color: var(--text-secondary);
  cursor: pointer;
}

.filter-chip:hover {
  border-color: var(--color-primary);
  color: var(--color-primary);
}

.filter-chip.is-active {
  border-color: var(--color-primary);
  background: var(--bg-active);
  color: var(--color-primary);
  font-weight: 600;
}

.filter-chip.is-danger.is-active {
  border-color: var(--color-danger);
  background: var(--color-danger-bg);
  color: var(--color-danger);
}

.month-nav {
  font-size: 12px;
  color: var(--text-secondary);
}

.month-link {
  border: none;
  background: none;
  padding: 0 6px 0 0;
  font-size: 12px;
  color: var(--text-secondary);
  cursor: pointer;
}

.month-link:hover {
  color: var(--color-primary);
}

/* 批量条 */
.batch-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border-color-light);
  background: var(--bg-active);
}

.batch-count {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}

/* 清单体：随内容自然增长，超出在面板内滚动 */
.list-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
}

.list-loading,
.list-empty {
  padding: 32px 16px;
  text-align: center;
  font-size: 12px;
  color: var(--text-placeholder);
}

.month-group {
  padding: 6px 0 2px;
}

.group-title {
  margin: 0;
  padding: 2px 12px 4px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}

.session-rows {
  margin: 0;
  padding: 0;
  list-style: none;
}

/* 行高 52-56px：第一行身份、第二行概要，紧凑可扫 */
.session-row {
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 6px 10px 6px 4px;
  min-height: 52px;
  cursor: pointer;
  border-left: 3px solid transparent;
}

.session-row:hover {
  background: var(--bg-hover);
}

.session-row.is-selected {
  background: var(--bg-active);
  border-left-color: var(--color-primary);
}

/* 勾选框默认藏起（占位不塌）：行悬停/键盘聚焦、该行已勾选、或清单处于
   多选态（任一行被勾选）时显示 */
.row-check {
  flex-shrink: 0;
  height: auto;
  opacity: 0;
}

.session-row:hover .row-check,
.session-row:focus-within .row-check,
.session-row.has-check .row-check,
.session-rows.is-selecting .row-check {
  opacity: 1;
}

.row-main {
  flex: 1;
  min-width: 0;
}

.row-line1 {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.row-title {
  flex: 1;
  min-width: 0;
  font-size: 13px;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.row-when {
  font-size: 12px;
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  /* 开播时刻不被挤掉：当标题位时标题的长内容靠行宽裁剪，
     时刻是列表里的定位信息，裁掉就读不到了 */
  flex-shrink: 0;
}

.row-duration {
  flex-shrink: 0;
  margin-left: auto;
  font-size: 11px;
  color: var(--text-secondary);
}

.row-line2 {
  margin-top: 2px;
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

/* "备注"小标：与详情头部的 meta-chip 同款，标出这一行摘要来自人写的备注 */
.meta-chip {
  flex-shrink: 0;
  padding: 1px 8px;
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-sm);
  background: var(--bg-hover);
  font-size: 12px;
  color: var(--text-secondary);
}

/* 摘要是行的正文：单行省略（行高预算给了标题与时刻）；没有概览给占位色 */
.row-overview {
  min-width: 0;
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-secondary);
}

.row-overview.is-none {
  color: var(--text-placeholder);
}

/* 状态点：颜色语义在 utils 的 tone 映射里，红=要动手 / 琥珀=系统在办 / 蓝=进行中 */
.state-dot {
  flex-shrink: 0;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--border-color);
}

.state-dot.tone-danger {
  background: var(--color-danger);
}

.state-dot.tone-warning {
  background: var(--color-warning);
}

.state-dot.tone-primary {
  background: var(--color-primary);
}

.load-more {
  display: flex;
  justify-content: center;
  padding: 10px 0 14px;
}
</style>
