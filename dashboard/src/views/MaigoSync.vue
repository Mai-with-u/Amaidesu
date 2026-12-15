<template>
  <div class="maigo-page">
    <header class="page-header">
      <div class="header-left">
        <h1 class="page-title">Maigo 同步</h1>
        <p class="page-subtitle">直播端与 Maigo 共享记忆服务的连接、本场同步与待补推</p>
      </div>
      <div class="header-actions">
        <div class="state-block">
          <el-tag :type="headerState.tagType" size="large" effect="dark" round>
            {{ headerState.label }}
          </el-tag>
          <span v-if="headerState.desc" class="state-desc">{{ headerState.desc }}</span>
        </div>
        <el-button :loading="loading" @click="refresh(false)">刷新</el-button>
        <el-button @click="goSettings">同步设置</el-button>
      </div>
    </header>

    <el-tabs v-model="activeTab" class="maigo-tabs">
      <el-tab-pane label="同步记录" name="records">
        <!-- 记录数据读取失败挂在页签内，不飘到内容页签上方 -->
        <el-alert
          v-if="loadError"
          class="page-alert"
          type="error"
          :title="loadError"
          :closable="false"
          show-icon
        />
        <!-- 首屏读取中的占位骨架，status 到达后按下方分支渲染 -->
        <el-skeleton v-else-if="!status" :rows="4" animated class="records-skeleton" />
        <template v-if="status?.assembled">
          <!-- 连接身份行：本端与服务的对应关系，记录的对应主体 -->
          <p class="identity-strip">
            Maigo <span class="mono-value">{{ status.base_url }}</span> · 本端分支
            <span class="mono-value">{{ status.branch_id }}</span> · 心跳间隔
            {{ heartbeatIntervalSeconds }} 秒
          </p>
          <!-- 接入分支：MaiGO 服务端视角的各端在线态（查询失败时整卡显示原因） -->
          <section class="table-card">
            <div class="section-head">
              <h2>接入分支</h2>
              <span class="count-hint">MaiGO 视角的各端在线状态</span>
            </div>
            <div v-if="remote?.ok" class="branch-row">
              <div
                v-for="branch in remote.branches"
                :key="branch.branch_id"
                class="branch-chip"
                :class="branch.status === 'online' ? 'is-online' : 'is-offline'"
              >
                <span class="dot" aria-hidden="true" />
                <div class="branch-main">
                  <span class="branch-id">{{ branch.branch_id }}</span>
                  <span class="branch-sub">
                    {{ branch.status === 'online' ? '在线' : branch.status || '离线' }}
                    · {{ relativeAge(branch.last_seen_ms) }}活跃<template v-if="branch.mode">
                      · {{ branch.mode }}</template
                    >
                  </span>
                </div>
              </div>
              <p v-if="!remote.branches.length" class="empty-line">MaiGO 尚未记录任何接入分支</p>
            </div>
            <p v-else class="offline-note">
              <span class="dot is-offline" aria-hidden="true" />
              {{ remote?.error || '尚未查询到 MaiGO 服务端状态' }}
            </p>
            <div v-if="recentSessionGroups.length" class="recent-groups">
              <div v-for="group in recentSessionGroups" :key="group.branchId" class="recent-group">
                <p v-if="recentSessionGroups.length > 1" class="recent-group-head">
                  {{ group.branchId }} · {{ group.sessionCount }} 场
                </p>
                <ul class="recent-sessions">
                  <li v-for="row in group.rows" :key="row.key">
                    <span class="recent-title">{{ row.item.title || '（无标题）' }}</span>
                    <span v-if="row.repeatCount > 1" class="repeat-badge"
                      >×{{ row.repeatCount }}</span
                    >
                    <el-tag
                      size="small"
                      :type="row.item.active ? 'success' : 'info'"
                      effect="plain"
                    >
                      {{ row.item.active ? '签出中' : '已签入' }}
                    </el-tag>
                    <span class="count-hint"
                      >签出 {{ relativeAge(row.item.started_at_ms) }} · 心跳
                      {{ relativeAge(row.item.last_heartbeat_ms) }}</span
                    >
                  </li>
                </ul>
              </div>
            </div>
          </section>

          <!-- 本场同步：签出生命周期 + 关键量 + 跨端便条池 -->
          <section class="table-card">
            <div class="section-head">
              <h2>本场同步</h2>
              <span v-if="status.live && status.started_at_ms" class="count-hint">
                已开播 {{ relativeAge(status.started_at_ms) }}
              </span>
            </div>
            <template v-if="status.live">
              <ol class="lifecycle" aria-label="签出生命周期：签出、心跳、签入">
                <li
                  v-for="node in lifecycleNodes"
                  :key="node.name"
                  class="lifecycle-node"
                  :class="`is-${node.state}`"
                >
                  <span class="node-dot" aria-hidden="true" />
                  <div class="node-text">
                    <span class="node-name">{{ node.name }}</span>
                    <span class="node-caption">{{ node.caption }}</span>
                  </div>
                </li>
              </ol>
              <dl class="meta-grid">
                <div class="meta-item">
                  <dt>场次</dt>
                  <dd>#{{ status.live_session_id }} {{ status.session_title || '（无标题）' }}</dd>
                </div>
                <div class="meta-item">
                  <dt>当前环节</dt>
                  <dd>{{ status.segment_title || '—' }}</dd>
                </div>
                <div class="meta-item">
                  <dt>话头卡</dt>
                  <dd>{{ status.topic_cards.used }}/{{ status.topic_cards.total }} 已选用</dd>
                </div>
                <div class="meta-item">
                  <dt>实时通道</dt>
                  <dd>
                    心跳 {{ status.heartbeat_loop_alive ? '运行中' : '未运行' }} · SSE
                    {{ status.sse_loop_alive ? '在线' : '离线' }}
                  </dd>
                </div>
                <div class="meta-item">
                  <dt>存档</dt>
                  <dd class="mono-value">{{ status.save_id || '—' }}</dd>
                </div>
                <div class="meta-item">
                  <dt>简报版本</dt>
                  <dd class="mono-value">{{ status.brief_etag || '—' }}</dd>
                </div>
              </dl>
              <div class="signals-block">
                <h3>
                  跨端便条 <span class="count-hint">{{ status.open_signals.length }} 条未结案</span>
                </h3>
                <ul v-if="status.open_signals.length" class="signal-list">
                  <li v-for="sig in status.open_signals" :key="sig.signal_id">
                    <span class="mono-value signal-id">#{{ sig.signal_id }}</span>
                    <el-tag size="small" :type="signalTag(sig.status).type" effect="plain">
                      {{ signalTag(sig.status).label }}
                    </el-tag>
                    <span class="signal-requester">{{ sig.requester || '副屏' }}</span>
                    <span class="signal-content">{{ sig.content }}</span>
                    <span v-if="sig.reply_note" class="signal-note"
                      >回复：{{ sig.reply_note }}</span
                    >
                  </li>
                </ul>
                <p v-else class="empty-line">没有未结案的跨端便条</p>
              </div>
            </template>
            <!-- 单行空态替代大图占位；签出失败在页签内可见（不只靠页头提示） -->
            <p
              v-else
              class="idle-note"
              :class="{ 'is-warning': status.checkout_failed_sessions.length > 0 }"
            >
              <template v-if="status.checkout_failed_sessions.length > 0"
                >本场签出失败，直播照常但本场不与副屏互通。</template
              >
              待开播——签出、心跳与跨端便条在开播后显示。
            </p>
          </section>

          <!-- 历史回填：运行态 + 落盘断点计数 -->
          <section class="table-card">
            <div class="section-head">
              <h2>历史回填</h2>
              <span class="count-hint">启动连通后把近期正式场记忆低速导入 Maigo</span>
            </div>
            <template v-if="backfill?.available">
              <div v-if="backfill.running" class="backfill-running">
                <p class="running-line">
                  <el-tag type="primary" size="small">进行中</el-tag>
                  <strong>{{ backfill.layer || '准备中' }}</strong>
                  <span v-if="backfill.layer_detail">{{ backfill.layer_detail }}</span>
                  <span class="count-hint">
                    已发送 {{ formatNumber(backfill.sent_total)
                    }}<template v-if="backfillTotalCount > 0">
                      / 共 {{ formatNumber(backfillTotalCount) }} 条</template
                    >
                  </span>
                </p>
                <p v-if="backfill.started_at_ms" class="count-hint">
                  开始于
                  {{ formatDateTime(backfill.started_at_ms) }}；每批成功即存断点，中断后下次启动续传
                </p>
                <p v-if="backfill.last_error" class="error-line">{{ backfill.last_error }}</p>
              </div>
              <div v-else class="backfill-idle">
                <p class="idle-line">
                  <template v-if="backfill.finished_at_ms">
                    上一轮结束于 {{ formatDateTime(backfill.finished_at_ms) }}，已发送
                    {{ formatNumber(backfill.sent_total) }} 条<template
                      v-if="backfillTotalCount > 0"
                    >
                      （本轮总量 {{ formatNumber(backfillTotalCount) }} 条）</template
                    >
                  </template>
                  <template v-else>本次启动尚未运行回填</template>
                </p>
                <p v-if="backfill.last_error" class="error-line">
                  上轮暂停原因：{{ backfill.last_error }}（断点已存盘，下次启动续传）
                </p>
                <div class="count-grid">
                  <div class="count-item">
                    <strong>{{ formatNumber(backfill.completed.sessions) }}</strong
                    ><span>L1 场次</span>
                  </div>
                  <div class="count-item">
                    <strong>{{ formatNumber(backfill.completed.commitments) }}</strong
                    ><span>承诺</span>
                  </div>
                  <div class="count-item">
                    <strong>{{ formatNumber(backfill.completed.archive_sessions) }}</strong
                    ><span>L0 场次</span>
                  </div>
                  <div class="count-item">
                    <strong>{{ formatNumber(backfill.completed.knowledge_interactions) }}</strong
                    ><span>玩家互动</span>
                  </div>
                  <div class="count-item">
                    <strong>{{ formatNumber(backfill.completed.social_facts) }}</strong
                    ><span>社交事实</span>
                  </div>
                  <div class="count-item">
                    <strong>{{ formatNumber(backfill.completed.world_keys) }}</strong
                    ><span>世界笔记</span>
                  </div>
                </div>
                <p class="count-hint">
                  累计断点（跨启动合计）· 最后推进：{{
                    backfill.completed.updated_at_ms
                      ? relativeAge(backfill.completed.updated_at_ms)
                      : '从未'
                  }}
                </p>
              </div>
            </template>
            <p v-else class="empty-line">回填未装配（未开启自动回填或缺本地库）</p>
          </section>

          <!-- 待补推队列：签入重试用尽后的待补推条目 -->
          <section class="table-card">
            <div class="section-head">
              <h2>待补推队列</h2>
              <span class="count-hint">签入失败后待补推的条目，下次启动自动补推</span>
            </div>
            <ul v-if="pending.length" class="pending-list">
              <li v-for="item in pending" :key="item.checkout_id">
                <div class="pending-head">
                  <strong>{{ item.title || `场次 ${item.live_session_id || '？'}` }}</strong>
                  <span class="count-hint">
                    落盘于
                    {{ item.failed_at_ms ? formatDateTime(item.failed_at_ms) : '（旧格式记录）' }}
                  </span>
                </div>
                <p class="error-line">{{ item.error_text || '（未记录失败原因）' }}</p>
                <p class="count-hint">
                  档案行 {{ item.archive_line_count }} · 原件 {{ item.record_count }} · 承诺
                  {{ item.promise_count }} · 互动 {{ item.interaction_count }} · 社交事实
                  {{ item.social_fact_count }}
                  <template v-if="item.discarded"> · 丢弃场标记</template>
                </p>
              </li>
            </ul>
            <p v-else class="empty-line">没有待补推条目</p>
          </section>
        </template>

        <el-empty
          v-else-if="status"
          description="MaiGO 同步未启用：在设置页打开 [maigo_sync].enabled 并填好服务地址后，这里会显示连接与同步状态。"
        />
      </el-tab-pane>

      <el-tab-pane label="同步内容" name="content" lazy>
        <div class="content-toolbar">
          <span class="count-hint">
            左列选内容源，右列看具体内容：推给 Maigo 的记忆按场次归档，社交事实与世界笔记属存档级
          </span>
          <el-button size="small" :loading="contentLoading" @click="refreshContent"
            >刷新内容</el-button
          >
        </div>
        <el-empty
          v-if="!contentAvailable"
          description="同步内容读取服务未装配（缺本地库）；签入与接收留档从功能上线后开始记录。"
        />
        <SyncContentPanel v-else :content="contentState" />
      </el-tab-pane>
    </el-tabs>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { useRouter } from 'vue-router';
import { useMaigoSync } from '@/composables/useMaigoSync';
import { useMaigoContent } from '@/composables/useMaigoContent';
import SyncContentPanel from '@/components/maigo/SyncContentPanel.vue';
import type { MaigoRemoteSessionItem } from '@/types/maigoSync';
import type { ElTagType } from '@/utils/format';
import { formatDateTime, formatNumber, relativeAge } from '@/utils/format';

const router = useRouter();

const activeTab = ref<'records' | 'content'>('records');

// 同步内容页签激活时挂起记录轮询（内容页签有自己的手动刷新，记录数据暂不可见）；
// 切回记录页签立即静默刷新一次，消除轮询间隔（快路 3s / 远端 30s）造成的陈旧窗口
const recordsPollPaused = computed(() => activeTab.value === 'content');
const { status, backfill, pending, remote, loading, loadError, refresh } = useMaigoSync({
  paused: recordsPollPaused,
});

// 同步内容页签：懒加载（页签首次激活才拉数据），之后靠手动刷新，不自动轮询
const contentState = useMaigoContent();
const {
  available: contentAvailable,
  loading: contentLoading,
  ensureLoaded,
  refresh: refreshContent,
} = contentState;

watch(activeTab, tab => {
  if (tab === 'content') void ensureLoaded();
  else void refresh(true);
});

function goSettings(): void {
  void router.push('/settings');
}

/** 身份行显示的心跳间隔（毫秒转秒） */
const heartbeatIntervalSeconds = computed(() =>
  Math.round((status.value?.heartbeat_interval_ms ?? 0) / 1000),
);

/** 本轮回填的待送总量（totals 四项之和）；0 = 后端未给出分母，前端不硬造 */
const backfillTotalCount = computed(() => {
  const totals = backfill.value?.totals;
  if (!totals) return 0;
  return (
    totals.l1_entries_total +
    totals.l0_sessions_total +
    totals.world_records_total +
    totals.kg_relations_total
  );
});

/** 折叠后的一条签出历史行：repeatCount 为连续同题同状态的合并场数 */
interface RecentSessionRow {
  key: string;
  item: MaigoRemoteSessionItem;
  repeatCount: number;
}

/** 按分支分组后的签出历史（服务端返回顺序内做相邻折叠） */
interface RecentSessionGroup {
  branchId: string;
  sessionCount: number;
  rows: RecentSessionRow[];
}

/**
 * 签出历史的分组与折叠：相邻且标题与签出状态都相同的行合并为一行"标题 ×N"
 * （同一游戏连排的重复行是噪声，看首行时间即可）；分支多于一个时才按分支分
 * 组加组头，单分支直接平铺列表。
 */
const recentSessionGroups = computed<RecentSessionGroup[]>(() => {
  const sessions = remote.value?.ok ? remote.value.recent_sessions : [];
  if (!sessions.length) return [];
  const byBranch = new Map<string, MaigoRemoteSessionItem[]>();
  for (const item of sessions) {
    const list = byBranch.get(item.branch_id);
    if (list) list.push(item);
    else byBranch.set(item.branch_id, [item]);
  }
  return [...byBranch.entries()].map(([branchId, items]) => {
    const rows: RecentSessionRow[] = [];
    for (const item of items) {
      const last = rows[rows.length - 1];
      if (last && last.item.title === item.title && last.item.active === item.active) {
        last.repeatCount += 1;
      } else {
        rows.push({
          key: `${item.branch_id}-${item.external_session_id}`,
          item,
          repeatCount: 1,
        });
      }
    }
    return { branchId, sessionCount: items.length, rows };
  });
});

interface HeaderState {
  label: string;
  tagType: ElTagType;
  desc: string;
}

/** 页头判定条：未启用 / 未连接 / 本场单机 / 跨端同步中 / 待开播，一眼定性 */
const headerState = computed<HeaderState>(() => {
  const s = status.value;
  if (!s) return { label: '读取中', tagType: 'info', desc: '' };
  if (!s.assembled) return { label: '未启用', tagType: 'info', desc: '' };
  if (!remote.value?.ok) {
    return { label: '未连接', tagType: 'danger', desc: remote.value?.error || 'MaiGO 服务不可达' };
  }
  if (s.checkout_failed_sessions.length > 0) {
    return { label: '本场单机', tagType: 'warning', desc: '签出失败，直播照常但本场不与副屏互通' };
  }
  if (s.live) return { label: '跨端同步中', tagType: 'success', desc: '' };
  return { label: '已接线 · 待开播', tagType: 'success', desc: '' };
});

type NodeState = 'done' | 'active' | 'failed' | 'warn' | 'idle';

interface LifecycleNode {
  name: string;
  caption: string;
  state: NodeState;
}

/** 签出 → 心跳 → 签入三节点的当前状态（真序列，编号即时间先后） */
const lifecycleNodes = computed<LifecycleNode[]>(() => {
  const s = status.value;
  const failedCheckout = (s?.checkout_failed_sessions.length ?? 0) > 0;
  const checkout: LifecycleNode = failedCheckout
    ? { name: '签出', caption: '签出失败 · 单机继续', state: 'failed' }
    : s?.live
      ? { name: '签出', caption: '已签出', state: 'done' }
      : { name: '签出', caption: '待开播', state: 'idle' };

  let heartbeat: LifecycleNode;
  if (!s?.live) {
    heartbeat = { name: '心跳', caption: '直播中运行', state: 'idle' };
  } else if (!s.heartbeat_loop_alive) {
    heartbeat = { name: '心跳', caption: '循环未运行', state: 'failed' };
  } else if (!s.last_heartbeat_ok_ms) {
    heartbeat = { name: '心跳', caption: '尚未成功 · 重试中', state: 'failed' };
  } else if (s.last_error) {
    heartbeat = {
      name: '心跳',
      caption: `曾失败 · ${relativeAge(s.last_heartbeat_ok_ms)}成功`,
      state: 'warn',
    };
  } else {
    heartbeat = {
      name: '心跳',
      caption: `正常 · ${relativeAge(s.last_heartbeat_ok_ms)}`,
      state: 'active',
    };
  }

  const pendingCount = s?.sessions_pending_checkin.length ?? 0;
  let checkin: LifecycleNode;
  if (pendingCount > 0) {
    checkin = { name: '签入', caption: `${pendingCount} 场待签入`, state: 'warn' };
  } else if (s?.live) {
    checkin = { name: '签入', caption: '下播整理后', state: 'idle' };
  } else {
    checkin = { name: '签入', caption: '—', state: 'idle' };
  }
  return [checkout, heartbeat, checkin];
});

const SIGNAL_TAG: Record<string, { label: string; type: ElTagType }> = {
  pending: { label: '待受理', type: 'warning' },
  delivered: { label: '已递达', type: 'primary' },
  accepted: { label: '已受理', type: 'primary' },
  done: { label: '已办结', type: 'success' },
  deferred: { label: '已缓办', type: 'info' },
};

function signalTag(status: string): { label: string; type: ElTagType } {
  return SIGNAL_TAG[status] ?? { label: status || '未知', type: 'info' };
}
</script>

<style scoped>
.maigo-page {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.maigo-tabs {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.content-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-sm);
}

.page-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--spacing-md);
  flex-wrap: wrap;
}

.header-actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  flex-wrap: wrap;
}

.state-block {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.state-desc {
  font-size: var(--text-2xs);
  color: var(--text-secondary);
  max-width: 260px;
}

.page-alert {
  border-radius: var(--radius-md);
}

.table-card {
  padding: var(--spacing-md);
}

.section-head {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-sm);
  margin-bottom: var(--spacing-sm);
}

.section-head h2 {
  margin: 0;
  font-size: var(--text-lg);
}

/* 记录页签内需要等宽字体的取值文本；字体族来自全局 .mono 同源令牌，字号就地声明 */
.mono-value {
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  font-size: 12px;
}

.identity-strip {
  margin: 0;
  font-size: var(--text-xs);
  color: var(--text-secondary);
}

.records-skeleton {
  padding: var(--spacing-md) 0;
}

.idle-note {
  margin: 0;
  font-size: var(--text-sm);
  color: var(--text-secondary);
}

.idle-note.is-warning {
  color: var(--color-warning);
}

.empty-line {
  margin: 0;
  color: var(--text-secondary);
  font-size: var(--text-sm);
}

.error-line {
  margin: var(--spacing-xs) 0 0;
  color: var(--color-danger);
  font-size: var(--text-2xs);
  word-break: break-all;
}

/* --- 接入分支 --- */

.branch-row {
  display: flex;
  gap: var(--spacing-sm);
  flex-wrap: wrap;
}

.branch-chip {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  padding: var(--spacing-xs) var(--spacing-sm);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  background: var(--bg-elevated);
}

.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex: none;
}

.branch-chip.is-online .dot {
  background: var(--color-success);
  box-shadow: 0 0 0 3px var(--color-success-bg);
}

.branch-chip.is-offline .dot,
.offline-note .dot {
  background: var(--text-placeholder);
}

.branch-main {
  display: flex;
  flex-direction: column;
}

.branch-id {
  font-weight: 600;
  font-size: var(--text-sm);
}

.branch-sub {
  font-size: var(--text-2xs);
  color: var(--text-secondary);
}

.offline-note {
  display: flex;
  align-items: center;
  gap: var(--spacing-xs);
  margin: 0;
  color: var(--color-danger);
  font-size: var(--text-sm);
  word-break: break-all;
}

.recent-groups {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  margin-top: var(--spacing-sm);
}

.recent-group-head {
  margin: 0 0 var(--spacing-xs);
  font-size: var(--text-2xs);
  color: var(--text-secondary);
  font-family: var(--font-mono);
}

.repeat-badge {
  flex: none;
  font-size: var(--text-2xs);
  color: var(--text-secondary);
  background: var(--bg-hover);
  border-radius: var(--radius-sm);
  padding: 0 var(--spacing-xs);
}

.recent-sessions {
  list-style: none;
  margin: var(--spacing-sm) 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.recent-sessions li {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  font-size: var(--text-xs);
}

.recent-title {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* --- 本场同步：生命周期 --- */

.lifecycle {
  list-style: none;
  margin: 0 0 var(--spacing-md);
  padding: 0;
  display: flex;
  align-items: flex-start;
}

.lifecycle-node {
  position: relative;
  flex: 1;
  display: flex;
  align-items: center;
  gap: var(--spacing-xs);
  padding-right: var(--spacing-sm);
}

/* 节点间连线：只画在非末位节点右侧 */
.lifecycle-node:not(:last-child)::after {
  content: '';
  position: absolute;
  top: 5px;
  left: calc(100% - var(--spacing-sm) + var(--spacing-xs));
  width: calc(100% - 10px);
  height: 2px;
  background: var(--border-color);
}

.node-dot {
  width: 12px;
  height: 12px;
  border-radius: 50%;
  flex: none;
  background: var(--bg-hover);
  border: 2px solid var(--border-color-dark);
}

.lifecycle-node.is-done .node-dot {
  background: var(--color-success);
  border-color: var(--color-success);
}

.lifecycle-node.is-active .node-dot {
  background: var(--color-success);
  border-color: var(--color-success);
  animation: maigo-pulse 2s var(--ease-out) infinite;
}

.lifecycle-node.is-warn .node-dot {
  background: var(--color-warning);
  border-color: var(--color-warning);
}

.lifecycle-node.is-failed .node-dot {
  background: var(--color-danger);
  border-color: var(--color-danger);
}

@keyframes maigo-pulse {
  0% {
    box-shadow: 0 0 0 0 var(--color-success-bg);
  }
  70% {
    box-shadow: 0 0 0 6px transparent;
  }
  100% {
    box-shadow: 0 0 0 0 transparent;
  }
}

.node-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.node-name {
  font-weight: 600;
  font-size: var(--text-sm);
}

.node-caption {
  font-size: var(--text-2xs);
  color: var(--text-secondary);
}

.lifecycle-node.is-failed .node-caption {
  color: var(--color-danger);
}

.lifecycle-node.is-warn .node-caption {
  color: var(--color-warning);
}

/* --- 本场同步：关键量 --- */

.meta-grid {
  margin: 0 0 var(--spacing-md);
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: var(--spacing-xs) var(--spacing-md);
}

.meta-item {
  display: flex;
  gap: var(--spacing-xs);
  align-items: baseline;
  min-width: 0;
}

.meta-item dt {
  flex: none;
  color: var(--text-secondary);
  font-size: var(--text-2xs);
}

.meta-item dd {
  margin: 0;
  font-size: var(--text-xs);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* --- 跨端便条 --- */

.signals-block h3 {
  margin: 0 0 var(--spacing-xs);
  font-size: var(--text-sm);
}

.signal-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.signal-list li {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-sm);
  padding: var(--spacing-xs) var(--spacing-sm);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  font-size: var(--text-xs);
  flex-wrap: wrap;
}

.signal-id {
  color: var(--text-placeholder);
  flex: none;
}

.signal-requester {
  font-weight: 600;
  flex: none;
}

.signal-content {
  min-width: 0;
  flex: 1;
}

.signal-note {
  color: var(--text-secondary);
  font-size: var(--text-2xs);
}

/* --- 历史回填 --- */

.running-line {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  margin: 0;
}

.running-line strong {
  font-size: var(--text-sm);
}

.backfill-running,
.backfill-idle {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.idle-line {
  margin: 0;
  font-size: var(--text-sm);
  color: var(--text-regular);
}

.count-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(110px, 1fr));
  gap: var(--spacing-sm);
  margin-top: var(--spacing-xs);
}

.count-item {
  display: flex;
  flex-direction: column;
  padding: var(--spacing-xs) var(--spacing-sm);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  background: var(--bg-elevated);
}

.count-item strong {
  font-size: var(--text-lg);
  line-height: 1.3;
}

.count-item span {
  font-size: var(--text-2xs);
  color: var(--text-secondary);
}

/* --- 待补推队列 --- */

.pending-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.pending-list li {
  padding: var(--spacing-sm);
  border: 1px solid var(--border-color-light);
  border-left: 3px solid var(--color-warning);
  border-radius: var(--radius-md);
}

.pending-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--spacing-sm);
  flex-wrap: wrap;
}

@media (max-width: 768px) {
  .page-header {
    flex-direction: column;
  }

  .lifecycle {
    flex-direction: column;
    gap: var(--spacing-sm);
  }

  .lifecycle-node:not(:last-child)::after {
    display: none;
  }
}

@media (prefers-reduced-motion: reduce) {
  .lifecycle-node.is-active .node-dot {
    animation: none;
  }
}
</style>
