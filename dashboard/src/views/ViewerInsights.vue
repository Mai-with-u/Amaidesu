<template>
  <div class="insights-page">
    <!-- 页面头                                                        -->
    <header class="page-header">
      <div class="header-left">
        <h1 class="page-title">互动分析</h1>
        <p class="page-subtitle">直播间观众互动健康度 · 全量累计视角</p>
      </div>
      <div class="header-actions">
        <el-button type="primary" plain :loading="loading" @click="load">刷新</el-button>
        <el-button class="back-btn" circle text @click="goBack">
          <el-icon><ArrowLeft /></el-icon>
        </el-button>
      </div>
    </header>

    <!-- 主请求加载失败横幅：持久错误态（Top 榜两次请求按既有设计静默，不进横幅） -->
    <el-alert v-if="loadError" type="error" :title="loadError" :closable="false" show-icon />

    <template v-if="data">
      <!-- 英雄区：被回复覆盖率为主动数字，右侧三个支撑数字竖线分隔            -->
      <section class="hero-card">
        <template v-if="data.total_viewers > 0">
          <div class="hero-main">
            <span class="hero-value mono">{{ replyCoverageText }}</span>
            <div class="hero-bar-track">
              <div class="hero-bar" :style="{ width: `${replyCoveragePercent}%` }" />
            </div>
            <span class="hero-caption">被回复过的观众占比</span>
          </div>
          <div class="hero-side">
            <div class="hero-stat">
              <span class="hero-stat-value mono">{{ data.total_viewers }}</span>
              <span class="hero-stat-label">观众总数</span>
            </div>
            <div class="hero-stat">
              <span class="hero-stat-value mono">{{ activeWithinWeek }}</span>
              <span class="hero-stat-label">近 7 天活跃</span>
            </div>
            <div class="hero-stat">
              <span class="hero-stat-value mono">{{ data.gift_viewers }}</span>
              <span class="hero-stat-label">送过礼的观众</span>
            </div>
          </div>
        </template>
        <template v-else>
          <span class="hero-value mono">—</span>
          <span class="hero-caption">还没有观众数据</span>
        </template>
      </section>

      <!-- 弹幕量趋势：整宽主体卡 -->
      <section class="card">
        <div class="card-head">
          <h2 class="card-title">近 30 天弹幕量</h2>
          <span class="card-hint">按天（观众弹幕）</span>
        </div>
        <PulseChart
          :series="danmakuSeries"
          :labels="data.daily_danmaku.map(point => point.day.slice(5))"
          :height="220"
          empty-text="该区间还没有弹幕记录"
        />
      </section>

      <div class="main-grid">
        <!-- 活跃分布：按最后活跃时间分桶 -->
        <section class="card">
          <div class="card-head">
            <h2 class="card-title">活跃分布</h2>
            <span class="card-hint">按最后活跃时间分桶（互斥）</span>
          </div>
          <div class="bucket-list">
            <div v-for="bucket in buckets" :key="bucket.label" class="bucket-row">
              <span class="bucket-label">{{ bucket.label }}</span>
              <div class="bucket-bar-track">
                <div class="bucket-bar" :style="{ width: bucket.percent + '%' }" />
              </div>
              <span class="bucket-count mono">{{ bucket.value }}</span>
            </div>
          </div>
        </section>

        <!-- 礼物件数 Top 5 -->
        <section class="card">
          <div class="card-head">
            <h2 class="card-title">礼物件数 Top 5</h2>
          </div>
          <ul class="top-list">
            <li v-for="(item, index) in giftTop" :key="item.viewer_id" class="top-row">
              <span class="top-rank mono">#{{ index + 1 }}</span>
              <ViewerDisc
                :viewer-id="item.viewer_id"
                :user-name="item.user_name"
                :avatar-url="item.avatar_url"
                :size="32"
              />
              <router-link
                class="top-name"
                :to="`/viewers/${item.viewer_id}`"
                :title="item.user_name || item.user_id"
              >
                {{ item.user_name || item.user_id }}
              </router-link>
              <span class="top-value mono">{{ item.gift_count }} 件</span>
            </li>
            <li v-if="giftTop.length === 0" class="empty-hint">暂无礼物记录</li>
          </ul>
        </section>

        <!-- 被回复 Top 5 -->
        <section class="card">
          <div class="card-head">
            <h2 class="card-title">被回复 Top 5</h2>
            <span class="card-hint">主播回应最多的观众</span>
          </div>
          <ul class="top-list">
            <li v-for="(item, index) in repliedTop" :key="item.viewer_id" class="top-row">
              <span class="top-rank mono">#{{ index + 1 }}</span>
              <ViewerDisc
                :viewer-id="item.viewer_id"
                :user-name="item.user_name"
                :avatar-url="item.avatar_url"
                :size="32"
              />
              <router-link
                class="top-name"
                :to="`/viewers/${item.viewer_id}`"
                :title="item.user_name || item.user_id"
              >
                {{ item.user_name || item.user_id }}
              </router-link>
              <span class="top-value mono">{{ item.replied_count }} 次</span>
            </li>
            <li v-if="repliedTop.length === 0" class="empty-hint">暂无回复记录</li>
          </ul>
        </section>
      </div>
    </template>
    <p v-else-if="!loading && !loadError" class="empty-hint">互动数据不可用（存储未装配？）</p>
  </div>
</template>

<script setup lang="ts">
/**
 * 互动分析 —— 观众互动健康度聚合
 *
 * 读取接口：GET /viewers/insights（活跃分桶 + 回复覆盖 + 按天弹幕量）+
 * 两次 GET /viewers 排序取 Top 榜。礼物维度以件数计（礼物事件无金额）；
 * SC 金额无 viewers 表聚合维度，故 Top 榜取"礼物件数 / 被回复"两维。
 *
 * 两条口径：弹幕量回看天数固定 30 天——页头的 7/30/90 天下拉是假维度（只影响
 * 弹幕图柱数，不改变任何聚合卡），已删；Top 榜请求带 exclude_simulated=true，
 * 模拟数据不占真实互动榜位。
 *
 * keep-alive 生命周期语义：本页被外层路由 <keep-alive> 缓存；页面自身不含
 * 持续定时器与事件订阅。切回页面时经 useRefreshOnActivate 重拉聚合与 Top 榜。
 */
import { computed, ref } from 'vue';
import { useRouter } from 'vue-router';
import { ArrowLeft } from '@element-plus/icons-vue';
import { viewersApi } from '@/api';
import PulseChart from '@/components/dashboard/PulseChart.vue';
import type { PulseSeries } from '@/components/dashboard/PulseChart.vue';
import ViewerDisc from '@/components/viewers/ViewerDisc.vue';
import { useChartPalette } from '@/composables/useECharts';
import { useRefreshOnActivate } from '@/composables/useRefreshOnActivate';
import { getApiErrorMessage } from '@/utils/apiError';
import type { ViewerInsights, ViewerListItem } from '@/types';

const router = useRouter();

const loading = ref(false);
const loadError = ref('');
const data = ref<ViewerInsights | null>(null);
const giftTop = ref<ViewerListItem[]>([]);
const repliedTop = ref<ViewerListItem[]>([]);

function goBack(): void {
  void router.push('/viewers');
}

const activeWithinWeek = computed(
  () => (data.value?.active_today ?? 0) + (data.value?.active_week ?? 0),
);

/** 被回复覆盖率（百分比整数，四舍五入） */
const replyCoveragePercent = computed(() => {
  const insights = data.value;
  if (!insights || insights.total_viewers === 0) return 0;
  return Math.round(
    ((insights.total_viewers - insights.never_replied) / insights.total_viewers) * 100,
  );
});

const replyCoverageText = computed(() =>
  data.value && data.value.total_viewers > 0 ? `${replyCoveragePercent.value}%` : '—',
);

const buckets = computed(() => {
  const insights = data.value;
  if (!insights) return [];
  const rows = [
    { label: '今天', value: insights.active_today },
    { label: '近 7 天', value: insights.active_week },
    { label: '近 30 天', value: insights.active_month },
    { label: '更早', value: insights.active_older },
  ];
  const max = Math.max(1, ...rows.map(row => row.value));
  return rows.map(row => ({ ...row, percent: (row.value / max) * 100 }));
});

// 柱色经 palette 运行时取值：canvas 不解析 CSS 变量（直传 var() 会画成黑色）
const chartPalette = useChartPalette();

const danmakuSeries = computed<PulseSeries[]>(() => [
  {
    label: '弹幕',
    color: chartPalette.value.primaryColor,
    values: data.value?.daily_danmaku.map(p => p.count) ?? [],
  },
]);

async function load(): Promise<void> {
  loading.value = true;
  loadError.value = '';
  try {
    const [insightsResp, giftResp, repliedResp] = await Promise.allSettled([
      // 天数口径固定 30 天（与弹幕量卡副题一致）
      viewersApi.insights({ days: 30 }),
      // Top 榜排除模拟观众：模拟数据不应占真实互动榜位
      viewersApi.list({ order_by: 'gift_count', limit: 5, exclude_simulated: true }),
      viewersApi.list({ order_by: 'replied_count', limit: 5, exclude_simulated: true }),
    ]);
    // 主请求失败即整页错误态；Top 榜两次请求是次要数据，按既有设计静默
    if (insightsResp.status === 'fulfilled') data.value = insightsResp.value.data;
    else loadError.value = getApiErrorMessage(insightsResp.reason, '互动分析加载失败');
    if (giftResp.status === 'fulfilled') giftTop.value = giftResp.value.data.items;
    if (repliedResp.status === 'fulfilled') repliedTop.value = repliedResp.value.data.items;
  } finally {
    loading.value = false;
  }
}

// 挂载与每次切回页面（keep-alive 激活）都重拉
useRefreshOnActivate(load);
</script>

<style scoped>
.insights-page {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.page-header {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: var(--spacing-md);
}

.page-title {
  margin: 0;
  font-size: 22px;
  font-weight: 650;
  color: var(--text-primary);
}

.page-subtitle {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--text-secondary);
}

.header-actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

/* 返回按钮：中性灰、悬停主色（同观众域其他页头） */
.back-btn {
  color: var(--text-secondary);
}
.back-btn:hover {
  color: var(--color-primary);
}

/* 英雄区：主数字 + 细进度条在左，支撑数字竖线分隔在右 */
.hero-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-lg);
  padding: var(--spacing-lg);
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
}

.hero-main {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  min-width: 200px;
}

.hero-value {
  font-size: 48px;
  font-weight: 700;
  line-height: 1.1;
  color: var(--color-primary);
}

.hero-bar-track {
  width: 200px;
  max-width: 100%;
  height: 8px;
  border-radius: 4px;
  background: var(--bg-hover);
  overflow: hidden;
}

.hero-bar {
  height: 100%;
  border-radius: 4px;
  background: var(--color-primary);
  transition: width var(--transition-normal);
}

.hero-caption {
  font-size: var(--text-xs);
  color: var(--text-secondary);
}

.hero-side {
  display: flex;
}

.hero-stat {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 0 var(--spacing-lg);
}

.hero-stat + .hero-stat {
  border-left: 1px solid var(--border-color-light);
}

.hero-stat:first-child {
  padding-left: 0;
}

.hero-stat-value {
  font-size: 20px;
  font-weight: 650;
  color: var(--text-primary);
}

.hero-stat-label {
  font-size: 11px;
  color: var(--text-secondary);
}

.card {
  padding: var(--spacing-md);
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
}

.card-head {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-sm);
  margin-bottom: var(--spacing-sm);
}

.card-title {
  margin: 0;
  font-size: 13px;
  font-weight: 700;
  color: var(--text-primary);
}

.card-hint {
  font-size: 11px;
  color: var(--text-placeholder);
}

.main-grid {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: var(--spacing-sm);
  align-items: start;
}

/* 活跃分桶条形 */

.bucket-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.bucket-row {
  display: grid;
  grid-template-columns: 64px 1fr 48px;
  align-items: center;
  gap: var(--spacing-sm);
}

.bucket-label {
  font-size: 12px;
  color: var(--text-secondary);
}

.bucket-bar-track {
  height: 12px;
  border-radius: 6px;
  background: var(--bg-hover);
  overflow: hidden;
}

.bucket-bar {
  height: 100%;
  border-radius: 6px;
  background: var(--color-primary);
  opacity: 0.75;
  transition: width var(--transition-normal);
}

.bucket-count {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
  text-align: right;
}

/* Top 榜（身份语言：名次 + 圆徽 + 名字 + 右对齐数值） */

.top-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.top-row {
  display: grid;
  grid-template-columns: 30px 32px 1fr auto;
  align-items: center;
  gap: var(--spacing-sm);
}

.top-rank {
  font-size: 11px;
  color: var(--text-placeholder);
}

.top-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
  text-decoration: none;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.top-name:hover {
  color: var(--color-primary);
}

.top-value {
  font-size: 12px;
  color: var(--text-secondary);
}

.empty-hint {
  padding: var(--spacing-lg);
  text-align: center;
  font-size: 13px;
  color: var(--text-placeholder);
  margin: 0;
  list-style: none;
}

@media (max-width: 1100px) {
  .main-grid {
    grid-template-columns: 1fr;
  }
}
</style>
