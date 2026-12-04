<!--
  ProblemFeedbackCard - 场次复盘页"本场她记的问题"卡

  按本场场次号拉问题反馈列表，一条一行（时间、类型标签、想做什么），点了跳到
  问题反馈页并选中那一条。加载中与"没有记录"整块不显示（父层 v-if 只管单场
  语义，空与加载在卡内收口）；读取失败只在本卡显示一句，不影响同页其它面板。
-->
<template>
  <div v-if="visible" class="rv-panel pf-card" aria-label="本场她记的问题">
    <div class="rv-panel-title rv-panel-head">
      <span>本场她记的问题</span>
      <span class="rv-hint">点了到问题反馈页看完整证据</span>
    </div>
    <p v-if="error" class="pf-card-error">{{ error }}</p>
    <ul v-else class="pf-card-list">
      <li v-for="item in items" :key="item.id" class="pf-card-row">
        <span class="pf-card-time">{{ formatDateTime(item.created_at_ms) }}</span>
        <el-tag size="small" :type="kindTagType(item.kind)" effect="plain">
          {{ kindLabel(item.kind) }}
        </el-tag>
        <router-link
          class="pf-card-link"
          :to="`/problem-feedback?session=${sessionId}&selected=${item.id}`"
          :title="item.intent"
        >
          {{ item.intent }}
        </router-link>
      </li>
    </ul>
  </div>
</template>

<script setup lang="ts">
/**
 * 本场问题反馈卡（单场语义；多选合并视图父层不挂本卡）。
 *
 * keep-alive 生命周期语义：父页在 keep-alive 内，本卡随父页换场重新拉取
 * （watch 场次号）；自身无持续定时器与订阅。
 */
import { computed, ref, watch } from 'vue';
import { problemFeedbackApi } from '@/api/problemFeedback';
import { getApiErrorMessage } from '@/utils/apiError';
import { formatDateTime } from '@/utils/format';
import { kindLabel, kindTagType } from '@/components/problem-feedback/problemFeedbackDisplay';
import type { ProblemFeedbackSummary } from '@/types/problemFeedback';

const props = defineProps<{
  /** 本场场次号（父层保证单场语义才挂本卡） */
  sessionId: number;
}>();

const items = ref<ProblemFeedbackSummary[]>([]);
const loaded = ref(false);
const loading = ref(false);
const error = ref('');

/** 加载中不显示；有记录才显示；读取失败时显示错误一句（也算可见） */
const visible = computed(() => (loaded.value && items.value.length > 0) || error.value !== '');

async function load(sessionId: number): Promise<void> {
  loading.value = true;
  loaded.value = false;
  error.value = '';
  items.value = [];
  try {
    const response = await problemFeedbackApi.list({
      live_session_id: sessionId,
      limit: 200,
    });
    items.value = response.data.items;
    loaded.value = true;
  } catch (e) {
    error.value = getApiErrorMessage(e, '本场问题反馈加载失败');
  } finally {
    loading.value = false;
  }
}

watch(
  () => props.sessionId,
  id => {
    if (id > 0) void load(id);
  },
  { immediate: true },
);
</script>

<style scoped>
.pf-card-error {
  margin: 0;
  color: var(--text-secondary);
  font-size: 13px;
}

.pf-card-list {
  list-style: none;
  margin: 0;
  padding: 0;
}

.pf-card-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 0;
  min-width: 0;
}

.pf-card-time {
  color: var(--text-secondary);
  font-size: 12px;
  font-family: var(--font-mono);
  white-space: nowrap;
}

.pf-card-link {
  color: var(--text-primary);
  text-decoration: none;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}

.pf-card-link:hover {
  color: var(--color-primary);
  text-decoration: underline;
}
</style>
