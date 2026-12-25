<template>
  <section class="score-board" aria-label="记分板">
    <div v-for="group in groups" :key="group.label" class="score-group">
      <div class="score-group-label">{{ group.label }}</div>
      <div
        v-for="item in group.items"
        :key="`${group.label}-${item.label}`"
        class="score-item"
        :class="{ 'is-dim': item.dimmed }"
      >
        <span v-if="item.level" class="score-dot" :class="`is-${item.level}`" />
        <span class="score-k">{{ item.label }}</span>
        <component :is="item.link ? 'router-link' : 'span'" class="score-v" :to="item.link">
          {{ item.value }}
        </component>
        <span v-if="item.unit" class="score-u">{{ item.unit }}</span>
        <span v-if="item.sub" class="score-sub">{{ item.sub }}</span>
        <span v-if="item.delta" class="score-d">{{ item.delta }}</span>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
/**
 * 记分板：一排五组（内容/节奏/模型资源/游戏与任务/链路与工具），大号
 * tabular-nums 数字 + 单位 + Δ（对比上一场，compare 提供时显示）。异常项
 * 红/黄色点前置（沿用异常前置排序原则）；最长沉默/最慢决策数字带回看跳转。
 * 原 chips 条的弹幕/礼物/SC/人气/累计观看/进入并入"内容"组，零值互动项降
 * 饱和沿用。本组件只做"计算 + 染色"，不做告警判定——阈值为前端常量
 * （utils/sessionReview）。
 */
import { computed } from 'vue';
import type { SessionReviewResponse } from '@/types';
import {
  SILENCE_RED_MS,
  SILENCE_YELLOW_MS,
  TTS_FAILED_RED,
  TTS_FAILED_YELLOW,
  deltaLabel,
  formatMsAsSeconds,
  latencyLevel,
  slowCallsLevel,
} from '@/utils/sessionReview';
import { consoleReplayLink } from '@/utils/sessionReview';

/** 单个记分板指标项 */
interface ScoreItem {
  label: string;
  /** 已格式化的主数值 */
  value: string;
  /** 单位（条/次/笔/秒…） */
  unit?: string;
  /** 附加小字（如"12 败 · 3 取消"） */
  sub?: string;
  /** 对比上一场的 Δ 标签（无对照为空） */
  delta?: string;
  /** 异常色点 */
  level?: 'red' | 'yellow';
  /** 回看跳转链接（沉默/最慢决策锚点） */
  link?: string;
  /** 零值弱信息降饱和 */
  dimmed?: boolean;
}

interface ScoreGroup {
  label: string;
  items: ScoreItem[];
}

const props = defineProps<{ review: SessionReviewResponse }>();

/** 上一场对照指标的当前值/上一场值（同口径才可比，缺失为 null 不显示 Δ） */
function prevMetric(metric: keyof NonNullable<SessionReviewResponse['compare']>['previous']): {
  current: number;
  previous: number | null;
} | null {
  const prev = props.review.compare?.previous;
  if (!prev) return null;
  const map: Record<string, { current: number; previous: number }> = {
    speech_count: { current: props.review.speech.count, previous: prev.speech_count },
    danmaku_count: { current: props.review.chips.danmaku_count, previous: prev.danmaku_count },
    decision_count: { current: props.review.decisions.total, previous: prev.decision_count ?? 0 },
    game_event_count: { current: props.review.game.total, previous: prev.game_event_count },
    llm_cost: { current: props.review.llm.overall.cost, previous: prev.llm_cost },
    llm_slow_calls: { current: props.review.llm.overall.slow_calls, previous: prev.llm_slow_calls },
  };
  const pair = map[metric];
  return pair ? { current: pair.current, previous: pair.previous } : null;
}

function deltaFor(metric: string): string | undefined {
  const pair = prevMetric(metric as never);
  if (!pair) return undefined;
  return deltaLabel(pair.current, pair.previous) ?? undefined;
}

const groups = computed<ScoreGroup[]>(() => {
  const r = props.review;

  // 内容组：场内发言 + 原 chips 条的互动计数（零值互动降饱和）
  const giftCny = r.chips.gift_total_cny;
  const scCny = r.chips.super_chat_total_cny;
  const content: ScoreItem[] = [
    {
      label: '场内发言',
      value: String(r.speech.count),
      unit: '条',
      delta: deltaFor('speech_count'),
    },
    {
      label: '弹幕',
      value: String(r.chips.danmaku_count),
      delta: deltaFor('danmaku_count'),
      dimmed: r.chips.danmaku_count === 0,
    },
    { label: '进入', value: String(r.chips.enter_count), dimmed: r.chips.enter_count === 0 },
    {
      label: '礼物',
      value: String(r.chips.gift_count),
      unit: giftCny != null && giftCny > 0 ? `¥${giftCny.toFixed(2)}` : undefined,
      dimmed: r.chips.gift_count === 0,
    },
    {
      label: 'SC',
      value: String(r.chips.super_chat_count),
      unit: scCny != null && scCny > 0 ? `¥${scCny.toFixed(2)}` : undefined,
      dimmed: r.chips.super_chat_count === 0,
    },
    { label: '人气', value: String(r.session.heat), dimmed: r.session.heat === 0 },
    // 累计观看人次（UV 口径；协议无"当前在线"推送，viewer_count 恒 0 不上屏）
    {
      label: '累计观看',
      value: String(r.session.audience_total),
      dimmed: r.session.audience_total === 0,
    },
    // 到场人数（进房明细去重观众数；发言之外的沉默到场者也算到过）
    {
      label: '到场',
      value: String(r.chips.distinct_visitor_count),
      unit: '人',
      dimmed: r.chips.distinct_visitor_count === 0,
    },
  ];

  // 节奏组：沉默/最慢决策数字承载回看跳转（时间条退役后的锚点所在）
  const silenceMs = r.speech.longest_silence_ms;
  const silenceLevel =
    silenceMs !== null && silenceMs > SILENCE_RED_MS
      ? 'red'
      : silenceMs !== null && silenceMs > SILENCE_YELLOW_MS
        ? 'yellow'
        : null;
  const rhythm: ScoreItem[] = [
    {
      label: '最长沉默',
      value: formatMsAsSeconds(silenceMs),
      unit: silenceMs !== null ? 's' : undefined,
      level: silenceLevel ?? undefined,
      link:
        r.speech.longest_silence_start_ms != null
          ? consoleReplayLink(r.session.live_session_id, r.speech.longest_silence_start_ms)
          : undefined,
    },
    {
      label: '决策',
      value: String(r.decisions.total),
      unit: '次',
      delta: deltaFor('decision_count'),
    },
    {
      label: '决策→发言',
      value: formatMsAsSeconds(r.decisions.latency.p90_ms),
      unit: 's p90',
      level: latencyLevel(r.decisions.latency.p90_ms) ?? undefined,
      link:
        r.decisions.latency.max_at_ms != null
          ? consoleReplayLink(r.session.live_session_id, r.decisions.latency.max_at_ms)
          : undefined,
    },
  ];

  // 模型资源组
  const hitRate = r.llm.overall.cache_hit_rate;
  const resources: ScoreItem[] = [
    {
      label: 'LLM 失败',
      value: String(r.llm.overall.failed_calls),
      unit: `/ ${r.llm.overall.calls} 笔`,
      level: r.llm.overall.failed_calls > 0 ? 'yellow' : undefined,
    },
    {
      label: '慢调用',
      value: String(r.llm.overall.slow_calls),
      unit: '笔',
      level: slowCallsLevel(r.llm.overall.slow_calls) ?? undefined,
      delta: deltaFor('llm_slow_calls'),
    },
    {
      label: '缓存命中',
      value: hitRate === null ? '—' : String(Math.round(hitRate * 100)),
      unit: hitRate === null ? undefined : '%',
    },
    { label: '费用', value: `¥${r.llm.overall.cost.toFixed(2)}`, delta: deltaFor('llm_cost') },
  ];

  // 游戏与任务组
  const tasks = r.tasks;
  const taskSub = [
    tasks.failed_count ? `${tasks.failed_count} 败` : '',
    tasks.cancelled_count ? `${tasks.cancelled_count} 取消` : '',
    tasks.partial_count ? `${tasks.partial_count} 部分` : '',
  ]
    .filter(Boolean)
    .join(' · ');
  const gameTasks: ScoreItem[] = [
    {
      label: '场内事件',
      value: String(r.game.total),
      unit: '次',
      delta: deltaFor('game_event_count'),
    },
    {
      label: '任务终态',
      value: String(tasks.succeeded_count),
      unit: '成',
      sub: taskSub || undefined,
      level: tasks.failed_count >= 5 ? 'yellow' : undefined,
    },
    {
      label: '死亡',
      value: String(r.game.died_count),
      sub: r.game.dimension_changed_count ? `跨维度 ${r.game.dimension_changed_count}` : undefined,
    },
  ];

  // 链路与工具组
  const ttsBad = r.tts.failed_count + r.tts.dropped_count;
  const toolError = r.tools.by_side.reduce((sum, side) => sum + side.error_count, 0);
  const toolRate = r.tools.total > 0 ? toolError / r.tools.total : 0;
  const linkTools: ScoreItem[] = [
    {
      label: 'TTS 失败',
      value: String(r.tts.failed_count),
      unit: `/ ${r.tts.utterance_count} 句`,
      level: ttsBad >= TTS_FAILED_RED ? 'red' : ttsBad >= TTS_FAILED_YELLOW ? 'yellow' : undefined,
    },
    {
      label: '发言→出声',
      value: formatMsAsSeconds(r.tts.speak_latency.p90_ms),
      unit: 's p90',
    },
    {
      label: '工具调用',
      value: String(r.tools.total),
      unit: '笔',
      sub: r.tools.total > 0 ? `失败率 ${(toolRate * 100).toFixed(1)}%` : undefined,
      level: toolRate > 0.2 ? 'red' : toolRate > 0.05 ? 'yellow' : undefined,
    },
  ];

  const groups: ScoreGroup[] = [
    { label: '内容', items: content },
    { label: '节奏', items: rhythm },
    { label: '模型资源', items: resources },
    { label: '游戏与任务', items: gameTasks },
    { label: '链路与工具', items: linkTools },
  ];
  // 异常前置：组内有色点的项排到组首（红前黄后），其余保持原顺序
  for (const group of groups) {
    group.items.sort((a, b) => {
      const rank = (item: ScoreItem): number =>
        item.level === 'red' ? 0 : item.level === 'yellow' ? 1 : 2;
      return rank(a) - rank(b);
    });
  }
  return groups;
});
</script>

<style scoped>
/* 五组一排，1280 宽下自动换行（flex wrap + 组最小宽） */
.score-board {
  display: flex;
  flex-wrap: wrap;
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  padding: 4px 0;
}

.score-group {
  padding: 10px 22px;
  border-right: 1px solid var(--border-color-light);
  flex: 1;
  min-width: 150px;
}

.score-group:last-child {
  border-right: none;
}

.score-group-label {
  font-size: 12px;
  color: var(--text-secondary);
  margin-bottom: 2px;
}

.score-item {
  display: flex;
  align-items: baseline;
  gap: 6px;
  padding: 3px 0;
}

.score-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex: none;
  align-self: center;
}

.score-dot.is-red {
  background: var(--color-danger);
}

.score-dot.is-yellow {
  background: var(--color-warning);
}

.score-k {
  font-size: 12.5px;
  color: var(--text-secondary);
  min-width: 5.5em;
}

.score-v {
  font-size: 22px;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.01em;
  color: inherit;
  text-decoration: none;
}

a.score-v:hover {
  text-decoration: underline;
}

.score-u {
  font-size: 12px;
  color: var(--text-secondary);
}

.score-sub {
  font-size: 11.5px;
  color: var(--text-secondary);
}

.score-d {
  font-size: 11.5px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}

/* 零值互动项降饱和弱化 */
.is-dim {
  opacity: 0.45;
}

@media (min-width: 1600px) {
  .score-group {
    padding: 12px 30px;
  }

  .score-v {
    font-size: 25px;
  }
}
</style>
