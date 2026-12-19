<template>
  <section class="findings-bar" aria-label="体检结论">
    <div class="findings-title">
      体检结论
      <span class="findings-note">程序按规则生成 · 阈值为前端常量</span>
    </div>
    <template v-if="result.findings.length">
      <div v-for="finding in result.findings" :key="finding.key" class="finding-row">
        <span class="finding-sev" :class="finding.severity === 'red' ? 'is-red' : 'is-yellow'">
          {{ finding.severity === 'red' ? '异常' : '留意' }}
        </span>
        <div class="finding-body">
          <b>{{ finding.label }}</b
          >：{{ finding.summary }}
          <span class="finding-rule">{{ finding.rule }}</span>
        </div>
        <router-link v-if="linkFor(finding.key)" class="finding-link" :to="linkFor(finding.key)!">
          {{ linkLabelFor(finding.key) }}
        </router-link>
      </div>
      <div v-if="result.normalChecks.length" class="finding-row finding-collapsed">
        <span class="finding-sev is-ok">正常</span>
        <div class="finding-body">
          其余 {{ result.normalChecks.length }} 项检查正常：{{ result.normalChecks.join(' · ') }}
        </div>
      </div>
    </template>
    <div v-else class="finding-all-ok">全部正常</div>
  </section>
</template>

<script setup lang="ts">
/**
 * 体检结论条：渲染 buildFindings 纯函数的判定结果——命中规则的检查项独立成行
 * （严重度 / 一句话结论 / 规则出处小字 / 跳转链接），未命中的检查折叠成
 * "其余 N 项检查正常"一行；全部正常时显示"全部正常"。本组件不判定，只渲染。
 */
import { computed } from 'vue';
import type { FindingKey, FindingsResult } from '@/utils/sessionReview';

const props = defineProps<{
  result: FindingsResult;
  /** 检查项 key → 跳转链接（页面侧用回看/历史页深链构造；无链接的检查不渲染跳转） */
  links: Partial<Record<FindingKey, string>>;
}>();

/** 检查项 key → 跳转链接文案 */
const LINK_LABELS: Partial<Record<FindingKey, string>> = {
  dwell: '回看环节起点',
  silence: '回看沉默起点',
  llm_failed: '查看失败调用',
  latency_p90: '回看最慢一次',
  slow_calls: '查看慢调用',
  task_failure: '事件回看',
  tts: '事件回看',
  tool_failure_rate: '事件回看',
  unknown_tool: '事件回看',
  circuit: '事件回看',
};

const links = computed(() => props.links);

function linkFor(key: FindingKey): string | undefined {
  return links.value[key];
}

function linkLabelFor(key: FindingKey): string {
  return `${LINK_LABELS[key] ?? '查看'} →`;
}
</script>

<style scoped>
.findings-bar {
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  overflow: hidden;
}

.findings-title {
  font-size: 14.5px;
  font-weight: 600;
  padding: 12px 18px 8px;
  display: flex;
  align-items: baseline;
  gap: 10px;
}

.findings-note {
  font-size: 12px;
  font-weight: 400;
  color: var(--text-secondary);
}

.finding-row {
  display: flex;
  align-items: baseline;
  gap: 10px;
  padding: 9px 18px;
  border-top: 1px solid var(--border-color-light);
}

.finding-sev {
  flex: none;
  width: 34px;
  font-size: 12px;
  font-weight: 600;
}

.finding-sev.is-red {
  color: var(--color-danger);
}

.finding-sev.is-yellow {
  color: var(--color-warning);
}

.finding-sev.is-ok {
  color: var(--color-success);
}

.finding-body {
  flex: 1;
  min-width: 0;
  font-size: 13px;
}

.finding-rule {
  font-size: 12px;
  color: var(--text-secondary);
  margin-left: 8px;
}

.finding-collapsed .finding-body {
  color: var(--text-secondary);
  font-size: 12.5px;
}

.finding-link {
  flex: none;
  font-size: 12.5px;
  white-space: nowrap;
}

.finding-all-ok {
  padding: 14px 18px;
  color: var(--color-success);
  font-size: 13px;
}
</style>
