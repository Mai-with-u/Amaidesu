<script setup lang="ts">
/**
 * 本场记录合并视图：记录流是底稿，切片段锚在流上（段头卡 + 归属记录）。
 *
 * 两种阅读模式共用一个面：
 * - 只看段（默认）：段按时间连排、组外记录折叠——核对工作队列，段头由父组件
 *   经 segment-head 插槽渲染（编辑与操作仍是页面职责）；
 * - 全部记录：完整底稿按时间平铺，段头锚在覆盖范围内的第一条记录位置，记录行
 *   带归属标记；类型过滤只在此模式生效。
 *
 * 播放联动：点击记录行 → 播放器跳到该时刻；播放中高亮当前时刻附近的记录并
 * 自动滚动（跟随），用户滚轮/触摸滚动即停跟随，"回到播放头"恢复。
 * 搜索走整场检索（不限已加载窗口），搜索态下只显示命中行。
 */
import { computed, nextTick, ref, watch } from 'vue';
import { formatRelClock } from '@/utils/clipsTime';
import {
  CLIP_RECORD_TYPE_LABELS,
  buildStreamRows,
  type ClipRecord,
  type ClipRecordTypeFilter,
  type ClipStreamRow,
} from '@/utils/clipRecords';
import type { ClipSegment } from '@/types/clips';

const props = defineProps<{
  records: ClipRecord[];
  /** 全量切片段（状态页签在组件内过滤） */
  segments: ClipSegment[];
  selectedSegmentId: number | null;
  /** 场次起点（相对时刻换算基准） */
  sessionStartMs: number;
  /** 当前播放位置（墙钟毫秒）；无预览时为 null */
  playheadMs: number | null;
  loading: boolean;
  loadingOlder: boolean;
  hasMoreOlder: boolean;
  /** 诊断天目录缺失：事件侧记录不全的降级提示 */
  eventsPruned: boolean;
  /** 整场搜索结果；null = 非搜索态 */
  searchResults: ClipRecord[] | null;
  searching: boolean;
}>();

const emit = defineEmits<{
  (e: 'seek', tsMs: number): void;
  (e: 'create-from-record', record: ClipRecord): void;
  (e: 'set-start', record: ClipRecord): void;
  (e: 'set-end', record: ClipRecord): void;
  (e: 'select-segment', segmentId: number): void;
  (e: 'search', keyword: string): void;
  (e: 'exit-search'): void;
  (e: 'load-older'): void;
}>();

// ---- 阅读模式与过滤 ----
type SegmentFilter = 'reviewable' | 'all' | 'done' | 'failed' | 'dismissed';
/** 打开场次默认聚焦待核对（核对是第一任务） */
const mode = ref<'segments' | 'all'>('segments');
const segmentFilter = ref<SegmentFilter>('reviewable');
const typeFilter = ref<ClipRecordTypeFilter>('all');

function isReviewable(segment: ClipSegment): boolean {
  return segment.status === 'suggested' || segment.status === 'confirmed';
}

/** 类型过滤选项：全部 + 七种记录类型（词表来自 CLIP_RECORD_TYPE_LABELS） */
const typeFilterOptions: Array<{ value: ClipRecordTypeFilter; label: string }> = [
  { value: 'all', label: '全部' },
  ...(Object.entries(CLIP_RECORD_TYPE_LABELS) as Array<[ClipRecordTypeFilter, string]>).map(
    ([value, label]) => ({ value, label }),
  ),
];

const reviewableCount = computed(() => props.segments.filter(isReviewable).length);
const doneCount = computed(() => props.segments.filter(s => s.status === 'done').length);
const failedCount = computed(() => props.segments.filter(s => s.status === 'failed').length);
const dismissedCount = computed(() => props.segments.filter(s => s.status === 'dismissed').length);

/** 状态过滤只在"只看段"模式生效；全部记录模式恒显全部段头 */
const filteredSegments = computed<ClipSegment[]>(() => {
  if (mode.value === 'all') return props.segments;
  switch (segmentFilter.value) {
    case 'reviewable':
      return props.segments.filter(isReviewable);
    case 'all':
      return props.segments;
    case 'done':
      return props.segments.filter(s => s.status === 'done');
    case 'failed':
      return props.segments.filter(s => s.status === 'failed');
    case 'dismissed':
      return props.segments.filter(s => s.status === 'dismissed');
    default:
      return props.segments;
  }
});

const streamRows = computed<ClipStreamRow[]>(() => {
  if (props.searchResults !== null) {
    // 搜索态只显示命中行（全场范围，不受已加载窗口限制）
    return props.searchResults.map(record => ({ kind: 'record', record, coveredBy: [] }));
  }
  return buildStreamRows({
    records: props.records,
    segments: filteredSegments.value,
    mode: mode.value,
    typeFilter: typeFilter.value,
  });
});

/** 搜索输入（组件内显示态；检索经父组件调端点） */
const searchInput = ref('');

function onSearch(): void {
  emit('search', searchInput.value);
}

function onExitSearch(): void {
  searchInput.value = '';
  emit('exit-search');
}

// ---- 播放跟随：高亮当前时刻附近的记录并滚动；用户滚动即停 ----
const followEnabled = ref(true);

const activeRecordId = computed<string | null>(() => {
  const playhead = props.playheadMs;
  if (playhead === null || props.searchResults !== null) return null;
  const list = props.records;
  for (let i = list.length - 1; i >= 0; i--) {
    if (list[i].tsMs <= playhead) return list[i].id;
  }
  return null;
});

const showBackToPlayhead = computed(
  () => !followEnabled.value && activeRecordId.value !== null && props.searchResults === null,
);

const recordEls = new Map<string, HTMLElement>();
const headEls = new Map<number, HTMLElement>();

function setRecordEl(id: string, el: unknown): void {
  if (el instanceof HTMLElement) recordEls.set(id, el);
  else recordEls.delete(id);
}

function setHeadEl(segmentId: number, el: unknown): void {
  if (el instanceof HTMLElement) headEls.set(segmentId, el);
  else headEls.delete(segmentId);
}

async function scrollRecordIntoView(): Promise<void> {
  await nextTick();
  const el = activeRecordId.value !== null ? recordEls.get(activeRecordId.value) : null;
  el?.scrollIntoView({ block: 'nearest' });
}

watch(activeRecordId, () => {
  if (followEnabled.value) void scrollRecordIntoView();
});

// 阅读模式/类型过滤切换后行集重建，跟随态下把播放头所在行带回来
watch([mode, typeFilter], () => {
  if (followEnabled.value && props.searchResults === null) void scrollRecordIntoView();
});

/** 选中段变化把段头滚进可视区（时间轴/键盘自动前进共用） */
watch(
  () => props.selectedSegmentId,
  segmentId => {
    if (segmentId === null) return;
    headEls.get(segmentId)?.scrollIntoView({ block: 'nearest' });
  },
);

function onRecordClick(record: ClipRecord): void {
  followEnabled.value = true;
  emit('seek', record.tsMs);
}

function backToPlayhead(): void {
  followEnabled.value = true;
  void scrollRecordIntoView();
}

/** 记录行归属提示（重叠段并列列出） */
function coveredTitle(coveredBy: ClipSegment[]): string {
  if (coveredBy.length === 0) return '';
  const names = coveredBy.map(s => s.title || '未命名').join('、');
  return `属于切片段：${names}`;
}
</script>

<template>
  <div class="clip-stream">
    <h3 class="clip-section-title">
      本场记录<span class="clip-settings-hint">点击任意记录跳转播放 · 播放中自动跟随</span>
    </h3>
    <div class="clip-stream-toolbar" @click.stop>
      <el-radio-group v-model="mode" size="small">
        <el-radio-button value="segments">只看段</el-radio-button>
        <el-radio-button value="all">全部记录</el-radio-button>
      </el-radio-group>
      <el-input
        v-model="searchInput"
        size="small"
        class="clip-stream-search"
        placeholder="整场搜索：梗、台词、玩家名…"
        clearable
        aria-label="整场搜索本场记录"
        @keyup.enter="onSearch"
      >
        <template #append>
          <el-button :disabled="searchInput.trim() === ''" @click="onSearch">搜索</el-button>
        </template>
      </el-input>
    </div>
    <div v-if="mode === 'segments' && searchResults === null" class="clip-filter-row" @click.stop>
      <el-radio-group v-model="segmentFilter" size="small">
        <el-radio-button value="reviewable">待核对 {{ reviewableCount }}</el-radio-button>
        <el-radio-button value="all">全部 {{ segments.length }}</el-radio-button>
        <el-radio-button value="done">已出 {{ doneCount }}</el-radio-button>
        <el-radio-button v-if="failedCount" value="failed">失败 {{ failedCount }}</el-radio-button>
        <el-radio-button v-if="dismissedCount" value="dismissed">
          弃用 {{ dismissedCount }}
        </el-radio-button>
      </el-radio-group>
    </div>
    <div
      v-if="mode === 'all' && searchResults === null"
      class="clip-stream-type-filter"
      @click.stop
    >
      <el-check-tag
        v-for="option in typeFilterOptions"
        :key="option.value"
        :checked="typeFilter === option.value"
        @change="
          (checked: boolean) => {
            if (checked) typeFilter = option.value;
          }
        "
        >{{ option.label }}</el-check-tag
      >
    </div>

    <div
      v-loading="loading"
      class="clip-record-scroll"
      @wheel="followEnabled = false"
      @touchmove="followEnabled = false"
    >
      <div v-if="searchResults !== null" class="clip-stream-searchbar">
        搜索命中 {{ searchResults.length }} 条（整场范围）
        <el-button size="small" text type="primary" @click="onExitSearch">退出搜索</el-button>
      </div>
      <button
        v-else-if="hasMoreOlder"
        class="clip-load-older"
        type="button"
        :disabled="loadingOlder"
        @click="emit('load-older')"
      >
        {{ loadingOlder ? '加载中…' : '加载更早的记录' }}
      </button>
      <div v-if="searching" class="clip-stream-empty">搜索中…</div>
      <template v-else>
        <template
          v-for="row in streamRows"
          :key="row.kind === 'head' ? `seg-${row.segment.id}` : `rec-${row.record.id}`"
        >
          <div
            v-if="row.kind === 'head'"
            :ref="el => setHeadEl(row.segment.id, el)"
            class="clip-stream-head"
            :class="{ 'is-selected': row.segment.id === selectedSegmentId }"
          >
            <slot
              name="segment-head"
              :segment="row.segment"
              :selected="row.segment.id === selectedSegmentId"
            />
            <p v-if="row.members.length === 0" class="clip-stream-head-empty">
              这段范围内没有已加载的记录<template v-if="hasMoreOlder && searchResults === null"
                >；点上方「加载更早」补全更早的内容</template
              >
            </p>
          </div>
          <div
            v-else
            :ref="el => setRecordEl(row.record.id, el)"
            class="clip-record-row"
            :class="[
              `is-${row.record.type}`,
              {
                'is-active': row.record.id === activeRecordId,
                'is-covered': row.coveredBy.length > 0,
              },
            ]"
            :title="coveredTitle(row.coveredBy)"
            @click="onRecordClick(row.record)"
          >
            <span class="clip-record-time">{{
              formatRelClock(row.record.tsMs - sessionStartMs)
            }}</span>
            <span class="clip-record-type">{{ CLIP_RECORD_TYPE_LABELS[row.record.type] }}</span>
            <span class="clip-record-text">
              <span v-if="row.record.actor" class="clip-record-actor">{{ row.record.actor }}：</span
              >{{ row.record.text
              }}<span v-if="row.record.note" class="clip-record-note"
                >（{{ row.record.note }}）</span
              >
            </span>
            <span class="clip-record-actions" @click.stop>
              <button
                class="clip-record-action"
                type="button"
                title="以这条记录的时刻为起点建一段"
                @click="emit('create-from-record', row.record)"
              >
                建段
              </button>
              <button
                class="clip-record-action"
                type="button"
                title="把选中段的起点改到这条记录的时刻"
                @click="emit('set-start', row.record)"
              >
                设起点
              </button>
              <button
                class="clip-record-action"
                type="button"
                title="把选中段的终点改到这条记录的时刻"
                @click="emit('set-end', row.record)"
              >
                设终点
              </button>
            </span>
          </div>
        </template>
        <div v-if="searchResults !== null && searchResults.length === 0" class="clip-stream-empty">
          全场没有命中「{{ searchInput }}」的内容；换个关键词试试。
        </div>
        <div v-else-if="mode === 'segments' && segments.length === 0" class="clip-stream-empty">
          还没有切片段。点「AI 选段」让它读本场记录提议几段，或按住下方时间轴拖动框选，
          也可以切到「全部记录」从任意一句直接建段。
        </div>
        <div
          v-else-if="mode === 'segments' && filteredSegments.length === 0"
          class="clip-stream-empty"
        >
          这个筛选下没有切片段。
        </div>
        <div
          v-else-if="mode === 'all' && records.length === 0 && searchResults === null"
          class="clip-stream-empty"
        >
          本场没有记录到聊天与事件数据（彩排场或采集器未启用时正常）。
        </div>
      </template>
    </div>
    <el-button
      v-if="showBackToPlayhead"
      class="clip-stream-back"
      size="small"
      type="primary"
      plain
      @click="backToPlayhead"
      >回到播放头</el-button
    >
    <p v-if="eventsPruned" class="clip-stream-pruned">
      部分诊断日志目录已被清理，事件侧记录不全（弹幕/台词等明细行不受影响）。
    </p>
  </div>
</template>

<style scoped>
.clip-stream {
  display: flex;
  flex-direction: column;
  min-height: 0;
  height: 100%;
}

.clip-stream-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
  flex-wrap: wrap;
}

.clip-stream-search {
  flex: 1;
  min-width: 140px;
}

.clip-filter-row {
  margin-bottom: 10px;
}

.clip-stream-type-filter {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 10px;
  margin-bottom: 10px;
}

.clip-record-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding-right: 4px;
  position: relative;
}

/* 窄屏（<1280）工作区单列堆叠后退出内滚：页面滚动统一交详情区外层
  （与段列表时代的塌陷修复同一纪律，防止溢出画到下方时间轴上） */
@media (max-width: 1279px) {
  .clip-record-scroll {
    overflow-y: visible;
  }
}

.clip-load-older {
  display: block;
  width: 100%;
  margin-bottom: 8px;
  padding: 5px 0;
  border: 1px dashed var(--el-border-color);
  border-radius: 5px;
  background: transparent;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  cursor: pointer;
}

.clip-load-older:hover:not(:disabled) {
  color: var(--el-color-primary);
  border-color: var(--el-color-primary-light-5);
}

.clip-load-older:disabled {
  cursor: default;
  opacity: 0.6;
}

/* 段头包装层：选中描边；段头卡本体样式在页面侧（插槽内容属父作用域） */
.clip-stream-head {
  border-radius: 6px;
  margin-bottom: 8px;
}

.clip-stream-head.is-selected :deep(.clip-segment-row),
.clip-stream-head :deep(.clip-segment-row.is-selected) {
  border-color: var(--el-color-primary-light-5);
  background: var(--el-color-primary-light-9);
}

.clip-stream-head-empty {
  margin: 6px 0 0;
  padding: 6px 10px;
  font-size: 12px;
  color: var(--el-text-color-placeholder);
}

.clip-record-row {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 3px 8px;
  border-radius: 4px;
  cursor: pointer;
  line-height: 1.5;
  font-size: 13px;
}

.clip-record-row:hover {
  background: var(--el-fill-color-light);
}

.clip-record-row.is-active {
  background: var(--el-color-primary-light-9);
  box-shadow: inset 2px 0 0 0 var(--el-color-primary);
}

/* 段覆盖记录：左侧归属线 + 浅底（全部记录模式的"这段在某段里"视觉） */
.clip-record-row.is-covered {
  box-shadow: inset 2px 0 0 0 var(--el-color-primary-light-5);
  background: var(--el-fill-color-lighter);
}

.clip-record-row.is-covered.is-active {
  box-shadow: inset 2px 0 0 0 var(--el-color-primary);
  background: var(--el-color-primary-light-9);
}

.clip-record-time {
  flex: none;
  width: 56px;
  font-size: 11px;
  color: var(--el-text-color-placeholder);
  font-variant-numeric: tabular-nums;
}

.clip-record-type {
  flex: none;
  font-size: 11px;
  color: var(--el-text-color-secondary);
}

/* 视觉权重按素材稀缺度：台词为主、弹幕弱化、付费与游戏事件强化 */
.clip-record-row.is-danmaku {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.clip-record-row.is-gift .clip-record-type,
.clip-record-row.is-super_chat .clip-record-type,
.clip-record-row.is-guard .clip-record-type {
  color: var(--el-color-warning);
}

.clip-record-row.is-game_event .clip-record-type,
.clip-record-row.is-game_chat .clip-record-type {
  color: var(--el-color-info);
}

.clip-record-row.is-speech .clip-record-type {
  color: var(--el-color-primary);
}

.clip-record-text {
  flex: 1;
  min-width: 0;
  overflow-wrap: anywhere;
}

.clip-record-actor {
  color: var(--el-text-color-secondary);
}

.clip-record-note {
  font-size: 11px;
  color: var(--el-text-color-placeholder);
}

/* 行尾次操作：悬停/聚焦才显（键盘可达性靠 focus-within 兜底） */
.clip-record-actions {
  flex: none;
  display: flex;
  gap: 2px;
  opacity: 0;
  transition: opacity 0.15s;
}

.clip-record-row:hover .clip-record-actions,
.clip-record-row:focus-within .clip-record-actions {
  opacity: 1;
}

.clip-record-action {
  border: none;
  background: transparent;
  padding: 1px 4px;
  font-size: 11px;
  color: var(--el-text-color-secondary);
  cursor: pointer;
  border-radius: 3px;
}

.clip-record-action:hover {
  color: var(--el-color-primary);
  background: var(--el-fill-color);
}

.clip-stream-empty {
  padding: 16px;
  font-size: 13px;
  line-height: 1.8;
  color: var(--el-text-color-secondary);
  border: 1px dashed var(--el-border-color-lighter);
  border-radius: 6px;
}

.clip-stream-searchbar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
  padding: 6px 10px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color-lighter);
  border-radius: 5px;
}

.clip-stream-back {
  margin-top: 8px;
  align-self: center;
}

.clip-stream-pruned {
  margin: 8px 0 0;
  font-size: 11px;
  color: var(--el-text-color-placeholder);
}
</style>
