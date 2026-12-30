<template>
  <div class="pending-page">
    <header class="page-header">
      <div class="header-left">
        <el-button class="back-btn" circle text @click="goBack">
          <el-icon><ArrowLeft /></el-icon>
        </el-button>
        <div class="heading">
          <h1 class="page-title">待确认观众</h1>
          <p class="page-subtitle">
            新出现的观众与老观众同名。昵称谁都能改，默认不按昵称自动认人（可能是改了同名的新号）；
            开了自动关联时，昵称很久没出现过或同名的老观众不止一位的也在这里——请判断是不是同一个人
            <template v-if="total > 0">（共 {{ total }} 位）</template>
          </p>
        </div>
      </div>
      <el-button type="primary" plain :loading="loading" @click="load">刷新</el-button>
    </header>

    <div v-loading="loading" class="pending-list">
      <p v-if="!loading && items.length === 0" class="empty-hint">没有待确认的观众</p>

      <article v-for="item in items" :key="item.viewer_id" class="pending-card">
        <!-- 左：新出现的这一位；右：建议并入的老观众，两边并排比对 -->
        <div class="compare">
          <div class="side">
            <span class="side-label">新出现</span>
            <div class="side-head">
              <ViewerDisc
                :viewer-id="item.viewer_id"
                :user-name="item.user_name"
                :avatar-url="item.avatar_url"
                :size="40"
              />
              <router-link :to="`/viewers/${item.viewer_id}`" class="side-name">
                {{ item.user_name || '（未留名）' }}
              </router-link>
            </div>
            <code class="mono side-id"
              >#{{ item.viewer_id }} · {{ externalId(item.account_id, item.open_id) }}</code
            >
            <span
              v-if="hasStats(item.message_count, item.interaction_count, item.paid_amount)"
              class="side-stat"
            >
              <span v-if="item.message_count > 0">发言 {{ item.message_count }}</span>
              <span v-if="item.interaction_count > 0">互动 {{ item.interaction_count }}</span>
              <span v-if="item.paid_amount > 0" class="stat-paid mono"
                >¥{{ (item.paid_amount / 1000).toFixed(2) }}</span
              >
            </span>
            <span class="side-stat">最后活跃 {{ relativeAge(item.last_active_ms) }}</span>
          </div>

          <div class="side">
            <span class="side-label">建议并入</span>
            <template v-if="item.candidate">
              <div class="side-head">
                <ViewerDisc
                  :viewer-id="item.candidate.viewer_id"
                  :user-name="item.candidate.user_name"
                  :avatar-url="item.candidate_avatar_url ?? ''"
                  :size="40"
                />
                <router-link :to="`/viewers/${item.candidate.viewer_id}`" class="side-name">
                  {{ item.candidate.user_name || '（未留名）' }}
                </router-link>
              </div>
              <code class="mono side-id">
                #{{ item.candidate.viewer_id }} ·
                {{ externalId(item.candidate_account_id, item.candidate_open_id) }}
              </code>
              <span
                v-if="
                  hasStats(
                    item.candidate_message_count,
                    item.candidate_interaction_count,
                    item.candidate_paid_amount,
                  )
                "
                class="side-stat"
              >
                <span v-if="item.candidate_message_count > 0"
                  >发言 {{ item.candidate_message_count }}</span
                >
                <span v-if="item.candidate_interaction_count > 0"
                  >互动 {{ item.candidate_interaction_count }}</span
                >
                <span v-if="item.candidate_paid_amount > 0" class="stat-paid mono"
                  >¥{{ (item.candidate_paid_amount / 1000).toFixed(2) }}</span
                >
              </span>
              <span class="side-stat">
                这个昵称上次出现 {{ relativeAge(item.candidate_name_seen_ms) }} · 最后活跃
                {{ relativeAge(item.candidate_last_active_ms) }}
              </span>
              <span v-if="item.candidate_names.length > 1" class="side-stat">
                用过的昵称：{{ item.candidate_names.join('、') }}
              </span>
            </template>
            <span v-else class="side-stat">建议并入的观众已不存在，可改选或保持新建</span>
          </div>
        </div>

        <!-- 处理：同意 = 并入建议的老观众；改选 = 并入另选的一位；保持新建 = 不是同一个人 -->
        <div class="actions">
          <el-button
            v-if="item.candidate"
            type="primary"
            size="small"
            :loading="busyId === item.viewer_id"
            @click="merge(item, item.candidate.viewer_id, item.candidate.user_name)"
          >
            是同一个人，并入
          </el-button>
          <ViewerPicker v-model="choices[item.viewer_id]" :exclude-id="item.viewer_id" />
          <el-button
            size="small"
            :disabled="choices[item.viewer_id] == null"
            :loading="busyId === item.viewer_id"
            @click="mergeChosen(item)"
          >
            改为并入所选观众
          </el-button>
          <el-button size="small" :loading="busyId === item.viewer_id" @click="keep(item)">
            不是，保持新建
          </el-button>
        </div>
      </article>
    </div>

    <el-pagination
      v-if="total > pageSize"
      class="pager"
      layout="total, prev, pager, next"
      :total="total"
      :page-size="pageSize"
      :current-page="page"
      @current-change="goToPage"
    />
  </div>
</template>

<script setup lang="ts">
/**
 * 待确认观众 —— 与老观众同名、没有自动并入的观众，由人判断是不是同一个人
 *
 * 默认不按昵称自动关联（同名新号可冒充老观众），同名的新 ID 都先进这里；
 * 配置了关联时限时，只有超出时限或同名候选不唯一的才进这里。
 *
 * 读取接口：GET /viewers/pending（每行带建议并入的老观众摘要与其用过的昵称）。
 * 处理：POST /viewers/{viewerId}/merge（同意 / 改选）与 /keep（保持新建）；
 * 合并没有一键撤销，执行前都弹确认框；处理完重新拉取列表。
 *
 * keep-alive 生命周期语义：本页被外层路由 <keep-alive> 缓存；页面自身不含
 * 持续定时器与事件订阅。切回页面时经 useRefreshOnActivate 重拉列表。
 */
import { reactive, ref } from 'vue';
import { useRouter } from 'vue-router';
import { ElMessage, ElMessageBox } from 'element-plus';
import { ArrowLeft } from '@element-plus/icons-vue';
import { viewersApi } from '@/api';
import ViewerDisc from '@/components/viewers/ViewerDisc.vue';
import ViewerPicker from '@/components/viewers/ViewerPicker.vue';
import type { PendingViewerItem } from '@/types';
import { getApiErrorMessage } from '@/utils/apiError';
import { relativeAge } from '@/utils/format';
import { usePagedList } from '@/composables/usePagedList';
import { useRefreshOnActivate } from '@/composables/useRefreshOnActivate';

const router = useRouter();
const pageSize = 20;

function goBack(): void {
  void router.push('/viewers');
}

/** 统计行是否有内容：三项全零不渲染整行（零值降权，非零数字才是视觉落点） */
function hasStats(messageCount: number, interactionCount: number, paidAmount: number): boolean {
  return messageCount > 0 || interactionCount > 0 || paidAmount > 0;
}

// 页码型分页状态机：items / total / loading / page 的接线由契约承担，失败轻提示
const { items, total, loading, page, load, goToPage } = usePagedList<PendingViewerItem>({
  fetch: async (offset, limit) => {
    const response = await viewersApi.pending({ limit, offset });
    return { items: response.data.items, total: response.data.total };
  },
  pageSize,
  onError: error => {
    ElMessage.error(getApiErrorMessage(error, '待确认观众加载失败'));
  },
});

/** 每位待确认观众"改选"时选中的目标观众 */
const choices = reactive<Record<number, number | null>>({});
/** 正在处理的待确认观众（同一时刻只处理一位，避免重复提交） */
const busyId = ref<number | null>(null);

function externalId(accountId: string | null, openId: string | null): string {
  return (
    [accountId && `账号 ${accountId}`, openId && `开放平台 ${openId}`]
      .filter(Boolean)
      .join(' / ') || '无外部 ID'
  );
}

/** 弹确认框 → 调接口 → 提示并刷新列表；用户取消时什么都不做 */
async function act(
  item: PendingViewerItem,
  confirmText: string,
  title: string,
  run: () => Promise<unknown>,
  done: string,
): Promise<void> {
  try {
    await ElMessageBox.confirm(confirmText, title, {
      confirmButtonText: '确定',
      cancelButtonText: '取消',
    });
  } catch {
    return;
  }
  busyId.value = item.viewer_id;
  try {
    await run();
    ElMessage.success(done);
    delete choices[item.viewer_id];
    await load();
  } catch (error) {
    ElMessage.error(getApiErrorMessage(error, `${title}失败`));
  } finally {
    busyId.value = null;
  }
}

function merge(item: PendingViewerItem, targetId: number, targetName: string): void {
  void act(
    item,
    `把新出现的「${item.user_name}」（#${item.viewer_id}）并入「${targetName}」（#${targetId}）？` +
      '外部 ID、计数、昵称记录与对话记录都会移过去；合并没有一键撤销，错了可在档案页取消关联。',
    '合并观众',
    () => viewersApi.merge(item.viewer_id, targetId),
    '已合并',
  );
}

function mergeChosen(item: PendingViewerItem): void {
  const targetId = choices[item.viewer_id];
  if (targetId == null) return;
  merge(item, targetId, `观众 #${targetId}`);
}

function keep(item: PendingViewerItem): void {
  void act(
    item,
    `确认「${item.user_name}」（#${item.viewer_id}）与建议的老观众不是同一个人，保持为独立观众？`,
    '保持新建',
    () => viewersApi.keepSeparate(item.viewer_id),
    '已保持为独立观众',
  );
}

// 挂载与每次切回页面（keep-alive 激活）都重拉
useRefreshOnActivate(load);
</script>

<style scoped>
.pending-page {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.page-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--spacing-md);
}

.header-left {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

/* 返回按钮：中性灰、悬停主色（同档案页头部） */
.back-btn {
  color: var(--text-secondary);
}
.back-btn:hover {
  color: var(--color-primary);
}

.heading {
  min-width: 0;
}

.page-title {
  margin: 0;
  font-size: 22px;
  font-weight: 650;
  color: var(--text-primary);
}

.page-subtitle {
  margin: 4px 0 0;
  max-width: 760px;
  font-size: 12px;
  color: var(--text-secondary);
}

.pending-list {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  min-height: 120px;
}

.pending-card {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  padding: var(--spacing-md);
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
}

.compare {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--spacing-md);
}

.side {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: var(--spacing-sm);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  background: var(--bg-hover);
}

.side-label {
  font-size: 11px;
  color: var(--text-placeholder);
}

/* 圆徽 + 名字同行（圆徽为 ViewerDisc，40px） */
.side-head {
  display: flex;
  align-items: center;
  gap: 10px;
}

.side-name {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
  text-decoration: none;
}
.side-name:hover {
  text-decoration: underline;
}

.side-id {
  font-size: 11px;
  color: var(--text-placeholder);
  word-break: break-all;
}

.side-stat {
  font-size: 12px;
  color: var(--text-secondary);
}

/* 统计行内的 · 分隔符统一占位灰 */
.side-stat > span + span::before {
  content: '·';
  margin: 0 4px;
  color: var(--text-placeholder);
}

/* 金额警示色加粗（与名册/档案页同风格） */
.stat-paid {
  font-weight: 650;
  color: var(--color-warning);
}

.actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-sm);
}

.empty-hint {
  padding: var(--spacing-lg);
  text-align: center;
  font-size: 13px;
  color: var(--text-placeholder);
}

@media (max-width: 860px) {
  .compare {
    grid-template-columns: 1fr;
  }
}
</style>
