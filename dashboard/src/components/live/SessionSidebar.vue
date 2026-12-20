<template>
  <aside class="sessions" aria-label="直播场次">
    <header class="sessions-head">
      <h2 class="sessions-title">场次</h2>
      <!-- 场次生命周期动作组：开播 / 准备下播 / 下播。按钮组整组独占标题
           下方一行，放不下时再按按钮换行，不挤压标题、不被侧栏裁掉 -->
      <div class="sessions-actions">
        <el-button type="primary" size="small" @click="emit('open-start-stream')">开播</el-button>
        <!-- 准备下播：主播自行收尾结束；下播是强制出口，始终保留可用 -->
        <el-button
          v-if="!wrapupActive"
          size="small"
          :disabled="!activeExplicitSession"
          @click="emit('start-wrapup')"
          >准备下播</el-button
        >
        <el-button v-else size="small" @click="emit('cancel-wrapup')">取消准备下播</el-button>
        <el-button size="small" :disabled="!activeExplicitSession" @click="emit('close-session')"
          >下播</el-button
        >
        <!-- 直播中临时维护：保留场次、切维护场景并暂停主播决策 -->
        <el-button
          v-if="activeExplicitSession && !preliveMaintenance"
          size="small"
          @click="emit('enter-maintenance')"
          >切入维护</el-button
        >
        <el-button
          v-else-if="preliveMaintenance && !preliveActive"
          size="small"
          type="warning"
          @click="emit('exit-maintenance')"
          >结束维护</el-button
        >
      </div>
    </header>
    <div class="sessions-filters">
      <!-- 搜索单独一行：标题关键字最常改，占满整行不必挤在下拉框边上 -->
      <el-input
        v-model="query"
        size="small"
        class="sessions-search"
        placeholder="搜索场次标题"
        clearable
        aria-label="搜索场次标题"
      />
      <!-- 两个下拉框各带常驻前缀（来源 / 类型），不选时也知道自己筛的是什么 -->
      <div class="sessions-filter-row">
        <el-select
          v-model="sourceFilter"
          size="small"
          class="sessions-source"
          aria-label="按来源筛选场次"
        >
          <template #prefix><span class="filter-cap">来源</span></template>
          <el-option label="全部" :value="SESSION_FILTER_ALL" />
          <el-option
            v-for="opt in SESSION_SOURCE_OPTIONS"
            :key="opt.value"
            :label="opt.label"
            :value="opt.value"
          />
        </el-select>
        <el-select
          v-model="kindFilter"
          size="small"
          class="sessions-kind"
          aria-label="按类型筛选场次"
        >
          <template #prefix><span class="filter-cap">类型</span></template>
          <el-option label="全部" :value="SESSION_FILTER_ALL" />
          <el-option
            v-for="opt in SESSION_KIND_OPTIONS"
            :key="opt.value"
            :label="opt.label"
            :value="opt.value"
          />
        </el-select>
      </div>
    </div>
    <ul class="session-list">
      <li
        v-for="item in sessions"
        :key="item.live_session_id"
        class="session-card"
        :class="{ 'is-selected': isSelected(item), 'is-live': item.is_active }"
        @click="emit('select', item)"
      >
        <div class="session-top">
          <!-- 标题是回看入口（整场数据浏览）；回放（逐条放映）另给按钮。
               两个入口都用真实 button，避免把交互元素套进 role="button" 里 -->
          <button type="button" class="session-open" @click.stop="emit('select', item)">
            <span class="session-name" :title="sessionTitle(item)">{{ sessionTitle(item) }}</span>
          </button>
          <!-- 彩排场（模拟 / 回放 / 调试）单独标出；不标即正式场 -->
          <span
            v-if="item.kind === 'rehearsal'"
            class="session-badge is-rehearsal"
            title="彩排场：回顾只进彩排记忆线，不对外同步"
            >{{ kindLabel(item.kind) }}</span
          >
          <!-- 进行中场次正等主播自行收尾结束 -->
          <span v-if="item.is_active && wrapupActive" class="session-badge is-wrapup"
            >准备下播中</span
          >
          <span class="session-badge" :class="`is-${item.source}`">{{
            sourceLabel(item.source)
          }}</span>
        </div>
        <div class="session-meta mono">
          <!-- 起止时刻独占一行：加进时长后同一行放不下，挤下去会把结束时刻甩到下一行 -->
          <span class="session-time">{{ sessionTimeLabel(item) }}</span>
          <span class="session-stats">
            <span
              v-if="sessionDurationLabel(item, nowTick)"
              class="session-duration"
              :class="{ 'is-running': item.is_active }"
              >{{ sessionDurationLabel(item, nowTick) }}</span
            >
            <span class="grow" />
            <span class="msg-count">{{ item.message_count }} 条</span>
            <button
              v-if="!item.is_active"
              type="button"
              class="session-replay"
              title="回放这场直播：逐条放映当时的决策链"
              @click.stop="emit('enter-replay', item)"
            >
              回放
            </button>
          </span>
        </div>
      </li>
    </ul>
    <p class="sessions-hint">启动不自动开场次</p>
  </aside>
</template>

<script setup lang="ts">
/**
 * 直播控制台的场次侧栏：场次列表（搜索 + 来源/类型筛选 + 场次卡 + 回放入口）
 * 与场次生命周期动作组（开播 / 准备下播 / 下播 / 维护切换）。
 *
 * 列表数据与筛选词的单一事实源在页面的 useLiveSessions；筛选词经 v-model
 * 回写，卡片点击与生命周期动作经事件上抛（维护切换在页面侧转发给
 * PreliveBar 的处理函数，共用错误提示）。
 */
import { kindLabel, sessionDurationLabel, sourceLabel } from '@/utils/sessionManager';
import {
  SESSION_FILTER_ALL,
  SESSION_SOURCE_OPTIONS,
  SESSION_KIND_OPTIONS,
  type SessionSource,
} from '@/utils/sessionManager';
import type { LiveSessionItem, SessionKind } from '@/types';

defineProps<{
  /** 场次列表（已按筛选词过滤） */
  sessions: LiveSessionItem[];
  /** 是否有进行中的显式场次（生命周期按钮的禁用条件） */
  activeExplicitSession: boolean;
  /** 是否有场次处于准备下播（按钮互斥切换与场卡标签） */
  wrapupActive: boolean;
  /** 候场激活态（维护按钮的显隐条件之一） */
  preliveActive: boolean;
  /** 维护暂停态（维护按钮的显隐条件之一） */
  preliveMaintenance: boolean;
  /** 秒级时钟：进行中场次的已播时长跟随它刷新 */
  nowTick: number;
  /** 场次选中判定（来自 useLiveSessions） */
  isSelected: (item: LiveSessionItem) => boolean;
  /** 场次标题取值（来自 useLiveSessions） */
  sessionTitle: (item: LiveSessionItem | null) => string;
  /** 起止时刻标签（来自 useLiveSessions） */
  sessionTimeLabel: (item: LiveSessionItem) => string;
}>();

const emit = defineEmits<{
  'open-start-stream': [];
  'start-wrapup': [];
  'cancel-wrapup': [];
  'close-session': [];
  'enter-maintenance': [];
  'exit-maintenance': [];
  /** 点场次卡：选中该场（进行中切实时，历史场切回看） */
  select: [item: LiveSessionItem];
  /** 点场卡回放按钮：进入回放调试 */
  'enter-replay': [item: LiveSessionItem];
}>();

/** 场次筛选：标题关键字 + 来源 + 类型（v-model 回写页面的 useLiveSessions） */
const query = defineModel<string>('query', { default: '' });
const sourceFilter = defineModel<SessionSource | typeof SESSION_FILTER_ALL>('sourceFilter', {
  default: SESSION_FILTER_ALL,
});
const kindFilter = defineModel<SessionKind | typeof SESSION_FILTER_ALL>('kindFilter', {
  default: SESSION_FILTER_ALL,
});
</script>

<style scoped>
/* 场次侧边栏                                                    */
.sessions {
  width: 250px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
  overflow: hidden;
}

.sessions-head {
  display: flex;
  align-items: center;
  gap: var(--spacing-xs);
  padding: 10px var(--spacing-sm);
  border-bottom: 1px solid var(--border-color-light);
  flex-wrap: wrap;
}

/* 标题不参与压缩：侧栏放不下时让动作组换行，也不把"场次"两字压成竖排 */
.sessions-title {
  margin: 0;
  font-size: 13px;
  font-weight: 700;
  letter-spacing: 1.2px;
  color: var(--text-primary);
  white-space: nowrap;
  flex-shrink: 0;
}

/* 场次生命周期动作组：整组独占标题下方一行（flex-basis 100% 强制换行），
   避免按钮被侧栏裁掉；行内放不下再按按钮换行，换行后左对齐与标题行阅读方向一致 */
.sessions-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex: 1 1 100%;
  flex-wrap: wrap;
  justify-content: flex-start;
}

.sessions-actions .el-button {
  flex-shrink: 0;
}

/* 按钮间距由动作组的 gap 统一控制：Element Plus 默认给相邻按钮加 12px 外边距，
   与 gap 叠加会把整组撑到超出侧栏 */
.sessions-actions .el-button + .el-button {
  margin-left: 0;
}

/* 筛选区：搜索独占一行，两个下拉框并排一行 */
.sessions-filters {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border-color-light);
  flex-shrink: 0;
}

.sessions-search {
  width: 100%;
}

.sessions-filter-row {
  display: flex;
  align-items: center;
  gap: 6px;
}

.sessions-source,
.sessions-kind {
  flex: 1;
  min-width: 0;
}

/* 下拉框常驻前缀（来源 / 类型）：不选值时也说明这个框筛的是什么 */
.filter-cap {
  font-size: 11px;
  color: var(--text-placeholder);
}

.session-list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  list-style: none;
  margin: 0;
  padding: var(--spacing-xs);
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.session-list::-webkit-scrollbar {
  width: 6px;
}
.session-list::-webkit-scrollbar-thumb {
  background: var(--border-color-dark);
  border-radius: 3px;
}

.session-card {
  position: relative;
  padding: 8px 10px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-color-light);
  background: var(--bg-hover);
  cursor: pointer;
  transition:
    border-color var(--transition-fast),
    background var(--transition-fast);
}
.session-card:hover {
  border-color: var(--color-primary);
}
.session-card.is-selected {
  border-color: var(--color-primary);
  background: var(--bg-active);
}
.session-card.is-live {
  border-left: 3px solid var(--color-danger);
}

.session-top {
  display: flex;
  align-items: center;
  gap: 6px;
}

.session-name {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}

/* 标题按钮：承载回看入口的键盘可达性，外观仍是原来的标题文字 */
.session-open {
  flex: 0 1 auto;
  min-width: 0;
  padding: 0;
  border: none;
  background: none;
  font: inherit;
  color: inherit;
  text-align: left;
  cursor: pointer;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.session-open:focus-visible {
  outline: 2px solid var(--color-primary);
  outline-offset: 2px;
  border-radius: 2px;
}

/* 回放按钮：默认安静，悬停或聚焦才提亮 */
.session-replay {
  flex-shrink: 0;
  padding: 0 6px;
  border: 1px solid var(--border-color-dark);
  border-radius: var(--radius-sm);
  background: var(--bg-card);
  color: var(--text-secondary);
  font-family: inherit;
  font-size: 11px;
  line-height: 16px;
  cursor: pointer;
}

.session-replay:hover,
.session-replay:focus-visible {
  border-color: var(--color-primary);
  color: var(--color-primary);
}

.session-replay:focus-visible {
  outline: 2px solid var(--color-primary);
  outline-offset: 2px;
}

.session-badge {
  flex-shrink: 0;
  padding: 0 6px;
  border-radius: var(--radius-sm);
  font-size: 11px;
  font-weight: 700;
  background: var(--bg-card);
  color: var(--text-secondary);
  border: 1px solid var(--border-color-light);
}
.session-badge.is-replay {
  color: var(--color-rundown);
  border-color: var(--color-rundown);
}
.session-badge.is-rehearsal {
  color: var(--text-placeholder);
  border-style: dashed;
}
/* 准备下播中：警示色（与危险色区分，主播仍可取消回到正常直播） */
.session-badge.is-wrapup {
  color: var(--color-warning);
  border-color: var(--color-warning);
}

.session-meta {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin-top: 3px;
  font-size: 11px;
  color: var(--text-secondary);
}

/* 时长与消息数同一行（消息数右对齐）；起止时刻在其上方独占一行 */
.session-stats {
  display: flex;
  align-items: center;
  gap: 6px;
}

.session-time {
  min-width: 0;
}
.session-duration {
  flex-shrink: 0;
  white-space: nowrap;
  font-weight: 700;
  color: var(--text-secondary);
}
/* 进行中的场次：时长随时钟走，用醒目色标出"还在播" */
.session-duration.is-running {
  color: var(--color-danger);
}
.msg-count {
  flex-shrink: 0;
  white-space: nowrap;
}

.sessions-hint {
  margin: 0;
  padding: 8px 10px;
  font-size: 11px;
  line-height: 1.5;
  color: var(--text-placeholder);
  border-top: 1px solid var(--border-color-light);
}

/* 窄屏                                                          */
@media (max-width: 1100px) {
  .sessions {
    width: 200px;
  }
}

@media (max-width: 860px) {
  .sessions {
    display: none;
  }
}
</style>
