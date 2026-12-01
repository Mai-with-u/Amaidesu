<template>
  <section class="table-card">
    <div class="section-head">
      <h2>从 Maigo 收到</h2>
      <div class="head-tools">
        <span class="count-hint">直播期收到并留档的内容（共 {{ receivedTotal }} 条）</span>
        <el-radio-group
          :model-value="receivedKind"
          size="small"
          aria-label="接收留档类型筛选"
          @update:model-value="onFilterChange"
        >
          <el-radio-button
            v-for="option in RECEIVED_KINDS"
            :key="option.value"
            :value="option.value"
          >
            {{ option.label }}
          </el-radio-button>
        </el-radio-group>
      </div>
    </div>
    <p v-if="loadError" class="error-line">{{ loadError }}</p>
    <ul v-else-if="received.length" class="received-list">
      <li v-for="(item, idx) in received" :key="`${item.received_at_ms}-${idx}`">
        <template v-if="item.kind === 'checkout_brief'">
          <div class="entry-head">
            <el-tag size="small" type="primary" effect="plain">开播简报</el-tag>
            <strong>{{ asText(item.title) || `场次 ${item.live_session_id}` }}</strong>
            <span class="count-hint">{{ formatDateTime(asNumber(item.received_at_ms)) }}</span>
            <span v-if="asNumber(item.person_count) > 0" class="count-hint">
              跨端熟人 {{ asNumber(item.person_count) }} 项
            </span>
          </div>
          <p v-if="asText(item.stable_brief)" class="entry-summary is-pre">
            {{ asText(item.stable_brief) }}
          </p>
          <p v-if="asText(item.live_context)" class="entry-summary">
            <span class="bucket-inline">实时动态：</span>{{ asText(item.live_context) }}
          </p>
          <p v-if="asText(item.save_brief)" class="entry-summary">
            <span class="bucket-inline">存档摘要：</span>{{ asText(item.save_brief) }}
          </p>
          <ul v-if="briefPromises(item).length" class="sub-list">
            <li
              v-for="(promise, pIdx) in briefPromises(item)"
              :key="`p-${pIdx}`"
              class="count-hint"
            >
              跨端约定：{{ asText(promise.content) }}
            </li>
          </ul>
          <ul v-if="briefTopics(item).length" class="sub-list">
            <li v-for="(topic, tIdx) in briefTopics(item)" :key="`t-${tIdx}`" class="count-hint">
              话头卡：{{ asText(topic.title)
              }}<template v-if="asText(topic.summary)"> — {{ asText(topic.summary) }}</template>
            </li>
          </ul>
        </template>
        <template v-else-if="item.kind === 'signal'">
          <div class="entry-head">
            <el-tag size="small" type="warning" effect="plain">跨端便条</el-tag>
            <strong>{{ asText(item.requester) || '副屏' }}</strong>
            <span class="count-hint">{{ formatDateTime(asNumber(item.received_at_ms)) }}</span>
            <span v-if="asText(item.status)" class="count-hint"
              >状态：{{ asText(item.status) }}</span
            >
          </div>
          <p class="entry-summary">{{ asText(item.content) }}</p>
          <p v-if="asText(item.reply_note)" class="entry-quote">
            回复：{{ asText(item.reply_note) }}
          </p>
        </template>
        <template v-else-if="item.kind === 'topic_used'">
          <div class="entry-head">
            <el-tag size="small" type="success" effect="plain">话头选用</el-tag>
            <strong>{{ asText(item.title) || `话头 #${asNumber(item.seed_id)}` }}</strong>
            <span class="count-hint">{{ formatDateTime(asNumber(item.received_at_ms)) }}</span>
          </div>
        </template>
        <template v-else>
          <div class="entry-head">
            <el-tag size="small" effect="plain">{{ item.kind || '未知类型' }}</el-tag>
            <span class="count-hint">{{ formatDateTime(asNumber(item.received_at_ms)) }}</span>
          </div>
        </template>
      </li>
    </ul>
    <p v-else class="empty-line">
      还没有接收留档。开播签出、跨端便条与话头选用从功能上线后开始记录。
    </p>
  </section>
</template>

<script setup lang="ts">
import type { MaigoContentState } from '@/composables/useMaigoContent';
import { MAIGO_RECEIVED_KINDS } from '@/composables/useMaigoContent';
import { formatDateTime } from '@/utils/format';

const props = defineProps<{ content: MaigoContentState }>();

const { loadError, received, receivedTotal, receivedKind, filterReceived } = props.content;

const RECEIVED_KINDS = MAIGO_RECEIVED_KINDS;

type LooseRecord = Record<string, unknown>;

function onFilterChange(value: string | number | boolean | undefined): void {
  void filterReceived(String(value ?? ''));
}

function asText(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function asNumber(value: unknown): number {
  return typeof value === 'number' ? value : 0;
}

function asRecordList(value: unknown): LooseRecord[] {
  if (!Array.isArray(value)) return [];
  return value.filter((v): v is LooseRecord => typeof v === 'object' && v !== null);
}

function briefPromises(item: LooseRecord): LooseRecord[] {
  return asRecordList(item.open_promises);
}

function briefTopics(item: LooseRecord): LooseRecord[] {
  return asRecordList(item.topic_cards);
}
</script>

<style scoped>
.head-tools {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.received-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.received-list > li {
  padding: var(--spacing-sm);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  background: var(--bg-card);
}

.entry-head {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-sm);
  flex-wrap: wrap;
}

.entry-summary {
  margin: var(--spacing-xs) 0 0;
  white-space: pre-wrap;
  word-break: break-word;
}

.entry-summary.is-pre {
  padding: var(--spacing-sm);
  border: 1px dashed var(--border-color);
  border-radius: var(--radius-md);
}

.bucket-inline {
  color: var(--text-secondary);
}

.entry-quote {
  margin: var(--spacing-xs) 0 0;
  padding: var(--spacing-xs) var(--spacing-sm);
  border-left: 3px solid var(--border-color);
  color: var(--text-secondary);
  word-break: break-word;
}

.sub-list {
  list-style: none;
  margin: var(--spacing-xs) 0 0;
  padding: 0 var(--spacing-sm);
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}
</style>
