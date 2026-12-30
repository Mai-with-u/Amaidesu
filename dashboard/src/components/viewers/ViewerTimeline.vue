<template>
  <div class="timeline">
    <div class="timeline-toolbar">
      <el-button
        size="small"
        :disabled="exhausted"
        :loading="loading"
        @click="emit('load-earlier')"
      >
        {{ exhausted ? '已到最早' : '加载更早' }}
      </el-button>
      <span class="timeline-hint">
        观众消息与主播回复按时间交织 · 现存记录 {{ items.length }} 条
        <template v-if="exhausted && totalMessageCount > viewerMessageCount">
          · 发言累计 {{ totalMessageCount }}（部分已随场次清理）
        </template>
      </span>
    </div>
    <div ref="scrollEl" class="timeline-scroll">
      <p v-if="items.length === 0 && !loading" class="empty-hint">该观众还没有可回看的消息</p>
      <!-- 主轴渲染序列：相邻消息的场次号变化处插一个场次组头，组头之后是气泡 -->
      <template v-for="entry in timelineEntries" :key="entry.key">
        <div v-if="entry.kind === 'session'" class="session-head">
          <span class="session-title">
            #{{ entry.sessionId }} ·
            {{ entry.session ? entry.session.title || '（无标题）' : '（无标题）' }}
          </span>
          <span v-if="entry.session" class="session-range">
            {{ formatTime(entry.session.first_ms) }} – {{ formatTime(entry.session.last_ms) }}
          </span>
        </div>
        <div
          v-else
          class="bubble-row"
          :class="entry.item.kind === 'reply' ? 'is-reply' : 'is-viewer'"
        >
          <div class="bubble">
            <div class="bubble-meta">
              <span class="bubble-actor">{{
                entry.item.kind === 'reply' ? '主播' : viewerName || '观众'
              }}</span>
              <span
                v-if="entry.item.message_type && entry.item.message_type !== 'danmaku'"
                class="type-tag"
                >{{ typeLabel(entry.item.message_type) }}</span
              >
              <span v-if="entry.item.simulated" class="sim-tag">模拟</span>
              <span class="bubble-time mono" :title="formatTime(entry.item.timestamp_ms)">
                {{ formatTime(entry.item.timestamp_ms) }}
              </span>
            </div>
            <p class="bubble-text">{{ entry.item.content }}</p>
          </div>
        </div>
      </template>
    </div>
  </div>
</template>

<script lang="ts">
/** 时间线渲染序列的条目：场次组头或对话气泡（key 供 v-for 复用） */
type TimelineEntry =
  | { kind: 'session'; key: string; sessionId: number; session: ViewerSessionItem | null }
  | { kind: 'message'; key: string; item: ViewerDialogueItem };
</script>

<script setup lang="ts">
/**
 * 交往时间线（观众档案页）：对话气泡主轴 + 场次分组头。
 *
 * 数据由页面装配（对话游标批次 + sessions 全量清单），本组件只负责渲染序列：
 * 相邻消息的 live_session_id 变化处插一个场次组头（#场次号 · 标题 · 首末时间；
 * 场次清单里查不到的场次只标场次号），live_session_id 为 null 的消息不插组头、
 * 也不打断相邻同场消息的归组（主播回复行常无场次号）。"加载更早"经事件上抛，
 * 滚动容器归本组件持有，页面经 scrollToBottom() 定位到最新消息。
 */
import { computed, ref } from 'vue';
import type { ViewerDialogueItem, ViewerSessionItem } from '@/types';

const props = defineProps<{
  /** 对话批次（时间正序，含主播回复与模拟标记） */
  items: ViewerDialogueItem[];
  /** 参与过的场次清单（组头的标题与时间范围来源） */
  sessions: ViewerSessionItem[];
  /** 观众昵称（气泡角色名；未留名回退"观众"） */
  viewerName: string;
  /** 对话批次请求进行中 */
  loading: boolean;
  /** 对话游标已翻尽 */
  exhausted: boolean;
  /** 已加载批次中的观众消息行数（主播回复不计，"发言累计"对比用） */
  viewerMessageCount: number;
  /** 发言历史累计（viewers 表计数，与现存记录对比提示清理差异） */
  totalMessageCount: number;
}>();

const emit = defineEmits<{ 'load-earlier': [] }>();

const scrollEl = ref<HTMLElement | null>(null);

/** 拉新批次后把滚动容器定位到底部（最新消息）；挂载与切回页面由页面调用 */
function scrollToBottom(): void {
  if (scrollEl.value) scrollEl.value.scrollTop = scrollEl.value.scrollHeight;
}

defineExpose({ scrollToBottom });

/** 场次清单转查表：组头的标题与首末时间范围来源 */
const sessionById = computed(
  () => new Map(props.sessions.map(session => [session.live_session_id, session])),
);

/** 渲染序列：场次号变化处插组头；null 场次号不打断上一场的归组 */
const timelineEntries = computed<TimelineEntry[]>(() => {
  const entries: TimelineEntry[] = [];
  let lastSessionId: number | null = null;
  for (const item of props.items) {
    const sessionId = item.live_session_id;
    if (sessionId !== null && sessionId !== lastSessionId) {
      lastSessionId = sessionId;
      entries.push({
        kind: 'session',
        key: `s-${sessionId}`,
        sessionId,
        session: sessionById.value.get(sessionId) ?? null,
      });
    }
    entries.push({ kind: 'message', key: `m-${item.id}`, item });
  }
  return entries;
});

const TYPE_LABELS: Record<string, string> = {
  guard: '上舰',
  enter: '进房',
};

function typeLabel(messageType: string): string {
  return TYPE_LABELS[messageType] ?? messageType;
}

// 与页面（ViewerDetail）同一显示口径：月/日 时:分
function formatTime(ms: number): string {
  return new Date(ms).toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}
</script>

<style scoped>
.timeline {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.timeline-toolbar {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.timeline-hint {
  font-size: 11px;
  color: var(--text-placeholder);
}

.timeline-scroll {
  height: 480px;
  overflow-y: auto;
  padding: var(--spacing-sm);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  background: var(--bg-hover);
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}
.timeline-scroll::-webkit-scrollbar {
  width: 6px;
}
.timeline-scroll::-webkit-scrollbar-thumb {
  background: var(--border-color-dark);
  border-radius: 3px;
}

/* 场次组头：小号加粗 + 占位灰，比照名册组头的克制风格 */
.session-head {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-sm);
  padding-top: 2px;
}

.session-title {
  font-size: var(--text-xs);
  font-weight: 700;
  color: var(--text-placeholder);
}

.session-range {
  font-size: 11px;
  color: var(--text-placeholder);
}

.bubble-row {
  display: flex;
}
.bubble-row.is-viewer {
  justify-content: flex-start;
}
.bubble-row.is-reply {
  justify-content: flex-end;
}

.bubble {
  max-width: 72%;
  padding: 8px 12px;
  border-radius: var(--radius-md);
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
}
.is-reply .bubble {
  border-left: 3px solid var(--color-agent);
  background: var(--color-agent-bg);
}

.bubble-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 4px;
}

.bubble-actor {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
}

.is-reply .bubble-actor {
  color: var(--color-agent);
}

.type-tag {
  padding: 0 6px;
  border-radius: var(--radius-sm);
  font-size: 11px;
  font-weight: 600;
  background: var(--bg-hover);
  color: var(--color-warning, #b88230);
  border: 1px solid var(--border-color-light);
}

.sim-tag {
  padding: 0 6px;
  border-radius: var(--radius-sm);
  font-size: 11px;
  color: var(--text-placeholder);
  border: 1px dashed var(--border-color-dark);
}

.bubble-time {
  font-size: 11px;
  color: var(--text-placeholder);
}

.bubble-text {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-primary);
  white-space: pre-wrap;
  word-break: break-word;
}

.empty-hint {
  padding: var(--spacing-lg);
  text-align: center;
  font-size: 13px;
  color: var(--text-placeholder);
  margin: 0;
}

@media (max-width: 860px) {
  .bubble {
    max-width: 88%;
  }
}
</style>
