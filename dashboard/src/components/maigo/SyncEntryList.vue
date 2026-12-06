<template>
  <div class="sync-entries">
    <div v-if="loading" class="entry-skeleton">
      <el-skeleton :rows="6" animated />
    </div>
    <el-alert
      v-else-if="error"
      class="entry-error"
      type="error"
      :title="error"
      :closable="false"
      show-icon
    >
      <el-button type="primary" size="small" @click="emit('retry')">重试</el-button>
    </el-alert>
    <ul v-else-if="entries.length" class="entry-rows">
      <li v-for="entry in visibleEntries" :key="entry.key" class="entry-row">
        <span class="entry-kind" :class="`kind-${entry.kind}`">
          {{ kindLabel(entry.kind) }}
        </span>
        <span class="entry-time mono">{{ timeLabel(entry) }}</span>
        <span class="entry-main">
          <span class="entry-title" :class="{ 'is-missing': entry.missing }">{{
            entry.title
          }}</span>
          <span v-if="entry.body" class="entry-body">{{ entry.body }}</span>
        </span>
        <span v-if="entry.meta" class="entry-meta">{{ entry.meta }}</span>
      </li>
    </ul>
    <p v-else class="entry-empty">{{ emptyText }}</p>
    <p v-if="truncated" class="entry-more">
      共 {{ entries.length }} 条，已显示前 {{ visibleEntries.length }} 条
      <el-button link type="primary" size="small" @click="emit('expand')">显示全部</el-button>
    </p>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import { SYNC_ENTRY_LABELS } from '@/components/maigo/maigoEntries';
import type { SyncEntry, SyncEntryKind } from '@/types/maigoSync';
import { formatTimeHMS } from '@/utils/format';

/** 单次渲染的条目上限（超出的提示「显示全部」，避免一次渲染数百行） */
const RENDER_CAP = 120;

const props = withDefaults(
  defineProps<{
    entries: SyncEntry[];
    loading?: boolean;
    error?: string;
    emptyText?: string;
    /** 已展开（显示全部）时为真 */
    expanded?: boolean;
  }>(),
  { loading: false, error: '', emptyText: '这里还没有内容', expanded: false },
);

const emit = defineEmits<{ retry: []; expand: [] }>();

const visibleEntries = computed(() =>
  props.expanded ? props.entries : props.entries.slice(0, RENDER_CAP),
);
const truncated = computed(() => props.entries.length > visibleEntries.value.length);

function kindLabel(kind: SyncEntryKind): string {
  return SYNC_ENTRY_LABELS[kind] ?? kind;
}

/**
 * 时间列只显示时刻。
 *
 * 同一场次内多条内容的时间往往只差几秒，写全日期占掉一整列宽度却读不出
 * 新信息；日期由所在场次（标题与页头）承担。入库时刻类的内容
 * （occurredAtMeaningful=false）不显示时间——同批入库时刻相同，显示是误导。
 */
function timeLabel(entry: SyncEntry): string {
  if (!entry.occurredAtMs || entry.occurredAtMeaningful === false) return '';
  return formatTimeHMS(entry.occurredAtMs);
}
</script>

<style scoped>
.sync-entries {
  min-width: 0;
}

.entry-rows {
  list-style: none;
  margin: 0;
  padding: 0;
}

.entry-row {
  display: grid;
  grid-template-columns: 72px 64px minmax(0, 1fr) auto;
  align-items: baseline;
  gap: var(--spacing-sm);
  padding: 5px 0;
  border-bottom: 1px dashed var(--border-color-light);
  font-size: var(--text-sm);
}

.entry-row:last-child {
  border-bottom: none;
}

.entry-row:hover {
  background: var(--bg-hover);
}

.entry-kind {
  font-size: var(--text-2xs);
  font-weight: 600;
  padding: 2px 6px;
  border-radius: var(--radius-sm);
  text-align: center;
  white-space: nowrap;
  background: var(--bg-hover);
  color: var(--text-secondary);
}

.entry-kind.kind-milestone {
  background: var(--color-primary-bg);
  color: var(--color-primary);
}
.entry-kind.kind-promise {
  background: var(--color-warning-bg);
  color: var(--color-warning);
}
.entry-kind.kind-archive_line {
  background: var(--color-live-bg);
  color: var(--color-live);
}
.entry-kind.kind-speech {
  background: var(--color-tool-bg);
  color: var(--color-tool);
}
.entry-kind.kind-game_event {
  background: var(--color-game-bg);
  color: var(--color-game);
}
.entry-kind.kind-timeline {
  background: var(--bg-hover);
  color: var(--text-secondary);
}
.entry-kind.kind-interaction {
  background: var(--color-game-bg);
  color: var(--color-game);
}
.entry-kind.kind-social_fact {
  background: var(--color-agent-bg);
  color: var(--color-agent);
}
.entry-kind.kind-work_doc {
  background: var(--color-rundown-bg);
  color: var(--color-rundown);
}
.entry-kind.kind-creature {
  background: var(--color-tool-bg);
  color: var(--color-tool);
}
.entry-kind.kind-checkin {
  background: var(--color-primary-bg);
  color: var(--color-primary);
}
.entry-kind.kind-received_brief {
  background: var(--color-planner-bg);
  color: var(--color-planner);
}
.entry-kind.kind-received_signal {
  background: var(--color-warning-bg);
  color: var(--color-warning);
}
.entry-kind.kind-received_topic {
  background: var(--color-tool-bg);
  color: var(--color-tool);
}
.entry-kind.kind-received_board {
  background: var(--color-agent-bg);
  color: var(--color-agent);
}

.entry-time {
  color: var(--text-secondary);
  font-size: var(--text-xs);
  white-space: nowrap;
}

.entry-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.entry-title {
  color: var(--text-primary);
  line-height: 1.5;
  word-break: break-word;
}

.entry-title.is-missing {
  color: var(--text-placeholder);
  font-style: italic;
}

.entry-body {
  color: var(--text-secondary);
  line-height: 1.5;
  word-break: break-word;
  white-space: pre-wrap;
}

.entry-meta {
  color: var(--text-placeholder);
  font-size: var(--text-xs);
  white-space: nowrap;
  text-align: right;
}

.entry-empty,
.entry-more {
  margin: var(--spacing-xs) 0 0;
  font-size: var(--text-xs);
  color: var(--text-placeholder);
}

.entry-skeleton {
  padding: var(--spacing-sm) 0;
}
</style>
