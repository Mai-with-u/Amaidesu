<template>
  <section class="table-card">
    <div class="section-head">
      <h2>下播签入留档</h2>
      <span class="count-hint"
        >签入成功时留档的实际推送内容（共 {{ checkinsTotal }} 场，只覆盖留档上线之后的场次）</span
      >
    </div>
    <p v-if="loadError" class="error-line">{{ loadError }}</p>
    <ul v-else-if="checkins.length" class="checkin-list">
      <li v-for="item in checkins" :key="`${item.live_session_id}-${item.checkout_id}`">
        <button
          type="button"
          class="checkin-toggle"
          :aria-expanded="expandedSid === item.live_session_id"
          @click="toggleSession(item.live_session_id)"
        >
          <span class="checkin-title">{{ item.title || `场次 ${item.live_session_id}` }}</span>
          <el-tag v-if="item.discarded" size="small" type="info" effect="plain">丢弃场标记</el-tag>
          <span class="count-hint">
            签入于 {{ formatDateTime(item.sent_at_ms) }} · 档案行 {{ item.archive_line_count }} ·
            原件 {{ item.record_count }} · 承诺 {{ item.promise_count }} · 互动
            {{ item.interaction_count }} · 社交事实
            {{ item.social_fact_count }}
          </span>
          <span class="expand-indicator" aria-hidden="true">
            {{ expandedSid === item.live_session_id ? '收起' : '展开' }}
          </span>
        </button>
        <div v-if="expandedSid === item.live_session_id" class="checkin-detail">
          <p v-if="!detailFor(item.live_session_id)" class="empty-line">签入载荷读取中…</p>
          <template v-else-if="detailFor(item.live_session_id)?.found">
            <p v-if="overviewText(item.live_session_id)" class="entry-summary is-pre">
              {{ overviewText(item.live_session_id) }}
            </p>
            <div
              v-for="section in payloadSections(item.live_session_id)"
              :key="section.key"
              class="payload-section"
            >
              <h3 class="bucket-title">{{ section.title }}（{{ section.items.length }}）</h3>
              <ul class="entry-list">
                <li v-for="(entry, idx) in section.items" :key="`${section.key}-${idx}`">
                  <div v-if="entry.tag" class="entry-head">
                    <el-tag size="small" effect="plain">{{ entry.tag }}</el-tag>
                  </div>
                  <p class="entry-summary">{{ entry.text }}</p>
                  <blockquote v-if="entry.quote" class="entry-quote">{{ entry.quote }}</blockquote>
                </li>
              </ul>
            </div>
          </template>
          <p v-else class="empty-line">该场没有签入留档（可能早于留档功能上线）</p>
        </div>
      </li>
    </ul>
    <p v-else class="empty-line">还没有签入留档。留档从功能上线后的下一次下播签入开始记录。</p>
  </section>
</template>

<script setup lang="ts">
import { ref } from 'vue';
import type { MaigoContentState } from '@/composables/useMaigoContent';
import { formatDateTime } from '@/utils/format';

const props = defineProps<{ content: MaigoContentState }>();

const { loadError, checkins, checkinsTotal, checkinDetailBySid, loadCheckinDetail } = props.content;

/** 签入载荷各分区的渲染上限（每区最多展示 50 条，防大场拖慢页面） */
const SECTION_RENDER_CAP = 50;

const expandedSid = ref<number | null>(null);

type LooseRecord = Record<string, unknown>;

function detailFor(sid: number) {
  return checkinDetailBySid.value[sid] ?? null;
}

function toggleSession(sid: number): void {
  if (expandedSid.value === sid) {
    expandedSid.value = null;
    return;
  }
  expandedSid.value = sid;
  if (!checkinDetailBySid.value[sid]) {
    void loadCheckinDetail(sid);
  }
}

function payloadOf(sid: number): LooseRecord {
  const detail = detailFor(sid);
  const payload = detail?.payload;
  return typeof payload === 'object' && payload !== null ? (payload as LooseRecord) : {};
}

function asList(value: unknown): LooseRecord[] {
  if (!Array.isArray(value)) return [];
  return value.filter((v): v is LooseRecord => typeof v === 'object' && v !== null);
}

function asText(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function overviewText(sid: number): string {
  return asText(payloadOf(sid).overview);
}

interface SectionEntry {
  tag?: string;
  text: string;
  quote?: string;
}

interface PayloadSection {
  key: string;
  title: string;
  items: SectionEntry[];
}

/** 把签入载荷整理成固定分区（各分区截 RENDER_CAP 条）；字段缺失时逐键兜底 */
function payloadSections(sid: number): PayloadSection[] {
  const payload = payloadOf(sid);
  const cap = (entries: SectionEntry[]): SectionEntry[] => entries.slice(0, SECTION_RENDER_CAP);

  const archiveLines = asList(payload.archive_lines).map(item => ({
    tag: item.highlight ? '高亮' : undefined,
    text: asText(item.text) || asText(item.title) || '（无内容）',
    quote: asText(item.verbatim) || asText(item.quote),
  }));

  const records = asList(payload.archive_records).map(item => ({
    tag: asText(item.record_type),
    text: asText(item.content) || asText(item.title) || '（无内容）',
    quote: asText(item.verbatim),
  }));

  const promises = asList(payload.promises).map(item => ({
    tag: asText(item.status) || undefined,
    text: asText(item.content) || '（无内容）',
    quote: asText(item.verbatim),
  }));

  const interactions = asList(payload.interactions).map(item => ({
    tag: asText(item.kind) || undefined,
    text: `${asText(item.display_name) || '玩家'}：${asText(item.fact) || asText(item.summary) || '（无内容）'}`,
  }));

  const socialFacts = asList(payload.social_facts).map(item => ({
    tag: asText(item.kind) || undefined,
    text: asText(item.text) || asText(item.fact_text) || '（无内容）',
    quote: asText(item.quote),
  }));

  const sections: PayloadSection[] = [
    { key: 'lines', title: '档案行', items: cap(archiveLines) },
    { key: 'records', title: '原件记录', items: cap(records) },
    { key: 'promises', title: '承诺变更', items: cap(promises) },
    { key: 'interactions', title: '玩家互动', items: cap(interactions) },
    { key: 'facts', title: '社交事实', items: cap(socialFacts) },
  ];
  return sections.filter(section => section.items.length > 0);
}
</script>

<style scoped>
.checkin-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.checkin-toggle {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-sm);
  width: 100%;
  padding: var(--spacing-sm);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  background: var(--bg-card);
  cursor: pointer;
  text-align: left;
}

.checkin-toggle:hover {
  border-color: var(--color-primary);
}

.checkin-title {
  font-weight: 600;
}

.expand-indicator {
  margin-left: auto;
  color: var(--text-secondary);
}

.checkin-detail {
  margin-top: var(--spacing-sm);
  padding-left: var(--spacing-md);
}

.payload-section {
  margin-top: var(--spacing-md);
}

.bucket-title {
  margin: 0 0 var(--spacing-sm);
  font-size: var(--font-size-base);
}

.entry-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.entry-list > li {
  padding: var(--spacing-sm);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  background: var(--bg-card);
}

.entry-head {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-sm);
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

.entry-quote {
  margin: var(--spacing-xs) 0 0;
  padding: var(--spacing-xs) var(--spacing-sm);
  border-left: 3px solid var(--border-color);
  color: var(--text-secondary);
  white-space: pre-wrap;
  word-break: break-word;
}
</style>
