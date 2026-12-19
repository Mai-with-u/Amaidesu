<!--
  致命模型故障醒目横幅（直播控制台顶栏下方）

  仅余额不足 / 鉴权失败 / 持续连不上触发（可重试瞬时错误不入表），
  派活重试不会自行恢复。数据来自 systemStore 轮询的
  status.llm_fatal_faults 快照；无致命故障时整块不渲染。
-->
<template>
  <section v-if="alerts.length > 0" class="fatal-fault-banner" role="alert" aria-live="assertive">
    <div class="fatal-fault-head">
      <span class="fatal-fault-badge">模型不可用 · 需运营处理</span>
      <span class="fatal-fault-hint">派活重试不会自行恢复，请充值、检查密钥或修复端点连接</span>
    </div>
    <ul class="fatal-fault-list">
      <li v-for="alert in alerts" :key="alert.profile" class="fatal-fault-item">
        <strong class="fatal-fault-summary">{{ alert.summary }}</strong>
        <span v-if="alert.modelsText" class="fatal-fault-models mono">
          模型：{{ alert.modelsText }}
        </span>
      </li>
    </ul>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import { formatTimeHM } from '@/utils/format';
import type { LLMFatalFaultItem } from '@/types';

const props = defineProps<{
  /** systemStore 轮询到的致命故障快照，undefined / 空数组表示当前无故障 */
  faults: readonly LLMFatalFaultItem[] | undefined;
}>();

interface FatalFaultAlertLine {
  profile: string;
  kindLabel: string;
  sinceText: string;
  modelsText: string;
  summary: string;
  detail: string;
}

const FATAL_KIND_FALLBACK: Record<LLMFatalFaultItem['kind'], string> = {
  balance: '余额不足',
  auth: '鉴权失败',
  unreachable: '连不上',
};

/**
 * 把后端尚未解除的 LLM 致命故障快照格式化成横幅条目：
 * 写明哪个用途档、是余额不足 / 鉴权失败 / 连不上，以及从几点开始。
 */
function buildFatalFaultAlerts(
  faults: readonly LLMFatalFaultItem[] | undefined,
): FatalFaultAlertLine[] {
  if (!faults || faults.length === 0) return [];
  return faults.map(item => {
    const kindLabel = item.kind_label || FATAL_KIND_FALLBACK[item.kind] || '不可用';
    const sinceText = `从 ${formatTimeHM(item.since_ms)} 开始`;
    const modelsText = item.models.length > 0 ? item.models.join(' / ') : '';
    return {
      profile: item.profile,
      kindLabel,
      sinceText,
      modelsText,
      summary: `${item.profile} 模型${kindLabel}（${sinceText}）`,
      detail: item.detail,
    };
  });
}

const alerts = computed(() => buildFatalFaultAlerts(props.faults));
</script>

<style scoped>
.fatal-fault-banner {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
  padding: var(--spacing-md) var(--spacing-lg);
  background: var(--color-danger-bg);
  border: 2px solid var(--color-danger);
  border-radius: var(--radius-lg);
}
.fatal-fault-head {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  flex-wrap: wrap;
}
.fatal-fault-badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 10px;
  border-radius: var(--radius-sm);
  background: var(--color-danger);
  color: #fff;
  font-size: 13px;
  font-weight: 700;
}
.fatal-fault-hint {
  font-size: 12px;
  color: var(--text-secondary);
}
.fatal-fault-list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.fatal-fault-item {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-md);
  flex-wrap: wrap;
}
.fatal-fault-summary {
  font-size: 15px;
  font-weight: 700;
  color: var(--color-danger);
}
.fatal-fault-models {
  font-size: 12px;
  color: var(--text-secondary);
}
</style>
