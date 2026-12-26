<!-- 控制台实时计分板：九胶囊状态条（时长/发言数/弹幕数/礼物折算¥/进场/点赞/花费 + tokens/缓存命中率）。
     数据源与口径见 useLiveScoreboard；简洁档由父级整条隐藏，组件内部不做档位判断。
     胶囊按统计窗口分两组（该场 / 进程累计），组间细分隔线标注口径；
     回看态（sessionMode='replay'，含回放放映态）第一组读所选场次，组帽与口径前缀改"该场" -->
<script setup lang="ts">
import { computed, type PropType } from 'vue';
import { useLiveScoreboard } from '@/composables/live/useLiveScoreboard';
import { formatCountCompact, formatElapsedMs } from '@/utils/format';
import type { LiveSessionItem } from '@/types';

const props = defineProps({
  /** 实时态的进行中场次（null = 测试模式未开场次，时长胶囊显示占位） */
  activeSession: { type: Object as PropType<LiveSessionItem | null>, default: null },
  /** 回看态的所选场次（不在已加载列表页内时回填字段为 null，计数胶囊显示占位） */
  selectedSession: { type: Object as PropType<LiveSessionItem | null>, default: null },
  /** live=实时 / replay=回看（含回放放映态） */
  sessionMode: { type: String as PropType<'live' | 'replay'>, default: 'live' },
});

const { counts, durationMs, llmTotals } = useLiveScoreboard({
  activeSession: computed(() => props.activeSession),
  selectedSession: computed(() => props.selectedSession),
  sessionMode: computed(() => props.sessionMode),
});

/** 回看态：第一组读所选场次，组帽与各胶囊口径前缀改"该场" */
const replayMode = computed(() => props.sessionMode === 'replay');
const scopePrefix = computed(() => (replayMode.value ? '该场' : '本场'));
/** 计数新鲜度说明：实时态为轮询周期，回看态为列表条目快照 */
const cadenceNote = computed(() => (replayMode.value ? '取自场次列表条目' : '约 15 秒刷新一次'));

const durationLabel = computed(() =>
  durationMs.value !== null ? formatElapsedMs(durationMs.value) : '—',
);
const durationTitle = computed(() =>
  replayMode.value ? '该场从开播到下播的总时长（无结束时刻的场次显示 —）' : '当前场次已播时长',
);

const speechTitle = computed(
  () => `${scopePrefix.value}主播发言条数（后端计数累计，${cadenceNote.value}）`,
);
const danmakuTitle = computed(
  () => `${scopePrefix.value}观众弹幕条数（后端计数累计，排除模拟注入；${cadenceNote.value}）`,
);
const giftTitle = computed(
  () =>
    `${scopePrefix.value}付费礼物折算人民币，后端计数累计（金瓜子 1000=1 元，SC 同口径并入；银瓜子等免费币种不计入；无可折算付费显示 —）`,
);

const giftLabel = computed(() =>
  counts.value.giftCny !== null ? `¥${counts.value.giftCny.toFixed(2)}` : '—',
);

const visitorLabel = computed(() =>
  counts.value.visitorCount !== null ? formatCountCompact(counts.value.visitorCount) : '—',
);
const visitorTitle = computed(
  () => `${scopePrefix.value}进过直播间的去重人数（按收到的进房推送去重；模拟注入不计）`,
);

const likeLabel = computed(() =>
  counts.value.likeTotal !== null ? formatCountCompact(counts.value.likeTotal) : '—',
);
const likeTitle = computed(
  () =>
    `${scopePrefix.value}观众点赞总次数（B 站按约 2 秒聚合推送，按推送携带次数累加；模拟注入不计）`,
);

const costLabel = computed(() =>
  counts.value.llmCost !== null ? `¥${counts.value.llmCost.toFixed(2)}` : '—',
);
const costTitle = computed(
  () =>
    `${scopePrefix.value}LLM 调用花费（按 model.toml 所配单价折算的估算值，非服务商实际扣费；${cadenceNote.value}）`,
);

const tokensLabel = computed(() =>
  llmTotals.value.totalTokens !== null ? formatCountCompact(llmTotals.value.totalTokens) : '—',
);

const cacheRateLabel = computed(() => {
  const rate = llmTotals.value.cacheHitRate;
  return rate !== null ? `${Math.round(rate * 100)}%` : '—';
});
</script>

<template>
  <div class="scoreboard" aria-label="实时计分板">
    <div class="scoreboard-group">
      <span class="group-cap">{{ replayMode ? '该场' : '本场' }}</span>
      <span class="pill mono" :title="durationTitle">
        <span class="pill-label">时长</span>{{ durationLabel }}
      </span>
      <span class="pill mono" :title="speechTitle">
        <span class="pill-label">发言</span>{{ counts.speechCount }}
      </span>
      <span class="pill mono" :title="danmakuTitle">
        <span class="pill-label">弹幕</span>{{ counts.danmakuCount }}
      </span>
      <span class="pill mono" :title="giftTitle">
        <span class="pill-label">礼物</span>{{ giftLabel }}
      </span>
      <span class="pill mono" :title="visitorTitle">
        <span class="pill-label">进场</span>{{ visitorLabel }}
      </span>
      <span class="pill mono" :title="likeTitle">
        <span class="pill-label">点赞</span>{{ likeLabel }}
      </span>
      <span class="pill mono" :title="costTitle">
        <span class="pill-label">花费</span>{{ costLabel }}
      </span>
    </div>
    <div class="group-divider" aria-hidden="true" />
    <div class="scoreboard-group">
      <span class="group-cap">进程累计</span>
      <span class="pill mono" title="LLM token 用量汇总（进程累计口径）">
        <span class="pill-label">tokens</span>{{ tokensLabel }}
      </span>
      <span
        class="pill mono"
        title="缓存命中率 = cache_hit / prompt_tokens（进程累计口径；— 表示上游未上报）"
      >
        <span class="pill-label">缓存</span>{{ cacheRateLabel }}
      </span>
    </div>
  </div>
</template>

<style scoped>
.scoreboard {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: stretch;
}

.scoreboard-group {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

/* 组名：口径标注（对齐首页 stats-strip 的窗口小标做法） */
.group-cap {
  font-size: 10px;
  color: var(--text-placeholder);
}

.group-divider {
  width: 1px;
  align-self: stretch;
  background: var(--border-color-light);
}

.pill {
  display: inline-flex;
  align-items: baseline;
  gap: 4px;
  padding: 2px 10px;
  border-radius: 999px;
  border: 1px solid var(--border-color);
  font-size: 12px;
  color: var(--text-primary);
  background: var(--bg-card);
}

.pill-label {
  font-size: 11px;
  color: var(--text-secondary);
}
</style>
