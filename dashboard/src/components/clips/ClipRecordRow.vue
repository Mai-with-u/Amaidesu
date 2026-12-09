<script setup lang="ts">
/**
 * 一条本场记录行：时间 + 类型 + 文本（超长截断可展开）+ 悬停次操作。
 * 记录流主流、核对队列的段内素材、连发聚合的明细展开三处复用同一渲染。
 *
 * 主操作 = 点击整行跳转播放（恢复跟随）；次操作（建段/设起止）经事件抛给页面。
 * 文本展开是行内局部状态：行被销毁重建（换场/收起）时自然回到截断态。
 */
import { computed, ref } from 'vue';
import { formatRelClock } from '@/utils/clipsTime';
import { CLIP_RECORD_TYPE_LABELS, type ClipRecord } from '@/utils/clipRecords';
import type { ClipSegment } from '@/types/clips';

const props = defineProps<{
  record: ClipRecord;
  /** 命中的切片段（重叠段并列），用于归属提示与覆盖线样式 */
  coveredBy: ClipSegment[];
  /** 是否为播放头所在行（跟随高亮） */
  active: boolean;
  sessionStartMs: number;
}>();

const emit = defineEmits<{
  (e: 'seek', record: ClipRecord): void;
  (e: 'create-from-record', record: ClipRecord): void;
  (e: 'set-start', record: ClipRecord): void;
  (e: 'set-end', record: ClipRecord): void;
}>();

/** 文本超过这个字数按两行截断（行宽约 38 个中文字符 × 2 行）；展开钮就地出现 */
const TEXT_CLAMP_CHARS = 72;

const isClamped = computed(() => props.record.text.length > TEXT_CLAMP_CHARS);
const textExpanded = ref(false);

/** 归属提示（重叠段并列列出） */
const coveredTitle = computed(() => {
  if (props.coveredBy.length === 0) return '';
  const names = props.coveredBy.map(s => s.title || '未命名').join('、');
  return `属于切片段：${names}`;
});
</script>

<template>
  <div
    class="clip-record-row"
    :class="[
      `is-${record.type}`,
      {
        'is-active': active,
        'is-covered': coveredBy.length > 0,
      },
    ]"
    :title="coveredTitle"
    @click="emit('seek', record)"
  >
    <span class="clip-record-time">{{ formatRelClock(record.tsMs - sessionStartMs) }}</span>
    <span class="clip-record-type">{{ CLIP_RECORD_TYPE_LABELS[record.type] }}</span>
    <span class="clip-record-text" :class="{ 'is-clamped': isClamped && !textExpanded }">
      <span v-if="record.actor" class="clip-record-actor">{{ record.actor }}：</span>{{ record.text
      }}<span v-if="record.note" class="clip-record-note">（{{ record.note }}）</span>
    </span>
    <button
      v-if="isClamped"
      class="clip-record-expand"
      type="button"
      title="展开看全文"
      @click.stop="textExpanded = !textExpanded"
    >
      {{ textExpanded ? '收起' : '展开' }}
    </button>
    <span class="clip-record-actions" @click.stop>
      <button
        class="clip-record-action"
        type="button"
        title="以这条记录的时刻为起点建一段"
        @click="emit('create-from-record', record)"
      >
        建段
      </button>
      <button
        class="clip-record-action"
        type="button"
        title="把选中段的起点改到这条记录的时刻"
        @click="emit('set-start', record)"
      >
        设起点
      </button>
      <button
        class="clip-record-action"
        type="button"
        title="把选中段的终点改到这条记录的时刻"
        @click="emit('set-end', record)"
      >
        设终点
      </button>
    </span>
  </div>
</template>

<style scoped>
.clip-record-row {
  position: relative;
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

/* 段覆盖记录：左侧归属线 + 浅底（"这段在某段里"视觉） */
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

/* 超长文本按两行截断，点"展开"看全文 */
.clip-record-text.is-clamped {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.clip-record-expand {
  flex: none;
  border: none;
  background: transparent;
  padding: 0 2px;
  font-size: 11px;
  color: var(--el-color-primary);
  cursor: pointer;
}

.clip-record-actor {
  color: var(--el-text-color-secondary);
}

.clip-record-note {
  font-size: 11px;
  color: var(--el-text-color-placeholder);
}

/* 行尾次操作：悬浮层不占布局（占位会把窄栏的文本列压掉三分之一），
   悬停/聚焦时托底浮现（键盘可达性靠 focus-within 兜底） */
.clip-record-actions {
  position: absolute;
  right: 4px;
  top: 50%;
  transform: translateY(-50%);
  display: flex;
  gap: 2px;
  padding: 1px 4px;
  border-radius: 4px;
  background: var(--el-bg-color);
  box-shadow: 0 0 0 1px var(--el-border-color-lighter);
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
</style>
