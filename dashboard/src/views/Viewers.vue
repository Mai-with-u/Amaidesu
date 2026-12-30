<template>
  <div class="viewers-page">
    <!-- 页面头：身份 + 总数/今日活跃 + 视图切换 + 管理入口                          -->
    <header class="page-header">
      <div class="header-left">
        <h1 class="page-title">观众</h1>
        <p class="page-subtitle">
          谁在看直播
          <template v-if="headerTotal !== null && headerTotal > 0">
            · 共 {{ headerTotal }} 位</template
          >
          <!-- 今日活跃取自互动分析聚合，取不到（接口失败）就不显示这一段 -->
          <template v-if="insightsTodayCount !== null">
            · 今日活跃 {{ insightsTodayCount }}</template
          >
          <span class="scope-note">计数为历史累计，含已清理的场次</span>
        </p>
      </div>
      <div class="header-actions">
        <!-- 视图分段控件：名册 / 表格。视图与排序是两个正交维度，排序在名册工具条 -->
        <el-radio-group v-model="viewMode">
          <el-radio-button label="roster">名册</el-radio-button>
          <el-radio-button label="flat">表格</el-radio-button>
        </el-radio-group>
        <!-- 工作队列与常用导航直接可见：有待办时数量跟在按钮文字后，为 0 时不显示"（0）" -->
        <el-button plain @click="router.push('/viewers/pending')">
          待确认观众<template v-if="pendingTotal > 0">（{{ pendingTotal }}）</template>
        </el-button>
        <el-button plain @click="router.push('/viewers/insights')">互动分析</el-button>
        <!-- 低频但无害的入口同样平铺，省一次下拉点击 -->
        <el-button plain @click="forgetDialogVisible = true">
          不记录名单<template v-if="forgetCount > 0">（{{ forgetCount }}）</template>
        </el-button>
        <el-button type="primary" plain :loading="headerLoading" @click="load">刷新</el-button>
      </div>
    </header>

    <!-- 主列表加载失败横幅：持久错误态（浮层提示会消失，横幅在用户重试成功前一直在） -->
    <el-alert v-if="loadError" type="error" :title="loadError" :closable="false" show-icon />

    <!-- 名册默认视图：数据装配在本页，卡片网格与交互在 ViewersRoster              -->
    <ViewersRoster
      v-if="viewMode === 'roster'"
      v-model:search="searchText"
      v-model:show-simulated="showSimulated"
      v-model:sort="rosterSort"
      :groups="rosterGroupVms"
      @expand="expandRosterGroup"
      @load-more="loadRosterPage"
      @open="goDetail"
    />

    <!-- 展平视图：现有表格原样保留（列 / 列头排序 / 活跃过滤 / 分页），作数值对比   -->
    <template v-else>
      <div class="toolbar">
        <el-input
          v-model="searchText"
          class="search-input"
          placeholder="搜索昵称或外部 ID"
          clearable
          :prefix-icon="Search"
        />
        <el-radio-group v-model="activeWithin">
          <el-radio-button label="all">全部</el-radio-button>
          <el-radio-button label="today">今日活跃</el-radio-button>
          <el-radio-button label="week">近7天活跃</el-radio-button>
        </el-radio-group>
        <!-- 模拟观众开关与名册工具条同一状态（showSimulated），两视图数据口径一致 -->
        <label class="sim-switch">
          <el-switch v-model="showSimulated" />
          <span>显示模拟观众</span>
        </label>
      </div>

      <section class="table-card">
        <el-table
          v-loading="loading"
          :data="items"
          stripe
          style="width: 100%"
          :header-cell-style="{ background: 'var(--bg-hover)', color: 'var(--text-primary)' }"
          :default-sort="{ prop: 'message_count', order: 'descending' }"
          @row-click="goDetail"
          @sort-change="onSortChange"
        >
          <el-table-column label="昵称" min-width="180">
            <template #default="{ row }">
              <div class="identity">
                <!-- 首字圆徽：有头像图床链接时显示圆形头像图（加载失败本会话内回退首字）；
                     色相按观众 ID 从既有色板轮转；角标 = 活跃档位 -->
                <span
                  class="disc"
                  :class="discClass(row.viewer_id)"
                  :title="activityLabel(row.last_active_ms)"
                >
                  <!-- referrerpolicy 去来源加载：B站图床对带来源 Referer 的外站请求返回 403，不带才放行 -->
                  <img
                    v-if="row.avatar_url && !avatarFailed.has(row.viewer_id)"
                    class="disc-img"
                    :src="row.avatar_url"
                    :alt="row.user_name"
                    referrerpolicy="no-referrer"
                    @error="onAvatarError(row.viewer_id)"
                  />
                  <template v-else>{{ discChar(row.user_name) }}</template>
                  <span class="dot" :class="`dot-${activityTier(row.last_active_ms)}`" />
                </span>
                <span class="name-cell" :title="row.user_name || '（未留名）'">
                  {{ row.user_name || '（未留名）' }}
                </span>
                <span v-if="row.simulated" class="sim-tag">模拟</span>
                <el-tag
                  v-if="row.link_status === 'pending'"
                  size="small"
                  type="warning"
                  class="pending-tag"
                >
                  待确认
                </el-tag>
                <el-tag
                  v-if="row.forget_requested_at_ms"
                  size="small"
                  type="danger"
                  class="pending-tag"
                  :title="`已请求遗忘，将于下播后或 ${formatTime(row.forget_requested_at_ms + 86_400_000)} 前删除`"
                >
                  待删除
                </el-tag>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="外部 ID" width="140">
            <template #default="{ row }">
              <code class="mono id-cell" :title="row.user_id">{{ extIdDisplay(row.user_id) }}</code>
            </template>
          </el-table-column>
          <el-table-column label="场次" width="64">
            <template #default="{ row }">
              <span
                :class="{ 'num-dim': !row.sessions_count }"
                :title="`来过 ${row.sessions_count ?? 0} 场正式直播`"
              >
                {{ row.sessions_count ?? 0 }}
              </span>
            </template>
          </el-table-column>
          <el-table-column prop="message_count" label="发言" width="72" sortable="custom">
            <template #default="{ row }">
              <span :class="{ 'num-dim': !row.message_count }">{{ row.message_count }}</span>
            </template>
          </el-table-column>
          <el-table-column prop="gift_count" label="礼物" width="72" sortable="custom">
            <template #default="{ row }">
              <span :class="{ 'num-dim': !row.gift_count }">{{ row.gift_count }}</span>
            </template>
          </el-table-column>
          <el-table-column prop="replied_count" label="被回复" width="80" sortable="custom">
            <template #default="{ row }">
              <span :class="{ 'num-dim': !row.replied_count }">{{ row.replied_count }}</span>
            </template>
          </el-table-column>
          <el-table-column prop="interaction_count" label="互动" width="72" sortable="custom">
            <template #default="{ row }">
              <span :class="{ 'num-dim': !row.interaction_count }">{{
                row.interaction_count
              }}</span>
            </template>
          </el-table-column>
          <el-table-column
            prop="paid_amount"
            label="付费金额"
            width="104"
            sortable="custom"
            align="right"
          >
            <template #default="{ row }">
              <span
                class="mono"
                :class="row.paid_amount > 0 ? 'paid-strong' : 'num-dim'"
                :title="`${row.paid_count} 次付费（礼物+SC+上舰）`"
              >
                ¥{{ (row.paid_amount / 1000).toFixed(2) }}
              </span>
            </template>
          </el-table-column>
          <el-table-column prop="last_active_ms" label="最后活跃" width="130" sortable="custom">
            <template #default="{ row }">
              <span :title="formatTime(row.last_active_ms)">{{
                relativeAge(row.last_active_ms)
              }}</span>
            </template>
          </el-table-column>
          <el-table-column label="" width="64" align="right">
            <template #default>
              <el-button link size="small" type="primary">详情</el-button>
            </template>
          </el-table-column>
        </el-table>

        <div v-if="!loading && !loadError && items.length === 0" class="empty-hint">
          {{ emptyText }}
        </div>
      </section>

      <el-pagination
        v-if="total > pageSize"
        class="pager"
        layout="total, prev, pager, next"
        :total="total"
        :page-size="pageSize"
        :current-page="page"
        @current-change="goToPage"
      />
    </template>

    <!-- 不记录名单管理弹窗：仅展示总条数（不保存明文 ID），支持按外部 ID 解除 -->
    <el-dialog v-model="forgetDialogVisible" title="不记录名单" width="460px">
      <div class="forget-dialog-body">
        <p class="forget-desc">
          当前不记录名单共有 <strong>{{ forgetCount }}</strong> 条外部 ID 摘要（数据库不保存明文外部
          ID）。若观众请求恢复记录，请输入其平台外部 ID 解除限制；已删除的历史数据无法恢复。
        </p>
        <div class="forget-form">
          <el-select v-model="unblockIdKind" style="width: 130px">
            <el-option label="账号 ID" value="account" />
            <el-option label="开放平台 ID" value="open" />
          </el-select>
          <el-input
            v-model="unblockExternalId"
            placeholder="输入外部 ID（如 B 站 uid 或 open_id）"
            clearable
          />
          <el-button
            type="primary"
            :loading="unblockBusy"
            :disabled="!unblockExternalId.trim()"
            @click="submitUnblock"
          >
            解除
          </el-button>
        </div>
      </div>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
/**
 * 观众页 —— 名册（默认）与展平表格双视图的跨场次观众检索入口
 *
 * 名册视图：按活跃分档（今天来了 / 近 7 天 / 更早）分组的卡片网格，数据装配在
 * 本页、渲染在 ViewersRoster。今天 / 近 7 天两组默认展开（分别用 today / week
 * 过滤逐页拉取，"加载更多"追加）；更早组默认折叠，展开后不带过滤逐页拉取
 * （组内还没翻出本档卡片时自动续页），行在前端按活跃档位分拣
 * 归组、按观众 ID 去重。组内卡片按名册工具条的排序下拉排序（默认按最近活跃；
 * 分组档位本身固定按活跃，与排序正交），排序变化保留展开态整册重拉。各组计数
 * 由三路并发的 total 推导（今天组=today total，近 7 天=week−today，
 * 更早=all−week），任一路取不到显示省略号。
 *
 * 展平视图：现有 el-table 原样保留（默认按发言降序、列头排序 / 活跃过滤 /
 * 分页），头部"名册 / 表格"分段控件切换。搜索 250ms 防抖两视图共用；活跃时段 /
 * 排序 / 分页都由服务端完成，排序取后端白名单列。
 *
 * "显示模拟观众"开关管整页两种视图（名册与展平工具条各有一个控件、同一状态）：
 * 关闭时所有列表请求带 exclude_simulated=true，保证两视图同一数据口径。
 *
 * 读取接口：GET /viewers（viewers 表，StorageRecorder 直写的跨场计数）。点卡或
 * 点行按内部观众 ID 进入 /viewers/:viewerId 档案页。头部"今日活跃"取
 * GET /viewers/insights 的 active_today，失败不显示；页头"待确认观众 / 不记录
 * 名单"按钮直接可见、数量为 0 时不显示"（0）"，计数取不到不影响页面。
 *
 * keep-alive 生命周期语义：本页被外层路由 <keep-alive> 缓存；页面自身不含持续
 * 定时器与事件订阅，搜索防抖的定时器不随失活暂停（与既有行为一致）。切回页面时
 * 经 useRefreshOnActivate 重拉当前视图与头部计数。
 */
import { computed, reactive, ref, watch } from 'vue';
import { useRouter } from 'vue-router';
import { ElMessage } from 'element-plus';
import { Search } from '@element-plus/icons-vue';
import { viewersApi } from '@/api';
import type { ViewerListItem } from '@/types';
import { getApiErrorMessage } from '@/utils/apiError';
import { formatDateTimeCn as formatTime, relativeAge } from '@/utils/format';
import { usePagedList } from '@/composables/usePagedList';
import { useDebounceFn } from '@/composables/useDebounceFn';
import { useRefreshOnActivate } from '@/composables/useRefreshOnActivate';
import ViewersRoster, {
  type RosterSort,
  type ViewerRosterGroup,
} from '@/components/viewers/ViewersRoster.vue';

type ViewMode = 'roster' | 'flat';
type RosterKey = ViewerRosterGroup['key'];

// 名册组内排序键 → 服务端 order_by 白名单列（分组档位固定按活跃，与排序正交）
const ROSTER_SORT_COLUMNS: Record<RosterSort, string> = {
  last_active: 'last_active_ms',
  message: 'message_count',
  gift: 'gift_count',
  paid: 'paid_amount',
};

// 名册各组的服务端活跃过滤：今天组过滤今日，近 7 天组过滤近 7 天，更早组不带过滤
const GROUP_ACTIVE_WITHIN: Record<RosterKey, 'today' | 'week' | undefined> = {
  today: 'today',
  week: 'week',
  older: undefined,
};

const ROSTER_GROUP_TITLES: Record<RosterKey, string> = {
  today: '今天来了',
  week: '近 7 天',
  older: '更早',
};

const router = useRouter();

const searchText = ref('');
const showSimulated = ref(false);
const activeWithin = ref<'all' | 'today' | 'week'>('all');
const viewMode = ref<ViewMode>('roster');
const rosterSort = ref<RosterSort>('last_active');
const sortState = ref<{ by: string; dir: 'ASC' | 'DESC' }>({ by: 'message_count', dir: 'DESC' });
const pageSize = 20;
const ROSTER_PAGE_SIZE = 20;
const loadError = ref('');

// -------------------- 展平视图（数值对比）--------------------

// 页码型分页状态机：items / total / loading / page 的接线与并发收敛由契约承担
const list = usePagedList<ViewerListItem>({
  fetch: async (offset, limit) => {
    const response = await viewersApi.list({
      search: searchText.value.trim() || undefined,
      order_by: sortState.value.by,
      order_dir: sortState.value.dir,
      active_within: activeWithin.value === 'all' ? undefined : activeWithin.value,
      exclude_simulated: showSimulated.value ? undefined : true,
      limit,
      offset,
    });
    return { items: response.data.items, total: response.data.total };
  },
  pageSize,
  onError: error => {
    loadError.value = getApiErrorMessage(error, '观众列表加载失败');
  },
});
const { items, total, loading, page, goToPage } = list;

const emptyText = computed(() =>
  activeWithin.value === 'all' && !searchText.value
    ? '还没有观众数据——开启场次后弹幕与礼物会积累在这里'
    : '没有匹配的观众',
);

// 列头排序：升 / 降由服务端执行；第三次点击（order 为空）回到默认按发言降序
function onSortChange({
  prop,
  order,
}: {
  prop: string;
  order: 'ascending' | 'descending' | null;
}): void {
  if (!prop || !order) {
    sortState.value = { by: 'message_count', dir: 'DESC' };
  } else {
    sortState.value = { by: prop, dir: order === 'ascending' ? 'ASC' : 'DESC' };
  }
  page.value = 1;
  void load();
}

// -------------------- 名册视图（默认）--------------------

interface RosterGroupState {
  items: ViewerListItem[];
  /** 本组自己的查询已拉取的行数（含被分拣到其他组的行），翻页偏移用 */
  fetched: number;
  /** 本组查询的 total；未拉到过为 null */
  queryTotal: number | null;
  expanded: boolean;
  loading: boolean;
}

const rosterGroups = reactive<Record<RosterKey, RosterGroupState>>({
  today: { items: [], fetched: 0, queryTotal: null, expanded: true, loading: false },
  week: { items: [], fetched: 0, queryTotal: null, expanded: false, loading: false },
  older: { items: [], fetched: 0, queryTotal: null, expanded: false, loading: false },
});

// 三路并发计数（today / week / all 的 total），各组计数由两两相减推导
const rosterTotals = reactive<{ today: number | null; week: number | null; all: number | null }>({
  today: null,
  week: null,
  all: null,
});
const rosterCountsLoading = ref(false);

// 已进名册的观众 ID：近 7 天 / 更早组的查询会翻出今天档的行，按 ID 去重防同人重复出卡
const rosterSeenIds = ref(new Set<number>());

// 名册代序：整册重载时递增，迟到的旧分页响应不写进新名册
let rosterSeq = 0;

/** 三组卡片视图模型的装配：计数两两相减，任一底数取不到就显示省略号 */
const rosterGroupVms = computed<ViewerRosterGroup[]>(() => {
  const { today, week, all } = rosterTotals;
  const counts: Record<RosterKey, number | null> = {
    today,
    week: today !== null && week !== null ? Math.max(0, week - today) : null,
    older: week !== null && all !== null ? Math.max(0, all - week) : null,
  };
  return (Object.keys(rosterGroups) as RosterKey[]).map(key => {
    const group = rosterGroups[key];
    return {
      key,
      title: ROSTER_GROUP_TITLES[key],
      count: counts[key],
      expanded: group.expanded,
      loading: group.loading,
      exhausted: group.queryTotal !== null && group.fetched >= group.queryTotal,
      items: group.items,
    };
  });
});

/** 名册请求公共参数：按名册工具条所选排序键倒序，开关关闭时排除模拟观众 */
function rosterParams(extra: {
  active_within?: 'today' | 'week';
  limit: number;
  offset: number;
}): Parameters<typeof viewersApi.list>[0] {
  return {
    search: searchText.value.trim() || undefined,
    order_by: ROSTER_SORT_COLUMNS[rosterSort.value],
    order_dir: 'DESC',
    exclude_simulated: showSimulated.value ? undefined : true,
    ...extra,
  };
}

/** 一页行按活跃档位分拣归组（按观众 ID 去重）；过期响应整批丢弃 */
function ingestRosterRows(key: RosterKey, rows: ViewerListItem[], gen: number): void {
  if (gen !== rosterSeq) return;
  for (const row of rows) {
    const target = activityTier(row.last_active_ms);
    if (rosterSeenIds.value.has(row.viewer_id)) continue;
    rosterSeenIds.value.add(row.viewer_id);
    rosterGroups[target].items.push(row);
  }
  rosterGroups[key].fetched += rows.length;
}

/** 拉某组的下一页（每页 20，"加载更多"追加，取尽为止）；loading 贯穿本次调用的全部续页 */
async function loadRosterPage(key: RosterKey): Promise<void> {
  const group = rosterGroups[key];
  if (group.loading || (group.queryTotal !== null && group.fetched >= group.queryTotal)) return;
  const gen = rosterSeq;
  group.loading = true;
  try {
    while (gen === rosterSeq) {
      if (group.queryTotal !== null && group.fetched >= group.queryTotal) break;
      const response = await viewersApi.list(
        rosterParams({
          active_within: GROUP_ACTIVE_WITHIN[key],
          limit: ROSTER_PAGE_SIZE,
          offset: group.fetched,
        }),
      );
      if (gen !== rosterSeq) return;
      ingestRosterRows(key, response.data.items, gen);
      group.queryTotal = response.data.total;
      // 组内还没翻出本档卡片就自动续拉：尾部组（近 7 天 / 更早）的第一页常全是
      // 今天档行、被分拣去重归上方组，不续拉会出现"0 卡空态与组计数"的自相矛盾；
      // 空页视为翻尽，防异常响应导致空转。续页受 queryTotal 封顶
      if (response.data.items.length === 0 || group.items.length > 0) break;
    }
  } catch (error) {
    if (gen === rosterSeq) loadError.value = getApiErrorMessage(error, '观众列表加载失败');
  } finally {
    if (gen === rosterSeq) group.loading = false;
  }
}

/** 三路并发取 total（today / week / all），单路失败置 null（对应组计数显示省略号） */
async function loadRosterCounts(): Promise<void> {
  rosterCountsLoading.value = true;
  const base = {
    search: searchText.value.trim() || undefined,
    order_by: ROSTER_SORT_COLUMNS[rosterSort.value],
    order_dir: 'DESC' as const,
    exclude_simulated: showSimulated.value ? undefined : true,
    limit: 1,
    offset: 0,
  };
  const [today, week, all] = await Promise.allSettled([
    viewersApi.list({ ...base, active_within: 'today' }),
    viewersApi.list({ ...base, active_within: 'week' }),
    viewersApi.list(base),
  ]);
  rosterTotals.today = today.status === 'fulfilled' ? today.value.data.total : null;
  rosterTotals.week = week.status === 'fulfilled' ? week.value.data.total : null;
  rosterTotals.all = all.status === 'fulfilled' ? all.value.data.total : null;
  rosterCountsLoading.value = false;
}

/** 整册重置：今天 / 近 7 天组默认展开，更早组折叠（累计名单走检索），缓存与计数清零 */
function resetRosterGroups(): void {
  for (const key of Object.keys(rosterGroups) as RosterKey[]) {
    const group = rosterGroups[key];
    group.items = [];
    group.fetched = 0;
    group.queryTotal = null;
    group.loading = false;
    group.expanded = key !== 'older';
  }
  rosterTotals.today = null;
  rosterTotals.week = null;
  rosterTotals.all = null;
  rosterSeenIds.value = new Set();
}

async function loadRoster(): Promise<void> {
  rosterSeq += 1;
  resetRosterGroups();
  // 两个默认展开的组并发拉首页；week 组首页全是今日档行时自动续页出本档卡
  await Promise.all([loadRosterCounts(), loadRosterPage('today'), loadRosterPage('week')]);
}

/** 排序变化的名册重拉：保留各组展开态，行缓存与计数清零后按展开组重拉 */
async function reloadRosterSort(): Promise<void> {
  rosterSeq += 1;
  for (const key of Object.keys(rosterGroups) as RosterKey[]) {
    const group = rosterGroups[key];
    group.items = [];
    group.fetched = 0;
    group.queryTotal = null;
    group.loading = false;
  }
  rosterTotals.today = null;
  rosterTotals.week = null;
  rosterTotals.all = null;
  rosterSeenIds.value = new Set();
  const loads = [loadRosterCounts()];
  for (const key of Object.keys(rosterGroups) as RosterKey[]) {
    if (rosterGroups[key].expanded) loads.push(loadRosterPage(key));
  }
  await Promise.all(loads);
}

/** 折叠组展开：首次展开即拉首页；已展开的组重复触发不动 */
function expandRosterGroup(key: RosterKey): void {
  const group = rosterGroups[key];
  if (group.expanded) return;
  group.expanded = true;
  if (group.fetched === 0) void loadRosterPage(key);
}

// -------------------- 头部计数与整页刷新 --------------------

const pendingTotal = ref(0);
const forgetCount = ref(0);
const insightsTodayCount = ref<number | null>(null);
const forgetDialogVisible = ref(false);
const unblockIdKind = ref<'account' | 'open'>('account');
const unblockExternalId = ref('');
const unblockBusy = ref(false);

// 页头"共 X 位"：名册取无过滤 total，展平取当前过滤的 total（取不到不显示该段）
const headerTotal = computed<number | null>(() =>
  viewMode.value === 'roster' ? rosterTotals.all : total.value,
);

const headerLoading = computed<boolean>(() => {
  if (viewMode.value === 'roster') {
    return (
      rosterCountsLoading.value ||
      (Object.keys(rosterGroups) as RosterKey[]).some(key => rosterGroups[key].loading)
    );
  }
  return loading.value;
});

/** 头部三个次要计数：只用于副标题与"更多"菜单徽标，取不到不影响页面 */
async function loadHeaderCounts(): Promise<void> {
  try {
    pendingTotal.value = (await viewersApi.pending({ limit: 1 })).data.total;
  } catch {
    pendingTotal.value = 0;
  }
  try {
    forgetCount.value = (await viewersApi.getForgetListCount()).data.count;
  } catch {
    forgetCount.value = 0;
  }
  try {
    insightsTodayCount.value = (await viewersApi.insights({ days: 1 })).data.active_today;
  } catch {
    insightsTodayCount.value = null;
  }
}

/** 当前视图的整页刷新：名册整册重拉，展平拉当前页；头部计数一并刷新 */
async function load(): Promise<void> {
  loadError.value = '';
  await Promise.all(
    viewMode.value === 'roster'
      ? [loadRoster(), loadHeaderCounts()]
      : [list.load(), loadHeaderCounts()],
  );
}

/** 视图分段控件切换：当前视图整页重拉（进入表格不强制换排序列，列头排序照旧） */
watch(viewMode, () => {
  void load();
});

/** 名册工具条排序变化：整册重拉，展开态保留（排序不丢用户展开的组） */
watch(rosterSort, () => {
  void reloadRosterSort();
});

async function submitUnblock(): Promise<void> {
  const extId = unblockExternalId.value.trim();
  if (!extId) return;
  unblockBusy.value = true;
  try {
    const res = await viewersApi.removeFromForgetList(unblockIdKind.value, extId);
    forgetCount.value = res.data.count;
    if (res.data.removed) {
      ElMessage.success('已从不记录名单解除，后续发言将恢复正常记录');
      unblockExternalId.value = '';
      void load();
    } else {
      ElMessage.info('该外部 ID 不在不记录名单中');
    }
  } catch (error) {
    ElMessage.error(getApiErrorMessage(error, '解除不记录名单失败'));
  } finally {
    unblockBusy.value = false;
  }
}

function goDetail(row: ViewerListItem): void {
  void router.push(`/viewers/${row.viewer_id}`);
}

// 搜索防抖：停顿 250ms 再请求（两视图共用）；过滤与开关变化即时刷新并回到第一页
const debouncedSearch = useDebounceFn(() => {
  page.value = 1;
  void load();
}, 250);
watch(searchText, () => {
  debouncedSearch();
});
watch(activeWithin, () => {
  page.value = 1;
  void load();
});
watch(showSimulated, () => {
  void load();
});

// -------------------- 展平视图的展示辅助 --------------------

// 头像加载失败的观众 ID：本会话内不再尝试，回退首字圆徽
const avatarFailed = ref(new Set<number>());

function onAvatarError(viewerId: number): void {
  avatarFailed.value.add(viewerId);
}

// 长 hex 外部 ID 对人不可读：超长截成“前 8 … 后 4”，全文悬浮可见
function extIdDisplay(id: string): string {
  if (!id) return '—';
  if (id.length <= 18) return id;
  return `${id.slice(0, 8)}…${id.slice(-4)}`;
}

// 圆徽取昵称首字（按码点切，兼容 emoji 昵称）；未留名用问号
function discChar(name: string): string {
  const first = Array.from((name || '').trim())[0];
  return first ?? '？';
}

// 圆徽底色按观众 ID 从既有色板轮转（5 组 -bg token），同一位观众颜色稳定
function discClass(viewerId: number): string {
  return `disc-h${viewerId % 5}`;
}

// 活跃档位：今日零点后 / 近 7 天 / 更久；口径与后端活跃分桶一致
// 名册视图的行分拣也用这一档位（今天组收 today 档，其余留各自组）
function activityTier(ms: number): RosterKey {
  if (!ms) return 'older';
  const now = new Date();
  const todayStartMs = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  if (ms >= todayStartMs) return 'today';
  if (ms >= Date.now() - 7 * 86_400_000) return 'week';
  return 'older';
}

function activityLabel(ms: number): string {
  const tier = activityTier(ms);
  if (tier === 'today') return '今日活跃';
  return tier === 'week' ? '近 7 天活跃过' : '超过 7 天未活跃';
}

// 挂载与每次切回页面（keep-alive 激活）都重拉当前视图
useRefreshOnActivate(load);
</script>

<style scoped>
.viewers-page {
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

.scope-note {
  margin-left: var(--spacing-sm);
  font-size: 11px;
  color: var(--text-placeholder);
}

.header-actions {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
}

.search-input {
  width: 260px;
}

.toolbar {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
}

/* 模拟观众开关：与名册工具条（ViewersRoster）同款样式 */
.sim-switch {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  font-size: var(--text-xs);
  color: var(--text-secondary);
  cursor: pointer;
}

.table-card :deep(.el-table__row) {
  cursor: pointer;
}

/* 观众身份：圆徽 + 昵称 + 待处理标签 */
.identity {
  display: flex;
  align-items: center;
  gap: 10px;
}

.disc {
  position: relative;
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  flex-shrink: 0;
  border-radius: 50%;
  font-size: 14px;
  font-weight: 600;
  overflow: hidden;
}

/* 头像图铺满圆徽（object-fit 防拉伸变形）；加载失败时 img 不渲染，露出首字 */
.disc-img {
  width: 100%;
  height: 100%;
  border-radius: 50%;
  object-fit: cover;
}

/* 五组圆徽配色：底/字取自既有语义色板（-bg 与本色成对），暗色主题同样成立 */
.disc-h0 {
  background: var(--color-primary-bg);
  color: var(--color-primary);
}
.disc-h1 {
  background: var(--color-success-bg);
  color: var(--color-success);
}
.disc-h2 {
  background: var(--color-warning-bg);
  color: var(--color-warning);
}
.disc-h3 {
  background: var(--color-danger-bg);
  color: var(--color-danger);
}
.disc-h4 {
  background: var(--color-critical-bg);
  color: var(--color-critical);
}

/* 活跃档位角标：今日绿 / 近7天橙 / 更久灰 */
.dot {
  position: absolute;
  right: -1px;
  bottom: -1px;
  width: 10px;
  height: 10px;
  box-sizing: border-box;
  border: 2px solid var(--bg-card);
  border-radius: 50%;
}

.dot-today {
  background: var(--color-success);
}

.dot-week {
  background: var(--color-warning);
}

.dot-older {
  background: var(--color-info);
}

.name-cell {
  font-weight: 600;
  color: var(--text-primary);
}

.pending-tag {
  margin-left: var(--spacing-xs);
}

/* 模拟观众标记：与档案页对话流同款（虚线边、占位灰、透明底） */
.sim-tag {
  padding: 0 6px;
  border-radius: var(--radius-sm);
  font-size: 11px;
  color: var(--text-placeholder);
  border: 1px dashed var(--border-color-dark);
}

.id-cell {
  font-size: 11px;
  color: var(--text-placeholder);
}

/* 零值降权：0 与空态用占位灰，让非零数字自然成为视觉落点 */
.num-dim {
  color: var(--text-placeholder);
}

/* 有付费的金额加粗并落语义警示色，付费行为本身是稀缺信号 */
.paid-strong {
  color: var(--color-warning);
  font-weight: 650;
}

.forget-dialog-body {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.forget-desc {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-secondary);
}

.forget-form {
  display: flex;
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
  .search-input {
    width: 160px;
  }
  .page-header {
    flex-direction: column;
    align-items: flex-start;
  }
  /* 五个头部控件窄屏放不下时折行，不挤压溢出 */
  .header-actions {
    flex-wrap: wrap;
  }
}
</style>
