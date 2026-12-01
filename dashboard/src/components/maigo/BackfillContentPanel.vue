<template>
  <section class="table-card">
    <div class="section-head">
      <h2>历史回填明细</h2>
      <div class="head-tools">
        <span class="count-hint">已推给 Maigo 的内容，按回填断点枚举</span>
        <el-radio-group v-model="layer" size="small" aria-label="回填层切换">
          <el-radio-button value="L1">L1 主线（{{ l1Total }}）</el-radio-button>
          <el-radio-button value="L0">L0 原件（{{ l0Total }} 场）</el-radio-button>
          <el-radio-button value="L2">L2 图谱（{{ l2WorldTotal }} 世界）</el-radio-button>
        </el-radio-group>
      </div>
    </div>

    <!-- L1 主线：档案行 / 承诺 / 旧库实录 -->
    <template v-if="layer === 'L1'">
      <p v-if="loadError" class="error-line">{{ loadError }}</p>
      <ul v-else-if="l1Items.length" class="entry-list">
        <li
          v-for="item in l1Items"
          :key="item.idempotency_key"
          :class="{ 'is-missing': item.missing }"
        >
          <div class="entry-head">
            <el-tag
              size="small"
              :type="item.kind === 'promise_update' ? 'warning' : 'primary'"
              effect="plain"
            >
              {{ item.kind === 'promise_update' ? '承诺' : '里程碑' }}
            </el-tag>
            <el-tag v-if="item.highlight" size="small" type="danger" effect="plain">高亮</el-tag>
            <span v-if="item.live_session_id" class="count-hint"
              >场次 #{{ item.live_session_id }}</span
            >
            <span v-if="item.occurred_at_ms" class="count-hint">{{
              formatDateTime(item.occurred_at_ms)
            }}</span>
            <span v-if="item.promise_action" class="count-hint">
              状态：{{ promiseActionLabel(item.promise_action) }}
            </span>
          </div>
          <p class="entry-summary">{{ item.summary }}</p>
          <blockquote v-if="item.verbatim" class="entry-quote">{{ item.verbatim }}</blockquote>
        </li>
      </ul>
      <p v-else class="empty-line">断点里还没有已回填的 L1 事件</p>
    </template>

    <!-- L0 原件：场次卡展开看原件 -->
    <template v-else-if="layer === 'L0'">
      <p v-if="loadError" class="error-line">{{ loadError }}</p>
      <ul v-else-if="l0Sessions.length" class="session-list">
        <li v-for="session in l0Sessions" :key="session.id">
          <button
            type="button"
            class="session-toggle"
            :aria-expanded="expandedSid === session.id"
            @click="toggleSession(session.id)"
          >
            <span class="session-title">{{ session.title || `场次 ${session.id}` }}</span>
            <span class="count-hint">
              {{ session.started_at_ms ? formatDateTime(session.started_at_ms) : '' }}
              <template v-if="session.platform"> · {{ session.platform }}</template>
            </span>
            <span class="expand-indicator" aria-hidden="true">{{
              expandedSid === session.id ? '收起' : '展开'
            }}</span>
          </button>
          <div v-if="expandedSid === session.id" class="session-records">
            <p v-if="!recordsFor(session.id)" class="empty-line">原件明细读取中…</p>
            <template v-else>
              <p v-if="!recordsFor(session.id)!.length" class="empty-line">
                本场没有符合条件的原件记录
              </p>
              <ul v-else class="record-list">
                <li v-for="record in visibleRecords(session.id)" :key="record.idempotency_key">
                  <div class="entry-head">
                    <el-tag size="small" :type="recordTagType(record.record_type)" effect="plain">
                      {{ recordTypeLabel(record.record_type) }}
                    </el-tag>
                    <span v-if="record.occurred_at_ms" class="count-hint">
                      {{ formatTimeHMS(record.occurred_at_ms) }}
                    </span>
                  </div>
                  <p class="entry-summary">{{ record.content }}</p>
                </li>
              </ul>
              <p
                v-if="(recordsFor(session.id)?.length ?? 0) > RECORD_RENDER_CAP"
                class="count-hint"
              >
                仅显示前 {{ RECORD_RENDER_CAP }} 条，本场共 {{ recordsFor(session.id)!.length }} 条
              </p>
            </template>
          </div>
        </li>
      </ul>
      <p v-else class="empty-line">断点里还没有已回填的 L0 场次</p>
    </template>

    <!-- L2 图谱：互动 / 社交事实 / 世界记录 -->
    <template v-else>
      <p v-if="loadError" class="error-line">{{ loadError }}</p>
      <template v-else>
        <h3 class="bucket-title">玩家互动（{{ l2InteractionsTotal }}）</h3>
        <ul v-if="l2Interactions.length" class="entry-list">
          <li
            v-for="item in l2Interactions"
            :key="item.interaction_id"
            :class="{ 'is-missing': item.missing }"
          >
            <div class="entry-head">
              <el-tag size="small" effect="plain">{{ item.kind || '互动' }}</el-tag>
              <strong class="entry-actor">{{ item.player_name }}</strong>
              <span v-if="item.live_session_id" class="count-hint"
                >场次 #{{ item.live_session_id }}</span
              >
              <span v-if="item.occurred_at_ms" class="count-hint">{{
                formatDateTime(item.occurred_at_ms)
              }}</span>
            </div>
            <p class="entry-summary">{{ item.fact_text }}</p>
          </li>
        </ul>
        <p v-else class="empty-line">还没有已回填的玩家互动</p>

        <h3 class="bucket-title">社交事实（{{ l2SocialFactsTotal }}）</h3>
        <ul v-if="l2SocialFacts.length" class="entry-list">
          <li
            v-for="item in l2SocialFacts"
            :key="item.fact_id"
            :class="{ 'is-missing': item.missing }"
          >
            <div class="entry-head">
              <el-tag size="small" effect="plain">{{ item.kind || '事实' }}</el-tag>
              <strong class="entry-actor">{{ item.save_name || item.game }}</strong>
              <span v-if="item.status" class="count-hint">当前状态：{{ item.status }}</span>
              <span v-if="item.occurred_at_ms" class="count-hint"
                >{{ relativeAge(item.occurred_at_ms) }}更新</span
              >
            </div>
            <p class="entry-summary">{{ item.text }}</p>
            <blockquote v-if="item.quote" class="entry-quote">{{ item.quote }}</blockquote>
          </li>
        </ul>
        <p v-else class="empty-line">还没有已回填的社交事实</p>

        <h3 class="bucket-title">世界笔记与同伴（{{ l2WorldTotal }}）</h3>
        <ul v-if="l2World.length" class="entry-list">
          <li
            v-for="item in l2World"
            :key="item.idempotency_key"
            :class="{ 'is-missing': item.missing }"
          >
            <div class="entry-head">
              <el-tag
                size="small"
                :type="item.record_type === 'creature' ? 'success' : 'info'"
                effect="plain"
              >
                {{ item.record_type === 'creature' ? '同伴名册' : '世界笔记' }}
              </el-tag>
              <span v-if="item.occurred_at_ms" class="count-hint">{{
                formatDateTime(item.occurred_at_ms)
              }}</span>
            </div>
            <p class="entry-summary is-pre">{{ item.content }}</p>
          </li>
        </ul>
        <p v-else class="empty-line">还没有已回填的世界笔记与同伴名册</p>
      </template>
    </template>
  </section>
</template>

<script setup lang="ts">
import { ref } from 'vue';
import type { MaigoContentState } from '@/composables/useMaigoContent';
import { formatDateTime, formatTimeHMS, relativeAge } from '@/utils/format';

const props = defineProps<{ content: MaigoContentState }>();

// 组合式返回对象的属性全是 ref/函数：解构出的 ref 在本组件模板里自动解包
const {
  loadError,
  l1Items,
  l1Total,
  l0Sessions,
  l0Total,
  l2Interactions,
  l2InteractionsTotal,
  l2SocialFacts,
  l2SocialFactsTotal,
  l2World,
  l2WorldTotal,
  l0RecordsBySid,
  loadL0Records,
} = props.content;

/** 单场原件明细的渲染上限（防一次展开渲染数百条拖慢页面；总数在尾部提示） */
const RECORD_RENDER_CAP = 100;

const layer = ref<'L1' | 'L0' | 'L2'>('L1');
const expandedSid = ref<number | null>(null);

function recordsFor(sid: number) {
  return l0RecordsBySid.value[sid] ?? null;
}

function visibleRecords(sid: number) {
  const records = recordsFor(sid);
  return records ? records.slice(0, RECORD_RENDER_CAP) : [];
}

function toggleSession(sid: number): void {
  if (expandedSid.value === sid) {
    expandedSid.value = null;
    return;
  }
  expandedSid.value = sid;
  if (!l0RecordsBySid.value[sid]) {
    void loadL0Records(sid);
  }
}

function recordTypeLabel(recordType: string): string {
  const labels: Record<string, string> = {
    archive_line: '档案行',
    game_event: '游戏事件',
    timeline_chunk: '分段实录',
    speech: '主播原话',
  };
  return labels[recordType] ?? recordType;
}

function recordTagType(recordType: string): 'primary' | 'warning' | 'info' | 'success' {
  if (recordType === 'speech') return 'success';
  if (recordType === 'timeline_chunk') return 'info';
  if (recordType === 'game_event') return 'warning';
  return 'primary';
}

function promiseActionLabel(action: string): string {
  const labels: Record<string, string> = { open: '进行中', closed: '已了结', void: '已作废' };
  return labels[action] ?? action;
}
</script>

<style scoped>
.head-tools {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.entry-list,
.session-list,
.record-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.entry-list > li,
.record-list > li {
  padding: var(--spacing-sm);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  background: var(--bg-card);
}

.entry-list > li.is-missing {
  opacity: 0.65;
}

.entry-head {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-sm);
  flex-wrap: wrap;
}

.entry-actor {
  font-size: var(--font-size-base);
}

.entry-summary {
  margin: var(--spacing-xs) 0 0;
  white-space: pre-wrap;
  word-break: break-word;
}

.entry-quote {
  margin: var(--spacing-xs) 0 0;
  padding: var(--spacing-xs) var(--spacing-sm);
  border-left: 3px solid var(--border-color);
  color: var(--text-secondary);
  white-space: pre-wrap;
  word-break: break-word;
}

.session-toggle {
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

.session-toggle:hover {
  border-color: var(--color-primary);
}

.session-title {
  font-weight: 600;
}

.expand-indicator {
  margin-left: auto;
  color: var(--text-secondary);
}

.session-records {
  margin-top: var(--spacing-sm);
  padding-left: var(--spacing-md);
}

.bucket-title {
  margin: var(--spacing-md) 0 var(--spacing-sm);
  font-size: var(--font-size-base);
}
</style>
