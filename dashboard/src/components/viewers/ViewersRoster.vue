<template>
  <div class="roster">
    <!-- 名册工具条：组内排序 + 搜索（防抖与刷新在页面层）+ 模拟观众开关（关=请求排除模拟观众） -->
    <div class="roster-toolbar">
      <el-select v-model="sort" class="sort-select">
        <el-option label="按最近活跃" value="last_active" />
        <el-option label="按发言" value="message" />
        <el-option label="按礼物" value="gift" />
        <el-option label="按付费" value="paid" />
      </el-select>
      <el-input
        v-model="search"
        class="search-input"
        placeholder="搜索昵称或外部 ID"
        clearable
        :prefix-icon="Search"
      />
      <label class="sim-switch">
        <el-switch v-model="showSimulated" />
        <span>显示模拟观众</span>
      </label>
    </div>

    <!-- 三个活跃分档组：组内一张卡 = 一位观众；折叠组只出组头，展开后才拉页 -->
    <section v-for="group in groups" :key="group.key" class="roster-group">
      <header
        class="group-head"
        :class="{ 'is-collapsed': !group.expanded }"
        @click="onHeadClick(group)"
      >
        <span v-if="group.key === 'today'" class="head-accent" aria-hidden="true" />
        <h2 class="head-title">{{ group.title }}</h2>
        <span class="head-count" :title="group.count === null ? '计数暂不可用' : undefined">
          {{ group.count ?? '…' }}
        </span>
        <el-button
          v-if="!group.expanded"
          link
          size="small"
          type="primary"
          @click.stop="emit('expand', group.key)"
        >
          展开
        </el-button>
      </header>

      <div v-if="group.expanded" class="group-body">
        <div v-if="group.items.length > 0" class="card-grid">
          <article
            v-for="row in group.items"
            :key="row.viewer_id"
            class="viewer-card"
            @click="emit('open', row)"
          >
            <!-- 实色圆徽：色相按观众 ID 轮转、头像回退首字，渲染归共享的 ViewerDisc -->
            <ViewerDisc
              :viewer-id="row.viewer_id"
              :user-name="row.user_name"
              :avatar-url="row.avatar_url"
            />
            <div class="card-text">
              <div class="card-name-line">
                <span class="card-name" :title="row.user_name || '（未留名）'">
                  {{ row.user_name || '（未留名）' }}
                </span>
                <span v-if="row.simulated" class="sim-tag">模拟</span>
                <el-tag v-if="row.link_status === 'pending'" size="small" type="warning"
                  >待确认</el-tag
                >
                <el-tag
                  v-if="row.forget_requested_at_ms"
                  size="small"
                  type="danger"
                  :title="forgetTitle(row.forget_requested_at_ms)"
                >
                  待删除
                </el-tag>
              </div>
              <div class="card-meta">
                <template v-if="hasMetric(row)">
                  <span v-if="row.message_count > 0">发言 {{ row.message_count }}</span>
                  <span v-if="row.replied_count > 0">被回复 {{ row.replied_count }}</span>
                  <span v-if="row.gift_count > 0">礼物 {{ row.gift_count }}</span>
                  <span v-if="row.paid_amount > 0" class="meta-paid"
                    >¥{{ (row.paid_amount / 1000).toFixed(2) }}</span
                  >
                </template>
                <template v-else>最后活跃 {{ relativeAge(row.last_active_ms) }}</template>
              </div>
            </div>
          </article>
        </div>
        <!-- 空态只在翻尽且 0 卡时给：未翻尽的 0 卡是自动续页进行中，由"加载更多"按钮的 loading 表达 -->
        <p v-else-if="group.exhausted" class="group-empty">{{ groupEmptyText(group) }}</p>

        <!-- 本组查询未翻尽时给"加载更多"；首页在途（无卡无空态）时按钮兼作加载指示 -->
        <div v-if="!group.exhausted" class="load-more">
          <el-button size="small" :loading="group.loading" @click="emit('load-more', group.key)"
            >加载更多</el-button
          >
        </div>
      </div>
    </section>
  </div>
</template>

<script lang="ts">
/** 名册组内排序键：last_active=按最近活跃（默认），其余按对应指标（组内排序） */
export type RosterSort = 'last_active' | 'message' | 'gift' | 'paid';

/** 名册分组视图模型：页面装配数据与计数，本组件只渲染并回传交互。 */
export interface ViewerRosterGroup {
  /** 活跃分档：today=今天来了 / week=近 7 天 / older=更早（口径同页面 activityTier） */
  key: 'today' | 'week' | 'older';
  title: string;
  /** 分组人数（由服务端 total 推导）；null = 取不到，界面显示省略号 */
  count: number | null;
  expanded: boolean;
  /** 本组当前有拉页请求在途 */
  loading: boolean;
  /** 本组自己的查询已翻尽（还有没有"加载更多"） */
  exhausted: boolean;
  items: ViewerListItem[];
}
</script>

<script setup lang="ts">
/**
 * 观众名册（观众页默认视图）：按活跃分档分组的观众卡片网格。
 *
 * 数据由页面（Viewers.vue）装配：本组件通过 props 拿三个分组的卡片与计数，
 * 搜索框与模拟观众开关经 v-model 回写页面，展开 / 加载更多 / 点卡进档案页
 * 均以事件上抛。圆徽（实色底、头像回退首字）由共享的 ViewerDisc 渲染。
 */
import { Search } from '@element-plus/icons-vue';
import type { ViewerListItem } from '@/types';
import { formatDateTimeCn, relativeAge } from '@/utils/format';
import ViewerDisc from './ViewerDisc.vue';

defineProps<{ groups: ViewerRosterGroup[] }>();

const search = defineModel<string>('search', { default: '' });
const showSimulated = defineModel<boolean>('showSimulated', { default: false });
// 组内排序键（页面映射成服务端 order_by；分组档位固定按活跃，与排序正交）
const sort = defineModel<RosterSort>('sort', { default: 'last_active' });

const emit = defineEmits<{
  expand: [key: ViewerRosterGroup['key']];
  'load-more': [key: ViewerRosterGroup['key']];
  open: [row: ViewerListItem];
}>();

function onHeadClick(group: ViewerRosterGroup): void {
  if (!group.expanded) emit('expand', group.key);
}

/** 卡片指标行是否有内容：四项指标全零时退化为"最后活跃 X" */
function hasMetric(row: ViewerListItem): boolean {
  return (
    row.message_count > 0 || row.replied_count > 0 || row.gift_count > 0 || row.paid_amount > 0
  );
}

function forgetTitle(requestedAtMs: number): string {
  return `已请求遗忘，将于下播后或 ${formatDateTimeCn(requestedAtMs + 86_400_000)} 前删除`;
}

function groupEmptyText(group: ViewerRosterGroup): string {
  if (search.value.trim()) return '没有匹配的观众';
  if (group.key === 'today') return '还没有观众数据——开启场次后弹幕与礼物会积累在这里';
  return group.key === 'week' ? '近 7 天没有其他观众' : '没有更早的观众';
}
</script>

<style scoped>
.roster {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-lg);
}

.roster-toolbar {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
}

.sort-select {
  width: 130px;
}

.search-input {
  width: 260px;
}

.sim-switch {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  font-size: var(--text-xs);
  color: var(--text-secondary);
  cursor: pointer;
}

.roster-group {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

/* 组头：12px 加粗 + 计数；今天组带主色小竖条作轻点缀，其余素色 */
.group-head {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  min-height: 24px;
}

.group-head.is-collapsed {
  cursor: pointer;
}

.head-accent {
  width: 3px;
  height: 12px;
  border-radius: 2px;
  background: var(--color-primary);
}

.head-title {
  margin: 0;
  font-size: var(--text-xs);
  font-weight: 700;
  color: var(--text-primary);
}

.head-count {
  font-size: var(--text-xs);
  font-weight: 600;
  color: var(--text-secondary);
}

.card-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 10px;
}

.viewer-card {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
  cursor: pointer;
  transition: border-color var(--transition-fast);
}

.viewer-card:hover {
  border-color: var(--color-primary);
}

.card-text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.card-name-line {
  display: flex;
  align-items: center;
  gap: var(--spacing-xs);
  min-width: 0;
}

.card-name {
  font-size: var(--text-md);
  font-weight: 600;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 模拟观众标记：与档案页对话流同款（虚线边、占位灰、透明底） */
.sim-tag {
  padding: 0 6px;
  border-radius: var(--radius-sm);
  font-size: 11px;
  color: var(--text-placeholder);
  border: 1px dashed var(--border-color-dark);
  flex-shrink: 0;
}

.card-meta {
  font-size: var(--text-xs);
  color: var(--text-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 指标段之间的 · 分隔符统一占位灰，不随前段颜色 */
.card-meta > span + span::before {
  content: '·';
  margin: 0 4px;
  color: var(--text-placeholder);
  font-weight: 400;
}

/* 有付费的金额落语义警示色并加粗，付费行为本身是稀缺信号 */
.meta-paid {
  color: var(--color-warning);
  font-weight: 650;
}

.group-empty {
  margin: 0;
  font-size: var(--text-sm);
  color: var(--text-placeholder);
}

.load-more {
  display: flex;
  justify-content: center;
  padding-top: var(--spacing-xs);
}

@media (max-width: 860px) {
  .search-input {
    width: 160px;
  }
}

@media (max-width: 480px) {
  .card-grid {
    grid-template-columns: 1fr;
  }
}
</style>
