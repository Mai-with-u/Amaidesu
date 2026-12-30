<template>
  <div class="detail-page">
    <!-- 档案头卡：左侧身份块（返回 + 圆徽 + ID 行 + 非零互动摘要），右侧活跃热力图 -->
    <header v-if="detail" class="profile-card">
      <div class="profile-cols">
        <div class="profile-main">
          <div class="identity-line">
            <el-button class="back-btn" circle text @click="goBack">
              <el-icon><ArrowLeft /></el-icon>
            </el-button>
            <!-- 圆徽头像与名册同源（viewers.avatar_url），未采集到时组件内回退首字 -->
            <ViewerDisc
              :viewer-id="detail.viewer_id"
              :user-name="detail.user_name"
              :avatar-url="detail.avatar_url"
              :size="40"
            />
            <h1 class="profile-name" :title="detail.user_name || '（未留名）'">
              {{ detail.user_name || '（未留名）' }}
            </h1>
            <el-tag v-if="detail.link_status === 'pending'" size="small" type="warning"
              >待确认</el-tag
            >
            <el-tag
              v-if="detail.forget_requested_at_ms"
              size="small"
              type="danger"
              :title="`已请求遗忘，将于下播后或 ${formatTime(detail.forget_requested_at_ms + 86_400_000)} 前删除`"
            >
              待删除
            </el-tag>
          </div>
          <p class="id-line mono" :title="detail.user_id">
            #{{ detail.viewer_id }} · {{ extIdDisplay(detail.user_id) }}
          </p>
          <p class="summary-line">
            <template v-if="hasInteraction">
              <span v-if="detail.message_count > 0">发言 {{ detail.message_count }}</span>
              <span v-if="detail.replied_count > 0">被回复 {{ detail.replied_count }}</span>
              <span v-if="detail.gift_total_count > 0" class="summary-paid"
                >礼物 {{ detail.gift_total_count }} 件</span
              >
              <span v-if="detail.sc_total_count > 0" class="summary-paid mono"
                >SC ¥{{ detail.sc_total_amount.toFixed(2) }}（{{ detail.sc_total_count }} 条）</span
              >
              <span v-if="detail.paid_count > 0" class="summary-paid mono"
                >付费 ¥{{ (detail.paid_amount / 1000).toFixed(2) }}（{{
                  detail.paid_count
                }}
                次）</span
              >
              <span v-if="detail.session_count > 0">参与 {{ detail.session_count }} 场</span>
              <span v-if="detail.first_seen_ms">首次 {{ firstSeenText }}</span>
              <span>最后活跃 {{ relativeAge(detail.last_active_ms) }}</span>
            </template>
            <span v-else>暂无互动记录</span>
          </p>
        </div>
        <!-- 热力图请求失败整块隐藏，不挡头部（heatItems 为 null 即不渲染）-->
        <ViewerActivityHeatmap v-if="heatItems !== null" class="profile-heat" :items="heatItems" />
      </div>
    </header>
    <header v-else class="profile-card">
      <div class="identity-line">
        <el-button class="back-btn" circle text @click="goBack">
          <el-icon><ArrowLeft /></el-icon>
        </el-button>
        <span class="loading-name">{{ loadError ?? '加载中…' }}</span>
      </div>
    </header>

    <!-- 身份：外部 ID / 用过的昵称 / 待确认与合并、取消关联 / 待删除撤回与删除 -->
    <ViewerIdentityCard
      v-if="detail"
      :detail="detail"
      @navigate="openViewer"
      @deleted="onViewerDeleted"
    />

    <!-- 交往时间线：对话主轴（场次分组头）+ 贡献/场次折叠区                   -->
    <section v-if="detail" class="timeline-card">
      <ViewerTimeline
        ref="timeline"
        :items="dialogueItems"
        :sessions="sessions"
        :viewer-name="detail.user_name"
        :loading="dialogueLoading"
        :exhausted="dialogueExhausted"
        :viewer-message-count="dialogueViewerCount"
        :total-message-count="detail.message_count"
        @load-earlier="loadEarlier"
      />
    </section>

    <!-- 明细折叠区：默认收起；贡献首次展开才取数（列表有最近 100 笔上限）      -->
    <el-collapse v-if="detail" v-model="openPanels" class="detail-collapse">
      <el-collapse-item name="contrib">
        <template #title>
          <span class="collapse-title">
            贡献明细（礼物 {{ detail.gift_total_count }} 件 · SC {{ detail.sc_total_count }} 条 ·
            仅列最近 100 笔）
          </span>
        </template>
        <div v-loading="contribLoading" class="contrib-wrap">
          <p class="scope-hint">明细按现存记录展示；列表计数为历史累计，含已清理的场次</p>
          <template v-if="contrib">
            <h3 class="contrib-title">
              礼物（{{ contrib.gifts.length }} 笔，共 {{ contrib.gift_total_count }} 件）
            </h3>
            <el-table
              v-if="contrib.gifts.length > 0"
              :data="contrib.gifts"
              size="small"
              stripe
              :header-cell-style="{ background: 'var(--bg-hover)', color: 'var(--text-primary)' }"
            >
              <el-table-column label="时间" width="170">
                <template #default="{ row }">
                  <span class="mono">{{ formatTime(row.timestamp_ms) }}</span>
                </template>
              </el-table-column>
              <el-table-column prop="gift_name" label="礼物" min-width="120" />
              <el-table-column prop="gift_count" label="件数" width="80" />
              <el-table-column label="金额" width="100">
                <template #default="{ row }">
                  <span class="mono">¥{{ (row.total_price / 1000).toFixed(2) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="场次" width="90">
                <template #default="{ row }">
                  <span class="mono">#{{ row.live_session_id ?? '—' }}</span>
                </template>
              </el-table-column>
            </el-table>
            <p v-else class="empty-hint">暂无礼物记录</p>

            <h3 class="contrib-title">
              醒目留言（{{ contrib.super_chats.length }} 笔，共 ¥{{
                contrib.sc_total_amount.toFixed(2)
              }}）
            </h3>
            <el-table
              v-if="contrib.super_chats.length > 0"
              :data="contrib.super_chats"
              size="small"
              stripe
              :header-cell-style="{ background: 'var(--bg-hover)', color: 'var(--text-primary)' }"
            >
              <el-table-column label="时间" width="170">
                <template #default="{ row }">
                  <span class="mono">{{ formatTime(row.timestamp_ms) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="金额" width="100">
                <template #default="{ row }">
                  <span class="mono sc-amount">¥{{ row.amount.toFixed(2) }}</span>
                </template>
              </el-table-column>
              <el-table-column prop="message" label="留言" min-width="200" />
              <el-table-column label="场次" width="90">
                <template #default="{ row }">
                  <span class="mono">#{{ row.live_session_id ?? '—' }}</span>
                </template>
              </el-table-column>
            </el-table>
            <p v-else class="empty-hint">暂无 SC 记录</p>
          </template>
        </div>
      </el-collapse-item>
      <el-collapse-item name="sessions">
        <template #title>
          <span class="collapse-title">参与场次（{{ sessions.length }} 场）</span>
        </template>
        <div v-loading="sessionsLoading" class="sessions-wrap">
          <el-table
            v-if="sessions.length > 0"
            :data="sessions"
            size="small"
            stripe
            :header-cell-style="{ background: 'var(--bg-hover)', color: 'var(--text-primary)' }"
          >
            <el-table-column label="场次" width="90">
              <template #default="{ row }">
                <span class="mono">#{{ row.live_session_id }}</span>
              </template>
            </el-table-column>
            <el-table-column label="标题" min-width="160">
              <template #default="{ row }">
                <span>{{ row.title || '（无标题）' }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="message_count" label="发言数" width="90" />
            <el-table-column label="参与时间" min-width="300">
              <template #default="{ row }">
                <span class="mono"
                  >{{ formatTime(row.first_ms) }} – {{ formatTime(row.last_ms) }}</span
                >
              </template>
            </el-table-column>
          </el-table>
          <p v-else-if="!sessionsLoading" class="empty-hint">该观众还没有参与过开启的场次</p>
        </div>
      </el-collapse-item>
    </el-collapse>
  </div>
</template>

<script setup lang="ts">
/**
 * 观众详情 —— 单观众档案：档案头卡（圆徽身份 + ID 行 + 非零互动摘要）+
 * 身份卡 + 交往时间线 + 明细折叠区
 *
 * 按内部观众 ID 定位（路由 /viewers/:viewerId）。读取接口：
 * - GET /viewers/{viewerId}：档案聚合（统计行 + 外部 ID + 用过的昵称 + 三表边界 + 贡献汇总 + 场次数）
 * - GET /viewers/{viewerId}/messages：对话批次——观众消息与主播回复按时间交织，
 *   "加载更早"以 next_before 游标向前翻，跨批按后端行 id 去重
 * - GET /viewers/{viewerId}/sessions：参与场次清单（轻量全量），供时间线的场次
 *   分组头与折叠区场次表共用
 * - GET /viewers/{viewerId}/contributions：礼物与 SC 明细（懒加载，首次展开折叠区才取数；
 *   接口有最近 100 笔上限）
 * 时间线渲染在 ViewerTimeline（气泡主轴 + 场次分组头），本页只装配数据。身份卡
 * 做完合并 / 拆分后跳到该看的观众。
 *
 * keep-alive 生命周期语义：本页被外层路由 <keep-alive> 缓存；页面自身不含持续
 * 定时器与事件订阅。挂载与每次切回页面（激活）都走同一序列：拉档案聚合与对话
 * 首批、场次清单，再把时间线滚到底部（useRefreshOnActivate）。
 */
import { computed, nextTick, ref, watch } from 'vue';
import { useRouter } from 'vue-router';
import { ArrowLeft } from '@element-plus/icons-vue';
import { viewersApi } from '@/api';
import ViewerActivityHeatmap from '@/components/viewers/ViewerActivityHeatmap.vue';
import ViewerDisc from '@/components/viewers/ViewerDisc.vue';
import ViewerIdentityCard from '@/components/viewers/ViewerIdentityCard.vue';
import ViewerTimeline from '@/components/viewers/ViewerTimeline.vue';
import { useRefreshOnActivate } from '@/composables/useRefreshOnActivate';
import { relativeAge } from '@/utils/format';
import type {
  ActivityDayPoint,
  ViewerContributions,
  ViewerDetail,
  ViewerDialogueItem,
  ViewerSessionItem,
} from '@/types';

const props = defineProps<{ viewerId: number }>();
const router = useRouter();

const detail = ref<ViewerDetail | null>(null);
const loadError = ref('');

const dialogueItems = ref<ViewerDialogueItem[]>([]);
const dialogueLoading = ref(false);
const dialogueExhausted = ref(false);
const nextBefore = ref<number | null>(null);

const sessions = ref<ViewerSessionItem[]>([]);
const sessionsLoading = ref(false);

/** 活跃热力图数据（连续序列）；取不到（请求失败）为 null，热力块整块隐藏 */
const heatItems = ref<ActivityDayPoint[] | null>(null);

const contrib = ref<ViewerContributions | null>(null);
const contribLoading = ref(false);
/** 折叠区展开状态：默认全收起；viewerId 切换时一并重置 */
const openPanels = ref<string[]>([]);

const timeline = ref<InstanceType<typeof ViewerTimeline> | null>(null);

/** 已加载批次中观众消息行数（主播回复行不计） */
const dialogueViewerCount = computed(
  () => dialogueItems.value.filter(item => item.kind === 'viewer').length,
);

/** 有没有可展示的互动计数：全零时摘要行只显示"暂无互动记录" */
const hasInteraction = computed(() => {
  const row = detail.value;
  if (!row) return false;
  return (
    row.message_count > 0 ||
    row.replied_count > 0 ||
    row.gift_total_count > 0 ||
    row.sc_total_count > 0 ||
    row.paid_count > 0 ||
    row.session_count > 0
  );
});

const firstSeenText = computed(() => {
  const ms = detail.value?.first_seen_ms;
  if (!ms) return '—';
  return new Date(ms).toLocaleDateString('zh-CN');
});

function formatTime(ms: number): string {
  return new Date(ms).toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}

function goBack(): void {
  void router.push('/viewers');
}

// 长 hex 外部 ID 对人不可读：超长截成"前 8 … 后 4"，全文悬浮可见（口径同观众列表页）
function extIdDisplay(id: string): string {
  if (!id) return '—';
  if (id.length <= 18) return id;
  return `${id.slice(0, 8)}…${id.slice(-4)}`;
}

async function loadDetail(): Promise<void> {
  detail.value = null;
  loadError.value = '';
  try {
    const response = await viewersApi.detail(props.viewerId);
    detail.value = response.data;
    // 场次清单与对话首批并行：场次组头随首批消息即可渲染；热力图失败不影响头部
    await Promise.all([loadDialogue(), loadSessions(), loadHeatmap()]);
  } catch {
    loadError.value = '观众不存在（或存储不可用）';
  }
}

/** 拉热力图逐日计数：失败置空（热力块隐藏），不打断档案加载 */
async function loadHeatmap(): Promise<void> {
  heatItems.value = null;
  try {
    const response = await viewersApi.getActivityDays(props.viewerId, { days: 90 });
    heatItems.value = response.data.items;
  } catch {
    heatItems.value = null;
  }
}

async function loadDialogue(): Promise<void> {
  dialogueLoading.value = true;
  try {
    const response = await viewersApi.messages(props.viewerId, { limit: 30 });
    mergeDialogue(response.data.items, response.data.next_before);
  } finally {
    dialogueLoading.value = false;
  }
}

async function loadEarlier(): Promise<void> {
  if (nextBefore.value == null || dialogueLoading.value) return;
  dialogueLoading.value = true;
  try {
    const response = await viewersApi.messages(props.viewerId, {
      before_timestamp_ms: nextBefore.value,
      limit: 30,
    });
    mergeDialogue(response.data.items, response.data.next_before);
  } finally {
    dialogueLoading.value = false;
  }
}

/** 批次合并到展示头部（更早的在前），按后端行 id 去重后保持时间正序 */
function mergeDialogue(items: ViewerDialogueItem[], next: number | null): void {
  const known = new Set(dialogueItems.value.map(item => item.id));
  const fresh = items.filter(item => !known.has(item.id));
  dialogueItems.value = [...fresh, ...dialogueItems.value].sort(
    (a, b) => a.timestamp_ms - b.timestamp_ms,
  );
  nextBefore.value = next;
  dialogueExhausted.value = next == null;
}

async function loadSessions(): Promise<void> {
  if (sessionsLoading.value) return;
  sessionsLoading.value = true;
  try {
    const response = await viewersApi.sessions(props.viewerId);
    sessions.value = response.data.items;
  } finally {
    sessionsLoading.value = false;
  }
}

async function loadContrib(): Promise<void> {
  if (contrib.value || contribLoading.value) return;
  contribLoading.value = true;
  try {
    const response = await viewersApi.contributions(props.viewerId);
    contrib.value = response.data;
  } finally {
    contribLoading.value = false;
  }
}

// 贡献折叠区懒加载：首次展开才取数（接口有最近 100 笔上限，不随档案预取）
watch(openPanels, panels => {
  if (panels.includes('contrib')) void loadContrib();
});

function resetAndLoad(): void {
  dialogueItems.value = [];
  dialogueExhausted.value = false;
  nextBefore.value = null;
  sessions.value = [];
  contrib.value = null;
  openPanels.value = [];
  void loadDetail();
}

watch(() => props.viewerId, resetAndLoad);

/** 身份卡处理完：换观众就跳过去，还是这一位（保持新建）就原地刷新 */
function openViewer(viewerId: number): void {
  if (viewerId === props.viewerId) {
    resetAndLoad();
    return;
  }
  void router.push(`/viewers/${viewerId}`);
}

function onViewerDeleted(): void {
  void router.push('/viewers');
}

/** 拉详情后把时间线滚到底部（最新消息）；挂载与切回页面共用同一序列 */
async function loadAndScroll(): Promise<void> {
  await loadDetail();
  await nextTick();
  timeline.value?.scrollToBottom();
}

useRefreshOnActivate(loadAndScroll);
</script>

<style scoped>
.detail-page {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

/* 档案头卡：左身份块 / 右热力图两栏，窄屏热力图换行到下方 */
.profile-card {
  padding: var(--spacing-md);
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
}

.profile-cols {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: var(--spacing-md);
}

.profile-main {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  min-width: 0;
}

.profile-heat {
  flex-shrink: 0;
}

@media (max-width: 1100px) {
  .profile-cols {
    flex-direction: column;
    align-items: flex-start;
  }
  .profile-heat {
    align-self: flex-end;
  }
}

.identity-line {
  display: flex;
  align-items: center;
  gap: 10px;
}

/* 返回按钮：中性灰、悬停主色（text 型按钮自带淡底反馈） */
.back-btn {
  color: var(--text-secondary);
}
.back-btn:hover {
  color: var(--color-primary);
}

.profile-name {
  margin: 0;
  font-size: 20px;
  font-weight: 600;
  color: var(--text-primary);
  max-width: 40%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.loading-name {
  font-size: 15px;
  color: var(--text-placeholder);
  font-weight: 400;
}

/* ID 行：11px 占位灰，全文悬浮可见 */
.id-line {
  margin: 0;
  font-size: 11px;
  color: var(--text-placeholder);
}

.summary-line {
  margin: 0;
  font-size: var(--text-sm);
  color: var(--text-secondary);
}

/* 摘要段之间的 · 分隔符统一占位灰 */
.summary-line > span + span::before {
  content: '·';
  margin: 0 6px;
  color: var(--text-placeholder);
}

/* 金额类（礼物/SC/付费）警示色加粗（与名册人卡同风格），付费行为本身是稀缺信号 */
.summary-paid {
  font-weight: 650;
  color: var(--color-warning);
}

.timeline-card {
  padding: var(--spacing-sm) var(--spacing-md) var(--spacing-md);
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
}

.detail-collapse {
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
  padding: 0 var(--spacing-md);
}

.collapse-title {
  font-size: var(--text-sm);
  font-weight: 600;
  color: var(--text-primary);
}

/* 贡献 / 场次 */

.contrib-wrap,
.sessions-wrap {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
}

.scope-hint {
  margin: 0;
  font-size: 11px;
  color: var(--text-placeholder);
}

.contrib-title {
  margin: var(--spacing-sm) 0 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.sc-amount {
  font-weight: 600;
  color: var(--color-warning, #b88230);
}

.empty-hint {
  padding: var(--spacing-lg);
  text-align: center;
  font-size: 13px;
  color: var(--text-placeholder);
  margin: 0;
}

@media (max-width: 860px) {
  .profile-name {
    max-width: 100%;
  }
}
</style>
