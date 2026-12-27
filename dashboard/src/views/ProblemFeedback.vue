<!--
  ProblemFeedback - 问题反馈页

  游戏 Agent（麦麦）遇到问题时自己调工具记下的记录，人来看的地方：左列记录
  流（两行制摘要：元信息一行 + 想做成什么一行），右列选中记录的完整证据。
  数据来自 GET /api/v1/problem-feedback（列表）与
  GET /api/v1/problem-feedback/{id}（详情）。页头三段计数 chips（全部/待处理/
  已解决）本身就是解决状态筛选，默认全部；编号直达输入框输 7 或 #7 回车，
  右栏直接选中那条。详情栏还有「问题反馈推送」块：开发群可手动重发，
  GitHub issue 可起草（弹窗内直接创建或人肉开完贴回地址）。
  深链：?session=<场次号> 按场次筛、?selected=<记录编号> 直接选中一条（记录
  不在已加载页里也能显示——详情按编号单独请求）。选中变化经 useQueryState
  用 router.replace 同步回地址栏（不压历史）。

  keep-alive 生命周期语义：本页被外层路由 <keep-alive> 缓存；页面自身不含
  持续定时器与事件订阅。地址栏深链的读写与恢复由 useQueryState 承担（含
  失活期间带新深链切回的恢复）；切回页面时静默重拉列表与选中详情
  （useRefreshOnActivate），页内也可用「刷新」按钮手动取新。
-->
<template>
  <div class="pf-page">
    <header class="pf-head">
      <div class="pf-head-intro">
        <h1 class="page-title">问题反馈</h1>
        <p class="pf-sub">游戏 Agent 遇到问题时自己记下的记录</p>
      </div>
      <div class="pf-toolbar">
        <!-- 三段计数 chips 就是解决状态筛选：点选切状态，默认全部 -->
        <el-segmented
          v-model="statusFilter"
          class="pf-status-segments"
          :options="statusSegmentOptions"
          @change="reloadFromFirstPage"
        />
        <div class="pf-actions">
          <el-input
            v-model="jumpInput"
            class="pf-jump-input"
            placeholder="编号直达"
            clearable
            @keydown.enter="jumpToFeedback"
          >
            <template #prefix>#</template>
          </el-input>
          <el-select v-model="kindFilter" class="pf-kind-select" @change="reloadFromFirstPage">
            <el-option label="全部类型" value="all" />
            <el-option label="想做但做不成" value="blocked" />
            <el-option label="表现不对劲" value="unexpected" />
          </el-select>
          <el-button :loading="loading" :disabled="loading" @click="reloadFromFirstPage">
            刷新
          </el-button>
        </div>
      </div>
    </header>

    <el-alert v-if="sessionFilter !== null" class="pf-session-bar" type="info" :closable="false">
      <template #title>
        只看场次 #{{ sessionFilter }}
        <el-button link type="primary" class="pf-session-clear" @click="clearSessionFilter">
          清除场次筛选
        </el-button>
      </template>
    </el-alert>

    <el-alert
      v-if="listError"
      :title="listError"
      type="error"
      show-icon
      :closable="false"
      class="pf-alert"
    >
      <el-button type="primary" @click="reloadFromFirstPage">重试</el-button>
    </el-alert>

    <div v-else class="pf-body">
      <!-- 左列：记录流 -->
      <section class="pf-list-panel" aria-label="问题反馈列表">
        <div v-if="loading && items.length === 0" class="pf-list-state">
          <el-skeleton :rows="5" animated />
        </div>
        <el-empty v-else-if="items.length === 0" :image-size="64" description="她还没有记过问题" />
        <template v-else>
          <ul class="pf-list" role="listbox">
            <li
              v-for="item in items"
              :key="item.id"
              class="pf-row"
              :class="{
                'is-selected': item.id === selectedId,
                'is-resolved': isResolved(item.status),
              }"
              role="option"
              :aria-selected="item.id === selectedId"
              tabindex="0"
              @click="select(item.id)"
              @keydown.enter.prevent="select(item.id)"
              @keydown.space.prevent="select(item.id)"
            >
              <!-- 行1 元信息全短形态：编号（主键）→ 状态 → 类型 → 画面 → 时刻 → 场次 -->
              <div class="pf-row-meta">
                <span class="pf-row-id">#{{ item.id }}</span>
                <span
                  class="pf-row-status"
                  :class="isResolved(item.status) ? 'is-resolved' : 'is-open'"
                >
                  <span class="pf-row-status-dot" aria-hidden="true"></span>
                  {{ statusLabel(item.status) }}
                </span>
                <el-tag size="small" :type="kindTagType(item.kind)" effect="plain">
                  {{ kindLabel(item.kind) }}
                </el-tag>
                <el-tag v-if="item.has_snapshot" size="small" effect="plain" type="info">
                  有画面
                </el-tag>
                <span class="pf-row-time">{{ formatRowTime(item.created_at_ms) }}</span>
                <span class="pf-row-session">
                  <router-link
                    v-if="item.live_session_id !== null"
                    class="pf-session-link"
                    :to="`/sessions/${item.live_session_id}`"
                    @click.stop
                  >
                    场次 #{{ item.live_session_id }}
                  </router-link>
                  <span v-else class="pf-session-none">不在开播中记的</span>
                </span>
              </div>
              <!-- 行2 只放想做成什么一行截断；实际怎样与关闭原因进详情看 -->
              <div class="pf-row-intent" :title="item.intent">{{ item.intent }}</div>
            </li>
          </ul>
          <div v-if="hasMore" class="pf-more">
            <el-button :loading="loadingMore" @click="loadMore">加载更多</el-button>
          </div>
          <p v-else-if="items.length" class="pf-list-end">已到最早一条（共 {{ total }} 条）</p>
        </template>
      </section>

      <!-- 右列：选中记录的详情 -->
      <section class="pf-detail-panel" aria-label="问题反馈详情">
        <div v-if="selectedId === null" class="pf-detail-state">
          <el-empty :image-size="64" description="从左侧选一条记录，看她的原话与程序附上的证据" />
        </div>
        <div v-else-if="detailLoading && !detail" class="pf-detail-state">
          <el-skeleton :rows="6" animated />
        </div>
        <el-alert
          v-else-if="detailError"
          :title="detailError"
          type="error"
          show-icon
          :closable="false"
        >
          <el-button type="primary" @click="loadDetail(selectedId)">重试</el-button>
        </el-alert>
        <template v-else-if="detail">
          <header class="pf-detail-head">
            <div class="pf-detail-head-row">
              <span class="pf-detail-id">#{{ detail.id }}</span>
              <span class="pf-detail-time">{{ formatDateTime(detail.created_at_ms) }}</span>
              <el-tag size="small" :type="kindTagType(detail.kind)" effect="dark">
                {{ kindLabel(detail.kind) }}
              </el-tag>
              <span v-if="detail.live_session_id !== null" class="pf-detail-meta">
                <router-link class="pf-session-link" :to="`/sessions/${detail.live_session_id}`">
                  场次 #{{ detail.live_session_id }}
                </router-link>
              </span>
              <span v-else class="pf-detail-meta">不在开播中记的</span>
              <span v-if="detail.save_name" class="pf-detail-meta"
                >存档 {{ detail.save_name }}</span
              >
            </div>
          </header>

          <!-- 解决状态行：状态标签 + 关闭时刻 + 关闭原因；待处理时给标记解决入口 -->
          <div class="pf-status-row" aria-label="解决状态">
            <el-tag
              size="small"
              :type="isResolved(detail.status) ? 'success' : 'warning'"
              effect="plain"
            >
              {{ statusLabel(detail.status) }}
            </el-tag>
            <span v-if="detail.closed_at_ms !== null" class="pf-status-meta">
              {{ formatDateTime(detail.closed_at_ms) }}
            </span>
            <el-tag
              v-if="detail.status === 'closed' && detail.close_reason"
              size="small"
              effect="plain"
              type="success"
            >
              {{ closeReasonLabel(detail.close_reason) }}
            </el-tag>
            <template v-if="detail.status === 'open'">
              <el-button v-if="!closeFormOpen" size="small" @click="openCloseForm">
                标记解决
              </el-button>
              <template v-else>
                <el-select v-model="closeReason" class="pf-close-reason-select" size="small">
                  <el-option label="已解决" value="resolved" />
                  <el-option label="与另一条重复" value="duplicate" />
                  <el-option label="不打算修" value="not_planned" />
                </el-select>
                <el-button
                  size="small"
                  type="primary"
                  :loading="resolutionLoading"
                  @click="confirmClose"
                >
                  确认
                </el-button>
                <el-button
                  size="small"
                  :disabled="resolutionLoading"
                  @click="closeFormOpen = false"
                >
                  取消
                </el-button>
              </template>
            </template>
            <el-button v-else size="small" :loading="resolutionLoading" @click="reopenSelected">
              撤销
            </el-button>
          </div>

          <div class="pf-detail-statement">
            <p class="pf-statement-label">想做成什么</p>
            <p class="pf-statement-text">{{ detail.intent }}</p>
            <p class="pf-statement-label">实际怎样</p>
            <p class="pf-statement-text">{{ detail.observed }}</p>
          </div>

          <section
            v-for="section in evidenceSections"
            :key="section.type"
            class="pf-evidence-block"
          >
            <h2 class="pf-evidence-title">{{ section.title }}</h2>

            <template v-if="section.type === 'environment'">
              <div
                v-for="row in section.items.flatMap(environmentRows)"
                :key="row.label"
                class="pf-env-row"
              >
                <span class="pf-env-label">{{ row.label }}</span>
                <code class="pf-code-inline">{{ row.value }}</code>
              </div>
            </template>

            <template v-else-if="section.type === 'task_instruction'">
              <div v-for="(item, i) in section.items" :key="i" class="pf-task-item">
                <p v-for="(line, j) in taskInstructionLines(item)" :key="j" class="pf-task-line">
                  {{ line }}
                </p>
              </div>
            </template>

            <template v-else-if="section.type === 'goal_purpose'">
              <p v-for="(item, i) in section.items" :key="i" class="pf-goal-line">
                {{ goalPurposeLine(item) }}
              </p>
            </template>

            <template v-else-if="section.type === 'self_state'">
              <p v-for="(item, i) in section.items" :key="i" class="pf-goal-line">
                {{ selfStateLine(item) }}
              </p>
            </template>

            <template v-else-if="section.type === 'tool_receipt'">
              <div v-for="(item, i) in section.items" :key="i" class="pf-receipt">
                <p class="pf-receipt-head">{{ item.tool }} · {{ formatDateTime(item.at_ms) }}</p>
                <pre class="pf-code-block">{{ item.arguments }}</pre>
                <pre class="pf-code-block">{{ item.result }}</pre>
              </div>
            </template>

            <template v-else-if="section.type === 'snapshot'">
              <div v-for="(item, i) in section.items" :key="i" class="pf-snapshot">
                <!-- 点图看大图（预览传同一地址）；加载失败走 error 插槽兜底 -->
                <el-image
                  class="pf-snapshot-img"
                  :src="problemFeedbackApi.snapshotUrl(detail.id)"
                  :preview-src-list="[problemFeedbackApi.snapshotUrl(detail.id)]"
                  :alt="`记录 #${detail.id} 的画面截图（${item.width}×${item.height}）`"
                  fit="contain"
                  hide-on-click-modal
                >
                  <template #error>
                    <p class="pf-snapshot-missing">截图取不到</p>
                  </template>
                </el-image>
              </div>
            </template>

            <template v-else>
              <pre v-for="(item, i) in section.items" :key="i" class="pf-code-block">{{
                JSON.stringify(item, null, 2)
              }}</pre>
            </template>
          </section>

          <!-- 问题反馈推送块：两行各显示该渠道最新一次结果；动作后重拉结果刷新 -->
          <section v-if="detail" class="pf-evidence-block" aria-label="问题反馈推送">
            <h2 class="pf-evidence-title">问题反馈推送</h2>
            <div class="pf-delivery-row">
              <span class="pf-delivery-channel">{{ deliveryChannelLabel('maigo_group') }}</span>
              <span
                v-if="maigoView.text"
                class="pf-delivery-status"
                :class="{ 'is-error': maigoView.isError }"
              >
                {{ maigoView.text }}
                <template v-if="maigoView.timeText"> · {{ maigoView.timeText }}</template>
              </span>
              <el-button
                v-if="maigoView.action === 'redeliver'"
                size="small"
                :loading="redeliverLoading"
                @click="redeliverMaigoGroup"
              >
                重发
              </el-button>
            </div>
            <div class="pf-delivery-row">
              <span class="pf-delivery-channel">{{ deliveryChannelLabel('github_issue') }}</span>
              <span
                v-if="githubView.text"
                class="pf-delivery-status"
                :class="{ 'is-error': githubView.isError }"
              >
                {{ githubView.text }}
              </span>
              <a
                v-else-if="githubView.issueUrl"
                class="pf-issue-link"
                :href="githubView.issueUrl"
                target="_blank"
                rel="noopener noreferrer"
              >
                查看 issue
              </a>
              <el-button
                v-if="githubView.action === 'draft'"
                size="small"
                @click="issueDialogVisible = true"
              >
                起草 issue
              </el-button>
            </div>
          </section>

          <p v-if="evidenceSections.length === 0" class="pf-evidence-none">这条记录没有附证据</p>
        </template>
      </section>
    </div>

    <!-- 起草 issue 弹窗：保存 / 创建成功后抛 saved，父组件重拉推送结果 -->
    <IssueDraftDialog
      v-model="issueDialogVisible"
      :feedback-id="selectedId"
      @saved="reloadDeliveries"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import type { LocationQuery } from 'vue-router';
import { ElMessage } from 'element-plus';
import { problemFeedbackApi } from '@/api/problemFeedback';
import { getApiErrorMessage } from '@/utils/apiError';
import { formatDateMD, formatDateTime, formatTimeHM } from '@/utils/format';
import {
  closeReasonLabel,
  environmentRows,
  githubIssueDeliveryView,
  goalPurposeLine,
  groupEvidence,
  deliveryChannelLabel,
  isResolved,
  kindLabel,
  kindTagType,
  latestDeliveryByChannel,
  maigoGroupDeliveryView,
  selfStateLine,
  statusLabel,
  taskInstructionLines,
} from '@/components/problem-feedback/problemFeedbackDisplay';
import IssueDraftDialog from '@/components/problem-feedback/IssueDraftDialog.vue';
import { useQueryState } from '@/composables/useQueryState';
import { useRefreshOnActivate } from '@/composables/useRefreshOnActivate';
import type {
  ProblemFeedbackCloseReason,
  ProblemFeedbackDelivery,
  ProblemFeedbackDeliveryChannel,
  ProblemFeedbackDetailResponse,
  ProblemFeedbackKind,
  ProblemFeedbackStatus,
  ProblemFeedbackSummary,
} from '@/types/problemFeedback';

/** 每页条数（后端单页上限 200，这里按页面可读性取 50） */
const PAGE_SIZE = 50;

/** 列表行的短时刻 MM-DD HH:mm（完整时刻进详情；拼自共享的日与时分助手） */
function formatRowTime(ms: number): string {
  return `${formatDateMD(ms)} ${formatTimeHM(ms)}`;
}

// ---- 地址栏深链：?session=<场次号> 筛选、?selected=<记录编号> 选中 ----
// query 值都是字符串；解析成合法正整数才算数，乱写的值当没有。
// 选中/筛选变化经 useQueryState 用 replace 同步回地址栏（默认态 null 删键），
// 前进后退与带新深链切回时的恢复也由契约承担

/** query 值 → 正整数编号；非字符串或非十进制正整数一律视为没有（null） */
function parseQueryId(raw: LocationQuery[string]): number | null {
  if (typeof raw !== 'string' || !/^\d+$/.test(raw)) return null;
  const value = Number(raw);
  return value > 0 ? value : null;
}

const sessionFilter = useQueryState<number | null>({
  keys: 'session',
  parse: query => parseQueryId(query.session),
  serialize: value => (value === null ? {} : { session: String(value) }),
});

const selectedId = useQueryState<number | null>({
  keys: 'selected',
  parse: query => parseQueryId(query.selected),
  serialize: value => (value === null ? {} : { selected: String(value) }),
});

// ---- 左列列表 ----

const items = ref<ProblemFeedbackSummary[]>([]);
const total = ref(0);
const loading = ref(false);
const loadingMore = ref(false);
const listError = ref('');
const kindFilter = ref<'all' | ProblemFeedbackKind>('all');
// 解决状态筛选：默认全部——默认视图两态都可见（chips 计数直接标出两边各多少条），
// 压掉旧默认"只看待处理"（那个默认让已解决一侧完全隐形）
const statusFilter = ref<'all' | ProblemFeedbackStatus>('all');

const hasMore = computed(() => items.value.length < total.value);

/** 两态计数（chips 上显示）；全部 = 两者相加（解决状态只有这两值） */
const counts = ref<{ open: number; closed: number }>({ open: 0, closed: 0 });

const totalCount = computed(() => counts.value.open + counts.value.closed);

/** 页头三段计数 chips 的选项：label 带计数，value 与列表 status 参数对齐 */
const statusSegmentOptions = computed(() => [
  { label: `全部 ${totalCount.value}`, value: 'all' as const },
  { label: `待处理 ${counts.value.open}`, value: 'open' as const },
  { label: `已解决 ${counts.value.closed}`, value: 'closed' as const },
]);

/**
 * 刷新 chips 计数：两态各发一发 limit=1 的轻请求读 total，不发整页。
 * 计数跟着当前类型/场次筛选走，与主列表口径一致；失败保留上次数字，
 * 不干扰主列表展示（console 记原因，主列表失败才走页面错误条）。
 */
async function refreshCounts(): Promise<void> {
  const base = {
    live_session_id: sessionFilter.value ?? undefined,
    kind: kindFilter.value === 'all' ? undefined : kindFilter.value,
  };
  try {
    const [openPage, closedPage] = await Promise.all([
      problemFeedbackApi.list({ ...base, status: 'open', limit: 1, offset: 0 }),
      problemFeedbackApi.list({ ...base, status: 'closed', limit: 1, offset: 0 }),
    ]);
    counts.value = { open: openPage.data.total, closed: closedPage.data.total };
  } catch (error) {
    console.warn('解决状态计数刷新失败（保留上次数字）:', error);
  }
}

/** 当前筛选的请求参数（列表与「加载更多」共用） */
function listParams(offset: number) {
  return {
    live_session_id: sessionFilter.value ?? undefined,
    kind: kindFilter.value === 'all' ? undefined : kindFilter.value,
    status: statusFilter.value === 'all' ? undefined : statusFilter.value,
    limit: PAGE_SIZE,
    offset,
  };
}

async function fetchPage(offset: number): Promise<void> {
  const response = await problemFeedbackApi.list(listParams(offset));
  total.value = response.data.total;
  if (offset === 0) {
    items.value = response.data.items;
  } else {
    // 翻页期间有新记录进来时后端窗口整体后移，按 id 去重防重复行
    const seen = new Set(items.value.map(item => item.id));
    items.value.push(...response.data.items.filter(item => !seen.has(item.id)));
  }
}

/** 回到第一页重拉（首次加载、刷新、筛选变化），chips 计数同刷 */
async function reloadFromFirstPage(): Promise<void> {
  loading.value = true;
  listError.value = '';
  try {
    // refreshCounts 自吞失败，这里的拒绝只可能来自主列表
    await Promise.all([fetchPage(0), refreshCounts()]);
  } catch (error) {
    listError.value = getApiErrorMessage(error, '问题反馈加载失败');
  } finally {
    loading.value = false;
  }
}

async function loadMore(): Promise<void> {
  loadingMore.value = true;
  try {
    await fetchPage(items.value.length);
  } catch (error) {
    // 非致命提示：已有列表不能被错误条顶掉（listError 只留给首屏加载失败）
    ElMessage.error(getApiErrorMessage(error, '加载更多失败'));
  } finally {
    loadingMore.value = false;
  }
}

// ---- 右列详情 ----

const detail = ref<ProblemFeedbackDetailResponse | null>(null);
const detailLoading = ref(false);
const detailError = ref('');

const evidenceSections = computed(() => (detail.value ? groupEvidence(detail.value.evidence) : []));

// ---- 问题反馈推送块：每渠道最新一次结果 + 重发 / 起草动作 ----

/** 当前选中记录每渠道的最新推送结果（没推过的渠道缺省） */
const latestDeliveries = ref<
  Partial<Record<ProblemFeedbackDeliveryChannel, ProblemFeedbackDelivery>>
>({});
const redeliverLoading = ref(false);
const issueDialogVisible = ref(false);

const maigoView = computed(() => maigoGroupDeliveryView(latestDeliveries.value.maigo_group));
const githubView = computed(() => githubIssueDeliveryView(latestDeliveries.value.github_issue));

/** 拉当前记录的推送结果并按渠道取最新一行；失败右上角提示，不清空已有内容 */
async function reloadDeliveries(): Promise<void> {
  const id = selectedId.value;
  if (id === null) return;
  try {
    const response = await problemFeedbackApi.listDeliveries(id);
    latestDeliveries.value = latestDeliveryByChannel(response.data.items);
  } catch (error) {
    ElMessage.error(getApiErrorMessage(error, '推送结果加载失败'));
  }
}

/** 手动重发开发群（无二次确认）；无论成败都重拉结果刷新状态行 */
async function redeliverMaigoGroup(): Promise<void> {
  const id = selectedId.value;
  if (id === null || redeliverLoading.value) return;
  redeliverLoading.value = true;
  try {
    await problemFeedbackApi.redeliver(id, 'maigo_group');
    await reloadDeliveries();
  } catch (error) {
    ElMessage.error(getApiErrorMessage(error, '重发失败'));
  } finally {
    redeliverLoading.value = false;
  }
}

async function loadDetail(id: number): Promise<void> {
  detailLoading.value = true;
  detailError.value = '';
  try {
    const response = await problemFeedbackApi.getDetail(id);
    detail.value = response.data;
    // 详情就位后顺带拉推送结果（详情接口不含这块，单独请求）
    void reloadDeliveries();
  } catch (error) {
    detail.value = null;
    detailError.value = getApiErrorMessage(error, '详情加载失败');
  } finally {
    detailLoading.value = false;
  }
}

/** 选中一条：地址栏同步（replace 不压历史）由 useQueryState 承担，
 * 详情由 watch(selectedId) 拉取 */
function select(id: number): void {
  selectedId.value = id;
}

// ---- 编号直达：输 7 或 #7 回车，右栏直接选中那条 ----

const jumpInput = ref('');

/**
 * 编号直达：先探一次详情接口确认存在（探活成功后走选中流程，watch 会再正常
 * 拉一次详情——多一发轻请求，换来"没这条"的专属提示而不是详情栏错误条）。
 */
async function jumpToFeedback(): Promise<void> {
  const match = /^#?(\d+)$/.exec(jumpInput.value.trim());
  const id = match === null ? null : Number(match[1]);
  if (id === null) {
    ElMessage.warning('输入记录编号（如 7 或 #7）回车直达');
    return;
  }
  try {
    await problemFeedbackApi.getDetail(id);
  } catch {
    // 后端对不存在的编号回 404，这里直接点名编号提示
    ElMessage.warning(`没有 #${id} 这条记录`);
    return;
  }
  jumpInput.value = '';
  select(id);
}

// ---- 解决标记：标记解决（三选一 + 确认）与撤销；动作成功后重拉详情与列表 ----

const closeFormOpen = ref(false);
const closeReason = ref<ProblemFeedbackCloseReason>('resolved');
const resolutionLoading = ref(false);

/** 打开三选一：每次展开都回到默认「已解决」 */
function openCloseForm(): void {
  closeReason.value = 'resolved';
  closeFormOpen.value = true;
}

/** 动作成功后的公共收尾：重拉详情与列表（顺带刷新页头两态计数） */
async function refreshAfterResolution(): Promise<void> {
  const id = selectedId.value;
  if (id !== null) await loadDetail(id);
  await reloadFromFirstPage();
}

async function confirmClose(): Promise<void> {
  const id = selectedId.value;
  if (id === null || resolutionLoading.value) return;
  resolutionLoading.value = true;
  try {
    await problemFeedbackApi.closeFeedback(id, closeReason.value);
    closeFormOpen.value = false;
    await refreshAfterResolution();
  } catch (error) {
    ElMessage.error(getApiErrorMessage(error, '标记解决失败'));
  } finally {
    resolutionLoading.value = false;
  }
}

async function reopenSelected(): Promise<void> {
  const id = selectedId.value;
  if (id === null || resolutionLoading.value) return;
  resolutionLoading.value = true;
  try {
    await problemFeedbackApi.reopenFeedback(id);
    await refreshAfterResolution();
  } catch (error) {
    ElMessage.error(getApiErrorMessage(error, '撤销解决标记失败'));
  } finally {
    resolutionLoading.value = false;
  }
}

// ---- 地址栏与页面状态的联动 ----

// 场次筛选变化（本页操作清除，或从复盘页带 ?session= 跳来）→ 重拉列表
watch(sessionFilter, () => {
  void reloadFromFirstPage();
});

// 选中变化（本页点击同步回地址栏，或通知 / 复盘页带 ?selected= 跳来）→ 拉详情；
// 换记录时收起未确认的标记解决表单（选中态不重置筛选）
watch(selectedId, id => {
  closeFormOpen.value = false;
  if (id !== null) void loadDetail(id);
  else {
    detail.value = null;
    detailError.value = '';
    latestDeliveries.value = {};
  }
});

function clearSessionFilter(): void {
  // 置回默认态（null），useQueryState 回写时从地址栏删掉 session 键
  sessionFilter.value = null;
}

// 挂载与每次切回页面（keep-alive 激活）都重拉：列表 + 当前选中的详情
useRefreshOnActivate(() => {
  void reloadFromFirstPage();
  if (selectedId.value !== null) void loadDetail(selectedId.value);
});
</script>

<style scoped>
.pf-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.pf-head {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.pf-head-intro h1 {
  margin: 0 0 4px;
}

.pf-sub {
  margin: 0;
  color: var(--text-secondary);
  font-size: 13px;
}

/* 第二行：左三段计数 chips，右编号直达 + 类型 + 刷新 */
.pf-toolbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

.pf-actions {
  display: flex;
  gap: 8px;
  align-items: center;
}

.pf-jump-input {
  width: 140px;
}

.pf-kind-select {
  width: 160px;
}

/* 已解决的列表行降透明度，弱化视觉权重 */
.pf-row.is-resolved {
  opacity: 0.55;
}

.pf-status-row {
  margin-top: 10px;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.pf-status-meta {
  color: var(--text-secondary);
  font-size: 13px;
  font-family: var(--font-mono);
}

.pf-close-reason-select {
  width: 150px;
}

.pf-session-bar {
  border-radius: var(--radius-md);
}

.pf-session-clear {
  margin-left: 8px;
}

.pf-alert {
  border-radius: var(--radius-md);
}

.pf-body {
  display: grid;
  grid-template-columns: minmax(430px, 5fr) 7fr;
  gap: 16px;
  align-items: start;
}

.pf-list-panel,
.pf-detail-panel {
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  padding: 12px 16px;
  min-width: 0;
  /* 两栏各自滚动（照 SessionManager 的做法）：面板限定在视口剩余高度内，
     证据再长左列列表也不被卷走；扣掉壳的头尾留白、页头与间距 */
  height: calc(100vh - 200px);
  min-height: 320px;
  overflow-y: auto;
}

.pf-list-state,
.pf-detail-state {
  padding: 16px 4px;
}

.pf-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
}

.pf-row {
  padding: 10px 8px;
  border-bottom: 1px solid var(--border-color-light);
  cursor: pointer;
  border-radius: var(--radius-sm);
  transition: background-color var(--transition-fast);
}

.pf-row:hover {
  background-color: var(--bg-hover);
}

.pf-row.is-selected {
  background-color: var(--bg-active);
}

.pf-row-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

/* 编号是行的主键，等宽数字靠前最醒目 */
.pf-row-id {
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  font-weight: 600;
  color: var(--text-primary);
  flex-shrink: 0;
}

/* 状态小点 + 短词：待处理橙、已解决绿 */
.pf-row-status {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  flex-shrink: 0;
  white-space: nowrap;
}

.pf-row-status.is-open {
  color: var(--color-warning);
}

.pf-row-status.is-resolved {
  color: var(--color-success);
}

.pf-row-status-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}

.pf-row-time {
  margin-left: auto;
  color: var(--text-secondary);
  font-size: 12px;
  font-family: var(--font-mono);
  white-space: nowrap;
}

.pf-row-session {
  font-size: 12px;
  white-space: nowrap;
}

.pf-session-link {
  color: var(--color-primary);
  text-decoration: none;
}

.pf-session-link:hover {
  text-decoration: underline;
}

.pf-session-none {
  color: var(--text-secondary);
}

.pf-row-intent {
  margin-top: 4px;
  font-weight: 500;
  color: var(--text-primary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.pf-more,
.pf-list-end {
  text-align: center;
  padding: 12px 0 4px;
}

.pf-list-end {
  margin: 0;
  color: var(--text-secondary);
  font-size: 12px;
}

/* 详情区 */

.pf-detail-head-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.pf-detail-id {
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  font-weight: 600;
}

.pf-detail-time {
  font-family: var(--font-mono);
  color: var(--text-primary);
}

.pf-detail-meta {
  color: var(--text-secondary);
  font-size: 13px;
}

.pf-detail-statement {
  margin-top: 12px;
  padding: 10px 12px;
  background: var(--bg-hover);
  border-radius: var(--radius-md);
}

.pf-statement-label {
  margin: 0;
  font-size: 12px;
  color: var(--text-secondary);
}

.pf-statement-text {
  margin: 2px 0 8px;
  white-space: pre-wrap;
  word-break: break-word;
}

.pf-statement-text:last-child {
  margin-bottom: 0;
}

.pf-evidence-block {
  margin-top: 16px;
}

.pf-evidence-title {
  margin: 0 0 8px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
  border-bottom: 1px solid var(--border-color-light);
  padding-bottom: 4px;
}

.pf-env-row {
  display: flex;
  gap: 8px;
  align-items: baseline;
  padding: 2px 0;
}

.pf-env-label {
  color: var(--text-secondary);
  font-size: 13px;
  flex-shrink: 0;
}

.pf-code-inline {
  font-family: var(--font-mono);
  font-size: 12px;
  word-break: break-all;
}

.pf-task-item {
  padding: 2px 0;
}

.pf-task-line {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
}

.pf-goal-line {
  margin: 2px 0;
  white-space: pre-wrap;
  word-break: break-word;
}

.pf-receipt {
  margin-bottom: 10px;
}

.pf-receipt-head {
  margin: 0 0 4px;
  font-size: 12px;
  color: var(--text-secondary);
  font-family: var(--font-mono);
}

.pf-code-block {
  margin: 2px 0;
  padding: 8px 10px;
  background: var(--bg-hover);
  border-radius: var(--radius-sm);
  font-family: var(--font-mono);
  font-size: 12px;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 200px;
  overflow-y: auto;
}

.pf-snapshot-img {
  max-width: 100%;
  max-height: 320px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-color-light);
}

.pf-snapshot-missing {
  margin: 0;
  color: var(--text-secondary);
  font-size: 13px;
}

.pf-delivery-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 3px 0;
  min-width: 0;
}

.pf-delivery-channel {
  flex-shrink: 0;
  color: var(--text-secondary);
  font-size: 13px;
}

.pf-delivery-status {
  font-size: 13px;
  color: var(--text-primary);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.pf-delivery-status.is-error {
  color: var(--color-danger);
}

.pf-issue-link {
  color: var(--color-primary);
  text-decoration: none;
  font-size: 13px;
}

.pf-issue-link:hover {
  text-decoration: underline;
}

.pf-evidence-none {
  margin-top: 16px;
  color: var(--text-secondary);
  font-size: 13px;
}

@media (max-width: 1100px) {
  .pf-body {
    grid-template-columns: 1fr;
  }

  /* 单栏回整页滚动：两栏堆叠时各自限高反而难用 */
  .pf-list-panel,
  .pf-detail-panel {
    height: auto;
    min-height: 0;
    overflow-y: visible;
  }
}
</style>
