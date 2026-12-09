<script setup lang="ts">
/**
 * 本场记录合并视图：按任务分两个专职视图共用一个面。
 *
 * - 核对队列（默认）：上下两区——上半是纯段卡队列（段卡连排、无素材行，核对
 *   队列一屏全见），下半是固定素材区：点段卡后该段素材固定显示在这里（不跟
 *   队列滚走），播放跟随的高亮也滚在这区。段头由父组件经 segment-head 插槽
 *   渲染（编辑与操作仍是页面职责）。
 * - 素材浏览：完整底稿按时间排布，段头退化成一行轻量分隔条（段名+时间范围，
 *   点击选中该段），连发同类记录（弹幕/游戏公屏/游戏事件）压成摘要行可展开
 *   明细，超长文本两行截断；类型多选过滤。
 *
 * 播放联动：点击记录行 → 播放器跳到该时刻；播放中高亮当前时刻附近的记录并
 * 自动滚动（跟随），用户滚轮/触摸滚动即停跟随，"回到播放头"恢复。搜索走整场
 * 检索（不限已加载窗口），搜索态下只显示命中行。
 */
import { computed, nextTick, ref, watch } from 'vue';
import { formatRelClock } from '@/utils/clipsTime';
import {
  CLIP_RECORD_TYPE_LABELS,
  buildStreamRows,
  type ClipRecord,
  type ClipRecordType,
  type ClipStreamRow,
} from '@/utils/clipRecords';
import type { ClipSegment } from '@/types/clips';
import ClipRecordRow from '@/components/clips/ClipRecordRow.vue';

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
/** 打开场次默认聚焦核对队列（核对是第一任务） */
const mode = ref<'segments' | 'all'>('segments');
const segmentFilter = ref<SegmentFilter>('reviewable');
/** 素材浏览的类型多选；空数组 = 全部 */
const typeFilters = ref<ClipRecordType[]>([]);

function isReviewable(segment: ClipSegment): boolean {
  return segment.status === 'suggested' || segment.status === 'confirmed';
}

/** 类型多选选项：七种记录类型（词表来自 CLIP_RECORD_TYPE_LABELS） */
const typeFilterOptions = Object.entries(CLIP_RECORD_TYPE_LABELS) as Array<
  [ClipRecordType, string]
>;

function toggleTypeFilter(type: ClipRecordType): void {
  const next = new Set(typeFilters.value);
  if (next.has(type)) next.delete(type);
  else next.add(type);
  typeFilters.value = [...next];
}

function clearTypeFilters(): void {
  typeFilters.value = [];
}

const reviewableCount = computed(() => props.segments.filter(isReviewable).length);
const doneCount = computed(() => props.segments.filter(s => s.status === 'done').length);
const failedCount = computed(() => props.segments.filter(s => s.status === 'failed').length);
const dismissedCount = computed(() => props.segments.filter(s => s.status === 'dismissed').length);

/** 状态过滤只在核对队列模式生效；素材浏览模式恒显全部段 */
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
  return buildStreamRows({
    records: props.records,
    segments: filteredSegments.value,
    mode: mode.value,
    typeFilters: typeFilters.value,
  });
});

/** 核对队列的段卡行（该模式下装配结果恒为段头行；守卫收窄给插槽喂准确类型） */
type ClipStreamHeadRow = Extract<ClipStreamRow, { kind: 'head' }>;
const queueRows = computed<ClipStreamHeadRow[]>(() =>
  streamRows.value.filter((row): row is ClipStreamHeadRow => row.kind === 'head'),
);

// ---- 核对队列的固定素材区：选中段的素材固定显示在面板下部 ----
const selectedSegment = computed<ClipSegment | null>(
  () => props.segments.find(s => s.id === props.selectedSegmentId) ?? null,
);

/** 固定素材区内容：选中段范围内的记录（核对队列不受类型过滤影响） */
const memberPanelRecords = computed<ClipRecord[]>(() => {
  const segment = selectedSegment.value;
  if (segment === null) return [];
  return props.records.filter(r => r.tsMs >= segment.start_ms && r.tsMs <= segment.end_ms);
});

// ---- 展开状态：素材浏览的连发明细 ----
const expandedBundleIds = ref<Set<string>>(new Set());

/** 记录 id → 所在束的首条 id（跟随滚动时把收起的束自动展开） */
const bundleKeyByRecordId = computed<Map<string, string>>(() => {
  const map = new Map<string, string>();
  for (const row of streamRows.value) {
    if (row.kind !== 'bundle') continue;
    for (const item of row.items) map.set(item.id, row.items[0].id);
  }
  return map;
});

function toggleBundle(bundleKey: string): void {
  const next = new Set(expandedBundleIds.value);
  if (next.has(bundleKey)) next.delete(bundleKey);
  else next.add(bundleKey);
  expandedBundleIds.value = next;
}

// 换场（段列表整体更换）后旧展开状态不再有意义，全部收起
watch(
  () => props.segments,
  () => {
    expandedBundleIds.value = new Set();
  },
);

// 选中段（含核对自动前进）把段头/分隔条滚进可视区
watch(
  () => props.selectedSegmentId,
  segmentId => {
    if (segmentId === null) return;
    headEls.get(segmentId)?.scrollIntoView({ block: 'nearest' });
  },
);

/** 记录行命中的段（束明细行的归属标记；主流行归属已在装配时算好） */
function coveredOf(record: ClipRecord): ClipSegment[] {
  return props.segments.filter(s => s.start_ms <= record.tsMs && record.tsMs <= s.end_ms);
}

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
  const id = activeRecordId.value;
  if (id === null) return;
  let el = recordEls.get(id) ?? null;
  // 目标行藏在收起的连发束里（素材浏览模式）：先展开那束再滚
  const bundleKey = bundleKeyByRecordId.value.get(id);
  if (el === null && bundleKey !== undefined && !expandedBundleIds.value.has(bundleKey)) {
    const next = new Set(expandedBundleIds.value);
    next.add(bundleKey);
    expandedBundleIds.value = next;
    await nextTick();
    el = recordEls.get(id) ?? null;
  }
  el?.scrollIntoView({ block: 'nearest' });
}

watch(activeRecordId, () => {
  if (followEnabled.value) void scrollRecordIntoView();
});

// 阅读模式/类型过滤切换后行集重建，跟随态下把播放头所在行带回来
watch([mode, typeFilters], () => {
  if (followEnabled.value && props.searchResults === null) void scrollRecordIntoView();
});

function onRecordClick(record: ClipRecord): void {
  followEnabled.value = true;
  emit('seek', record.tsMs);
}

function backToPlayhead(): void {
  followEnabled.value = true;
  void scrollRecordIntoView();
}

/** 连发摘要行的时刻范围与首条预览 */
function bundleLabel(items: ClipRecord[]): string {
  const first = items[0];
  const last = items[items.length - 1];
  const from = formatRelClock(first.tsMs - props.sessionStartMs);
  const to = formatRelClock(last.tsMs - props.sessionStartMs);
  const span = from === to ? from : `${from}~${to}`;
  const preview = first.text.length > 40 ? `${first.text.slice(0, 40)}…` : first.text;
  return `${span} · ${preview}`;
}

function segmentSpanLabel(segment: ClipSegment): string {
  return `${formatRelClock(segment.start_ms - props.sessionStartMs)}~${formatRelClock(
    segment.end_ms - props.sessionStartMs,
  )}`;
}
</script>

<template>
  <div class="clip-stream">
    <h3 class="clip-stream-title" title="点击任意记录跳转播放；播放中自动跟随滚动">本场记录</h3>
    <div class="clip-stream-toolbar" @click.stop>
      <el-radio-group v-model="mode" size="small">
        <el-radio-button value="segments">核对队列</el-radio-button>
        <el-radio-button value="all">素材浏览</el-radio-button>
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
      <el-check-tag :checked="typeFilters.length === 0" @change="clearTypeFilters"
        >全部</el-check-tag
      >
      <el-check-tag
        v-for="[value, label] in typeFilterOptions"
        :key="value"
        :checked="typeFilters.includes(value)"
        @change="() => toggleTypeFilter(value)"
        >{{ label }}</el-check-tag
      >
    </div>

    <!-- 搜索态：命中行替换整个面（全场范围，不受已加载窗口限制） -->
    <div
      v-if="searchResults !== null"
      v-loading="loading"
      class="clip-record-scroll"
      @wheel="followEnabled = false"
      @touchmove="followEnabled = false"
    >
      <div class="clip-stream-searchbar">
        搜索命中 {{ searchResults.length }} 条（整场范围）
        <el-button size="small" text type="primary" @click="onExitSearch">退出搜索</el-button>
      </div>
      <div v-if="searching" class="clip-stream-empty">搜索中…</div>
      <div v-else-if="searchResults.length === 0" class="clip-stream-empty">
        全场没有命中「{{ searchInput }}」的内容；换个关键词试试。
      </div>
      <template v-else>
        <div v-for="record in searchResults" :key="record.id" class="clip-record-slot">
          <ClipRecordRow
            :record="record"
            :covered-by="[]"
            :active="false"
            :session-start-ms="sessionStartMs"
            @seek="onRecordClick"
            @create-from-record="record => emit('create-from-record', record)"
            @set-start="record => emit('set-start', record)"
            @set-end="record => emit('set-end', record)"
          />
        </div>
      </template>
    </div>

    <!-- 核对队列：段队列在上，选中段的素材固定在下区（不跟队列滚走） -->
    <template v-else-if="mode === 'segments'">
      <div v-loading="loading" class="clip-queue-scroll">
        <div
          v-for="row in queueRows"
          :key="`seg-${row.segment.id}`"
          :ref="el => setHeadEl(row.segment.id, el)"
          class="clip-stream-head"
          :class="{ 'is-selected': row.segment.id === selectedSegmentId }"
        >
          <slot
            name="segment-head"
            :segment="row.segment"
            :selected="row.segment.id === selectedSegmentId"
          />
        </div>
        <div v-if="segments.length === 0" class="clip-stream-empty">
          还没有切片段。点「AI 选段」让它读本场记录提议几段，或按住下方时间轴拖动框选，
          也可以切到「素材浏览」从任意一句直接建段。
        </div>
        <div v-else-if="filteredSegments.length === 0" class="clip-stream-empty">
          这个筛选下没有切片段。
        </div>
      </div>
      <div class="clip-member-panel">
        <div class="clip-member-head" @click.stop>
          <template v-if="selectedSegment">
            <span class="clip-member-title">{{ selectedSegment.title || '未命名段' }}</span>
            <span class="clip-member-time">{{ segmentSpanLabel(selectedSegment) }}</span>
          </template>
          <span v-else class="clip-member-hint">点上方段卡，这段的素材固定显示在这里</span>
        </div>
        <div
          v-loading="loading || loadingOlder"
          class="clip-member-scroll"
          @wheel="followEnabled = false"
          @touchmove="followEnabled = false"
        >
          <template v-if="selectedSegment">
            <div v-if="memberPanelRecords.length === 0" class="clip-stream-empty clip-member-empty">
              这段范围在已加载窗口之外，自动补拉没翻到这么早；到「素材浏览」继续点「加载更早」
            </div>
            <template v-else>
              <div
                v-for="record in memberPanelRecords"
                :key="record.id"
                :ref="el => setRecordEl(record.id, el)"
              >
                <ClipRecordRow
                  :record="record"
                  :covered-by="[selectedSegment]"
                  :active="record.id === activeRecordId"
                  :session-start-ms="sessionStartMs"
                  @seek="onRecordClick"
                  @create-from-record="record => emit('create-from-record', record)"
                  @set-start="record => emit('set-start', record)"
                  @set-end="record => emit('set-end', record)"
                />
              </div>
            </template>
          </template>
          <div v-else class="clip-stream-empty clip-member-empty">
            选中段的素材会固定显示在这里，不跟着队列滚走。
          </div>
        </div>
      </div>
    </template>

    <!-- 素材浏览：分隔条 + 连发聚合 + 记录行的完整底稿 -->
    <div
      v-else
      v-loading="loading"
      class="clip-record-scroll"
      @wheel="followEnabled = false"
      @touchmove="followEnabled = false"
    >
      <button
        v-if="hasMoreOlder"
        class="clip-load-older"
        type="button"
        :disabled="loadingOlder"
        @click="emit('load-older')"
      >
        {{ loadingOlder ? '加载中…' : '加载更早的记录' }}
      </button>
      <div v-if="records.length === 0" class="clip-stream-empty">
        本场没有记录到聊天与事件数据（彩排场或采集器未启用时正常）。
      </div>
      <template v-else>
        <template
          v-for="row in streamRows"
          :key="
            row.kind === 'head'
              ? `seg-${row.segment.id}`
              : row.kind === 'bundle'
                ? `bundle-${row.items[0].id}`
                : `rec-${row.record.id}`
          "
        >
          <!-- 段的分隔条：轻量结构标记，点击选中该段（完整段卡在核对队列） -->
          <button
            v-if="row.kind === 'head'"
            :ref="el => setHeadEl(row.segment.id, el)"
            class="clip-stream-divider"
            :class="{ 'is-selected': row.segment.id === selectedSegmentId }"
            type="button"
            :title="`${row.segment.reason || row.segment.title || '未命名段'}（点击选中这段）`"
            @click.stop="emit('select-segment', row.segment.id)"
          >
            <span class="clip-divider-badge">段</span>
            <span class="clip-divider-name">{{ row.segment.title || '未命名段' }}</span>
            <span class="clip-divider-time">{{ segmentSpanLabel(row.segment) }}</span>
          </button>
          <!-- 连发摘要行：点开看明细 -->
          <template v-else-if="row.kind === 'bundle'">
            <button
              v-if="!expandedBundleIds.has(row.items[0].id)"
              class="clip-bundle-row"
              :class="`is-${row.type}`"
              type="button"
              @click="toggleBundle(row.items[0].id)"
            >
              <span class="clip-record-time">{{
                formatRelClock(row.items[0].tsMs - sessionStartMs)
              }}</span>
              <span class="clip-record-type">{{ CLIP_RECORD_TYPE_LABELS[row.type] }}</span>
              <span class="clip-bundle-text">
                <span class="clip-bundle-count">{{ row.items.length }} 条连发</span>
                {{ bundleLabel(row.items) }}
              </span>
              <span class="clip-bundle-toggle">▸ 展开</span>
            </button>
            <template v-else>
              <button
                class="clip-bundle-row is-open"
                :class="`is-${row.type}`"
                type="button"
                @click="toggleBundle(row.items[0].id)"
              >
                <span class="clip-record-time">{{
                  formatRelClock(row.items[0].tsMs - sessionStartMs)
                }}</span>
                <span class="clip-record-type">{{ CLIP_RECORD_TYPE_LABELS[row.type] }}</span>
                <span class="clip-bundle-text">
                  <span class="clip-bundle-count">{{ row.items.length }} 条连发</span>
                </span>
                <span class="clip-bundle-toggle">▾ 收起</span>
              </button>
              <div
                v-for="record in row.items"
                :key="record.id"
                :ref="el => setRecordEl(record.id, el)"
                class="clip-bundle-item"
              >
                <ClipRecordRow
                  :record="record"
                  :covered-by="coveredOf(record)"
                  :active="record.id === activeRecordId"
                  :session-start-ms="sessionStartMs"
                  @seek="onRecordClick"
                  @create-from-record="record => emit('create-from-record', record)"
                  @set-start="record => emit('set-start', record)"
                  @set-end="record => emit('set-end', record)"
                />
              </div>
            </template>
          </template>
          <div v-else :ref="el => setRecordEl(row.record.id, el)" class="clip-record-slot">
            <ClipRecordRow
              :record="row.record"
              :covered-by="row.coveredBy"
              :active="row.record.id === activeRecordId"
              :session-start-ms="sessionStartMs"
              @seek="onRecordClick"
              @create-from-record="record => emit('create-from-record', record)"
              @set-start="record => emit('set-start', record)"
              @set-end="record => emit('set-end', record)"
            />
          </div>
        </template>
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

/* 单行小标题：提示全文挪到悬停 title，窄栏不折行 */
.clip-stream-title {
  margin: 0 0 6px;
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-primary);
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

/* 核对队列上下两区：段队列吃剩余高度，素材区固定占面板下部 */
.clip-queue-scroll {
  flex: 1 1 55%;
  min-height: 0;
  overflow-y: auto;
  padding-right: 4px;
  position: relative;
}

.clip-member-panel {
  flex: 0 0 42%;
  min-height: 0;
  display: flex;
  flex-direction: column;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  background: var(--el-fill-color-lighter);
  margin-top: 8px;
}

.clip-member-head {
  flex: none;
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 6px 10px;
  border-bottom: 1px solid var(--el-border-color-lighter);
  min-width: 0;
}

.clip-member-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.clip-member-time {
  flex: none;
  font-size: 11px;
  color: var(--el-text-color-secondary);
  font-variant-numeric: tabular-nums;
}

.clip-member-hint {
  font-size: 12px;
  color: var(--el-text-color-placeholder);
}

.clip-member-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 4px 6px;
}

.clip-member-empty {
  margin: 8px;
}

/* 窄屏（<1280）工作区单列堆叠后退出内滚：页面滚动统一交详情区外层
  （与段列表时代的塌陷修复同一纪律，防止溢出画到下方时间轴上） */
@media (max-width: 1279px) {
  .clip-record-scroll,
  .clip-queue-scroll {
    overflow-y: visible;
    flex: none;
  }

  .clip-member-panel {
    flex: none;
  }

  .clip-member-scroll {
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

/* 素材浏览的分隔条：一行轻量结构标记，不是完整段卡 */
.clip-stream-divider {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  margin: 10px 0 4px;
  padding: 3px 8px;
  border: none;
  border-top: 1px solid var(--el-border-color-lighter);
  background: transparent;
  color: var(--el-text-color-secondary);
  font: inherit;
  font-size: 12px;
  text-align: left;
  cursor: pointer;
  border-radius: 4px;
}

.clip-stream-divider:hover {
  color: var(--el-text-color-primary);
  background: var(--el-fill-color-light);
}

.clip-stream-divider.is-selected {
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary);
}

.clip-divider-badge {
  flex: none;
  padding: 0 5px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 4px;
  font-size: 11px;
  line-height: 16px;
}

.clip-stream-divider.is-selected .clip-divider-badge {
  border-color: var(--el-color-primary-light-5);
}

.clip-divider-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--el-text-color-primary);
}

.clip-stream-divider.is-selected .clip-divider-name {
  color: var(--el-color-primary);
}

.clip-divider-time {
  flex: none;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}

.clip-record-slot {
  margin-bottom: 2px;
}

/* 连发摘要行：压缩弹幕/公屏/游戏事件的刷屏段 */
.clip-bundle-row {
  display: flex;
  align-items: baseline;
  gap: 8px;
  width: 100%;
  padding: 4px 8px;
  margin-bottom: 2px;
  border: 1px dashed var(--el-border-color-lighter);
  border-radius: 4px;
  background: var(--el-fill-color-lighter);
  color: var(--el-text-color-secondary);
  font-size: 12px;
  cursor: pointer;
  text-align: left;
}

.clip-bundle-row:hover {
  border-color: var(--el-color-primary-light-5);
  color: var(--el-text-color-primary);
}

.clip-bundle-row .clip-record-time {
  width: 56px;
}

.clip-bundle-count {
  margin-right: 6px;
  padding: 0 6px;
  border-radius: 8px;
  background: var(--el-color-info-light-9);
  color: var(--el-color-info);
  font-size: 11px;
}

.clip-bundle-text {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.clip-bundle-toggle {
  flex: none;
  font-size: 11px;
  color: var(--el-text-color-placeholder);
}

/* 展开后的明细：缩进挂在摘要行下 */
.clip-bundle-item {
  padding-left: 12px;
  border-left: 2px solid var(--el-border-color-lighter);
  margin-left: 4px;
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
