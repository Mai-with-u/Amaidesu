/**
 * 场次复盘页纯函数（SessionReview.vue 与其单测共享）
 *
 * 设计纪律：本页不做 AI 参与的告警叙事——超阈染色阈值是前端常量，卡片副文案
 * 自带口径便于人工核验；体检结论条的判定也是前端纯函数（buildFindings），
 * 后端只出结构化数据不做判定。
 */

import type { RundownSegmentRun } from '@/types/rundown';
import type {
  CompareMetrics,
  CompareMetricsItem,
  InputTokenPoint,
  InputTokenSeries,
  SessionReviewResponse,
} from '@/types/review';

// ==================== 染色阈值常量（卡片副文案与阈值同源） ====================

/** 决策→发言时延 p90 超过 30s 染红（与设计定案/mockup 口径一致） */
export const LATENCY_P90_RED_MS = 30_000;
/** 慢调用超过 10 笔染黄 */
export const SLOW_CALLS_YELLOW = 10;

/**
 * 慢调用深链的统一耗时下限：取各 profile 阈值的最小值；无配置时用调用方
 * 从响应（default_slow_threshold_ms）取来的缺省兜底，本地不写死缺省值。
 */
export function minSlowThresholdMs(thresholds: Record<string, number>, defaultMs: number): number {
  const values = Object.values(thresholds);
  return values.length ? Math.min(...values) : defaultMs;
}

/** 决策→发言时延 p90 染色：>30s 红，否则无色 */
export function latencyLevel(p90Ms: number | null): 'red' | null {
  if (p90Ms !== null && p90Ms > LATENCY_P90_RED_MS) return 'red';
  return null;
}

/** 慢调用计数染色：>10 黄，否则无色 */
export function slowCallsLevel(count: number): 'yellow' | null {
  return count > SLOW_CALLS_YELLOW ? 'yellow' : null;
}

// ==================== 单笔输入 tokens 图（ECharts option 构造） ====================

/**
 * 已知 profile → 主题 CSS 变量名。折线颜色随主题换档（深浅两套域色），
 * 运行时经 readVar 读实际色值，canvas 不解析 CSS 变量所以不能直接写变量名。
 */
export const INPUT_TOKEN_PROFILE_COLOR_VARS: Record<string, string> = {
  planner: '--color-planner',
  minecraft: '--color-game',
};

/** 未知 profile 的兜底色变量（按排序下标依次取用，与域色同带） */
const FALLBACK_COLOR_VARS = ['--color-live', '--color-warning', '--color-primary', '--color-info'];

/**
 * 按 profile 名全集的排序下标取展示色（用表色圈与单笔输入 tokens 图折线共用
 * 同一入口，保证任意 profile 集合下同一 profile 恒为同色）。已知专色 profile
 * 不受下标影响；未知 profile 在全集缺席时按下标 0 兜底。
 *
 * readVar 读当前主题的 CSS 变量实际色值（useChartPalette 提供随主题重算的实现）。
 */
export function inputTokenColorForProfile(
  profile: string,
  allProfiles: string[],
  readVar: (name: string) => string,
): string {
  const knownVar = INPUT_TOKEN_PROFILE_COLOR_VARS[profile];
  if (knownVar) return readVar(knownVar);
  const index = [...new Set(allProfiles)].sort().indexOf(profile);
  const fallbackVar = FALLBACK_COLOR_VARS[(index < 0 ? 0 : index) % FALLBACK_COLOR_VARS.length];
  return readVar(fallbackVar);
}

// ==================== 展示标签 ====================

/** 缓存命中率 → 展示文案（未上报显示 —） */
export function cacheRateLabel(rate: number | null): string {
  return rate === null ? '—' : `${Math.round(rate * 100)}%`;
}

/**
 * 决策触发原因 → 展示文案。
 * 词表是后端触发原因封闭枚举（src/agents/streamer/trigger_cause.py）的对外字符串
 * 形态：批次刷新与调试类原值、主动发言类带 proactive: 前缀、控制台调试两种形态。
 * 未收录的新枚举值原样透出，出现频率高了再补表，不为未知值编造翻译。
 */
const TRIGGER_REASON_LABELS: Record<string, string> = {
  forced: '付费消息触发',
  batch_full: '弹幕攒满',
  window_expired: '聚合窗到期',
  idle_compensation: '冷场补足',
  'proactive:external': '主动·外部唤醒',
  'proactive:schedule': '主动·定时开麦',
  'proactive:cold': '主动·冷场开麦',
  'proactive:reminder': '主动·递话催醒',
  'proactive:rundown': '主动·流程单推进',
  'proactive:game': '主动·游戏待定夺',
  'proactive:game_lead_idle_fallback': '主动·游戏冷场兜底',
  'proactive:signoff': '主动·收播道别',
  'proactive:wrapup': '主动·准备下播',
  'proactive:resume': '主动·断线续播',
  'dashboard:debug_test': '调试·手动决策',
  'proactive:dashboard_debug': '调试·主动决策回合',
  unknown: '未知',
};

export function triggerReasonLabel(reason: string): string {
  return TRIGGER_REASON_LABELS[reason] ?? reason;
}

/**
 * 场间空窗判定的最小间隔：相邻两点跨场（session_id 变化）即断线，
 * 同场内间隔超过该值也断（防长时间无请求的直线伪影）。
 */
export const INPUT_TOKEN_GAP_MS = 5 * 60_000;

/**
 * 输入 token 序列 → ECharts 多折线数据（单位：千 tokens）。
 *
 * 跨场拼接：把每条序列按"场边界或超时间隔"切成多段（段内 null 收尾断线），
 * 时间轴共用，段间自然留出空窗空隙。返回 [时刻ms, 千tokens] 数组的数组，
 * 空隙由段切分表达（ECharts 对 null 值断线）。
 */
export function buildInputTokenChartData(
  series: InputTokenSeries[],
): { profile: string; data: [number, number | null][] }[] {
  return series.map(s => ({ profile: s.profile_name, data: splitInputTokenPoints(s.points) }));
}

/** 单条序列 → 断线分段数据（跨场/超时间隔处补 null 断点） */
export function splitInputTokenPoints(points: InputTokenPoint[]): [number, number | null][] {
  const data: [number, number | null][] = [];
  let prev: InputTokenPoint | null = null;
  for (const point of points) {
    const isBoundary =
      prev !== null &&
      (prev.session_id !== point.session_id ||
        point.timestamp_ms - prev.timestamp_ms > INPUT_TOKEN_GAP_MS);
    // 零输入笔在对数轴上不可画（log(0) 无定义），按断点处理
    const valueK = point.prompt_tokens / 1000;
    const value = valueK > 0 ? valueK : null;
    if (isBoundary) {
      // 断点：前段收尾 null + 新段起点（两线段间留出空窗）
      data.push([prev!.timestamp_ms, null]);
      data.push([point.timestamp_ms, value]);
    } else {
      data.push([point.timestamp_ms, value]);
    }
    prev = point;
  }
  return data;
}

// ==================== 展示辅助 ====================

/** 毫秒时长 → 紧凑中文标签（34.2 分钟 / 2 小时）；非整数保留一位小数 */
export function formatDurationMs(ms: number): string {
  if (ms <= 0) return '0 分钟';
  const minutes = ms / 60_000;
  if (minutes < 60) {
    return `${Number.isInteger(minutes) ? minutes : minutes.toFixed(1)} 分钟`;
  }
  const hours = minutes / 60;
  return `${Number.isInteger(hours) ? hours : hours.toFixed(1)} 小时`;
}

/** 毫秒 → 秒标签（时延卡展示口径） */
export function formatMsAsSeconds(ms: number | null): string {
  if (ms === null) return '—';
  return `${(ms / 1000).toFixed(1)}s`;
}

// ==================== 时刻锚定与流程单执行 ====================

/** 控制台回看深链：/live?session=<id>[&at=<ms>]（at=毫秒时刻，回看定位锚点） */
export function consoleReplayLink(sessionId: number, atMs?: number | null): string {
  return atMs != null ? `/live?session=${sessionId}&at=${atMs}` : `/live?session=${sessionId}`;
}

/** 实际停留超预计 25% 染黄（阈值前端常量，与卡片口径同源） */
export const DWELL_OVER_YELLOW_RATIO = 1.25;
/** 实际停留超预计一倍染红 */
export const DWELL_OVER_RED_RATIO = 2.0;

/**
 * 流程单环节停留染色：>2 倍预计红、>1.25 倍预计黄，否则无色。
 * 未封口（left_at 空）或无预计时长不参与比较，恒无色。
 */
export function dwellLevel(
  dwellMs: number,
  expectedMs: number | null,
  leftAtMs: number | null,
): 'red' | 'yellow' | null {
  if (leftAtMs === null || expectedMs === null || expectedMs <= 0 || dwellMs <= 0) return null;
  const ratio = dwellMs / expectedMs;
  if (ratio > DWELL_OVER_RED_RATIO) return 'red';
  if (ratio > DWELL_OVER_YELLOW_RATIO) return 'yellow';
  return null;
}

// ==================== 体检结论条（纯程序规则判定） ====================

/** 体检阈值常量（用户按设计稿默认采纳，见表 .omo/plans/session-review-dashboard.md 三节） */
/** 最长沉默：>120s 黄 / >300s 红 */
export const SILENCE_YELLOW_MS = 120_000;
export const SILENCE_RED_MS = 300_000;
/** 任务失败笔数：≥5 黄 / ≥15 红 */
export const TASK_FAILED_YELLOW = 5;
export const TASK_FAILED_RED = 15;
/** TTS 失败/丢弃合计：≥1 黄 / ≥5 红 */
export const TTS_FAILED_YELLOW = 1;
export const TTS_FAILED_RED = 5;
/** 工具失败率：>5% 黄 / >20% 红 */
export const TOOL_FAILURE_RATE_YELLOW = 0.05;
export const TOOL_FAILURE_RATE_RED = 0.2;
/** Δ 环比越幅（任一头行指标 vs 上一场）：超 ±30% 黄 */
export const DELTA_DRIFT_RATIO = 0.3;
/** 分布位置（近 10 场头行指标）：当前值落在后 20%（P20 以下）黄 */
export const DISTRIBUTION_P_CUT = 0.2;
/** 空窗段（发言间隔 >60s 的段数）：≥5 段黄 */
export const GAPS_YELLOW_COUNT = 5;

/** 体检结论一行的形状 */
export interface ReviewFinding {
  /** 检查项标识（调用方按 key 配跳转链接） */
  key: FindingKey;
  /** 严重度：red=异常（前置）、yellow=留意 */
  severity: 'red' | 'yellow';
  /** 检查名（如"发言间隔"） */
  label: string;
  /** 一句话结论（可含数字） */
  summary: string;
  /** 规则出处小字 */
  rule: string;
}

export type FindingKey =
  | 'dwell'
  | 'silence'
  | 'llm_failed'
  | 'latency_p90'
  | 'slow_calls'
  | 'task_failure'
  | 'tts'
  | 'tool_failure_rate'
  | 'delta_drift'
  | 'distribution'
  | 'gaps'
  | 'unknown_tool'
  | 'circuit';

/** buildFindings 的入参：复盘聚合之外的可选上下文（跳转链接在组件侧按 key 配） */
export interface FindingsInput {
  /** 流程单执行段（环节停留检查用；未装配/无数据时不做该检查） */
  rundownSegments?: RundownSegmentRun[];
}

export interface FindingsResult {
  /** 命中规则的检查项（异常在前、留意在后） */
  findings: ReviewFinding[];
  /** 未命中的检查名（折叠成"其余 N 项检查正常"一行） */
  normalChecks: string[];
}

/** 头行指标取值口径：对照指标 → 当前场取值（取不到为 null，跳过该指标的对照检查） */
const COMPARE_METRIC_READERS: Array<{
  key: keyof CompareMetrics;
  label: string;
  current: (r: SessionReviewResponse) => number | null;
  /** 值越高越好（cache_hit_rate 等比率同样适用；全部对照指标都是高=好方向） */
  fromItem: (item: CompareMetricsItem) => number | null;
}> = [
  {
    key: 'speech_count',
    label: '场内发言',
    current: r => r.speech.count,
    fromItem: item => item.speech_count,
  },
  {
    key: 'danmaku_count',
    label: '弹幕',
    current: r => r.chips.danmaku_count,
    fromItem: item => item.danmaku_count,
  },
  {
    key: 'decision_count',
    label: '决策',
    current: r => r.decisions.total,
    fromItem: item => item.decision_count,
  },
  {
    key: 'game_event_count',
    label: '游戏事件',
    current: r => r.game.total,
    fromItem: item => item.game_event_count,
  },
  {
    key: 'llm_cost',
    label: 'LLM 费用',
    current: r => r.llm.overall.cost,
    fromItem: item => item.llm_cost,
  },
];

/** 环节停留检查：取超预计比最严重的环节（无超预计环节则不命中） */
function dwellFinding(segments: RundownSegmentRun[]): ReviewFinding | null {
  let worst: { seg: RundownSegmentRun; ratio: number } | null = null;
  for (const seg of segments) {
    if (seg.left_at_ms === null || seg.expected_ms === null || seg.expected_ms <= 0) continue;
    if (seg.dwell_ms <= 0) continue;
    const ratio = seg.dwell_ms / seg.expected_ms;
    if (ratio > DWELL_OVER_YELLOW_RATIO && (!worst || ratio > worst.ratio)) {
      worst = { seg, ratio };
    }
  }
  if (!worst) return null;
  const severity = worst.ratio > DWELL_OVER_RED_RATIO ? 'red' : 'yellow';
  const title = worst.seg.seg_title || worst.seg.seg_id || `#${worst.seg.seg_index}`;
  return {
    key: 'dwell',
    severity,
    label: '环节节奏',
    summary: `环节 #${worst.seg.seg_index}「${title}」停留 ${formatDurationMs(worst.seg.dwell_ms)}，超预计 ${formatDurationMs(worst.seg.expected_ms ?? 0)} 的 ${worst.ratio.toFixed(1)} 倍`,
    rule: '规则：超预计 25% 黄 / 超一倍红（沿用现行阈值）',
  };
}

/** 数值对比越幅比 |Δ|/prev；prev<=0 不判（零基线无越幅可言） */
function driftRatio(current: number, previous: number): number | null {
  if (previous <= 0) return null;
  return Math.abs(current - previous) / previous;
}

/** Δ 环比越幅检查：任一头行指标 vs 上一场超 ±30% 出一条留意 */
function deltaDriftFinding(review: SessionReviewResponse): ReviewFinding | null {
  const prev = review.compare?.previous;
  if (!prev) return null;
  const drifted: string[] = [];
  for (const spec of COMPARE_METRIC_READERS) {
    const cur = spec.current(review);
    const before = spec.fromItem(prev);
    if (cur === null || before === null) continue;
    const ratio = driftRatio(cur, before);
    if (ratio !== null && ratio > DELTA_DRIFT_RATIO) {
      const arrow = cur > before ? '+' : '-';
      drifted.push(`${spec.label} ${arrow}${(ratio * 100).toFixed(0)}%`);
    }
  }
  if (!drifted.length) return null;
  return {
    key: 'delta_drift',
    severity: 'yellow',
    label: '环比越幅',
    summary: `对比上一场越幅：${drifted.join(' · ')}`,
    rule: `规则：任一头行指标环比超 ±${Math.round(DELTA_DRIFT_RATIO * 100)}% 出留意`,
  };
}

/** 分布位置检查：当前值落在近 10 场同指标的后 20%（P20 以下）出留意 */
function distributionFinding(review: SessionReviewResponse): ReviewFinding | null {
  const dist = review.compare?.distribution ?? [];
  if (dist.length < 2) return null;
  const weak: string[] = [];
  for (const spec of COMPARE_METRIC_READERS) {
    const current = spec.current(review);
    if (current === null) continue;
    const values = dist.map(spec.fromItem).filter((v): v is number => v !== null);
    if (isBelowP20(values, current)) {
      weak.push(spec.label);
    }
  }
  if (!weak.length) return null;
  return {
    key: 'distribution',
    severity: 'yellow',
    label: '分布位置',
    summary: `${weak.join(' · ')}落在近 ${dist.length} 场的后 ${Math.round(DISTRIBUTION_P_CUT * 100)}%`,
    rule: `规则：任一头行指标落近 10 场 P${Math.round(DISTRIBUTION_P_CUT * 100)} 以下出留意（抓渐进劣化）`,
  };
}

/**
 * 当前值是否落在样本的后 20%：升序排列后取 P20 分位边界值，当前值严格低于它
 * 即视为落在后 20%。样本不足 5 个不判（分位无意义）。
 */
export function isBelowP20(values: number[], current: number): boolean {
  if (values.length < 5) return false;
  const sorted = [...values].sort((a, b) => a - b);
  const cutIndex = Math.floor(sorted.length * DISTRIBUTION_P_CUT);
  return current < sorted[cutIndex];
}

/**
 * 体检结论判定：程序规则引擎（全部 13 项检查在阈值常量表里）。
 * 命中项独立成条（异常在前、留意在后），未命中检查名归入 normalChecks
 * 供折叠行展示；全部正常时 findings 为空。
 */
export function buildFindings(
  review: SessionReviewResponse,
  input: FindingsInput = {},
): FindingsResult {
  const hits: ReviewFinding[] = [];
  const normalChecks: string[] = [];
  const ALL_CHECK_NAMES = {
    dwell: '环节节奏',
    silence: '发言间隔',
    llm_failed: '模型资源失败',
    latency_p90: '决策→发言时延',
    slow_calls: '慢调用',
    task_failure: '任务账目',
    tts: '语音链路',
    tool_failure_rate: '工具健康',
    delta_drift: '环比越幅',
    distribution: '分布位置',
    gaps: '空窗段',
    unknown_tool: '未知工具调用',
    circuit: '熔断事件',
  } as const;

  const push = (name: keyof typeof ALL_CHECK_NAMES, finding: ReviewFinding | null): void => {
    if (finding) hits.push(finding);
    else normalChecks.push(ALL_CHECK_NAMES[name]);
  };

  // 环节节奏检查需要流程单数据：未提供时整体跳过（既不命中也不进"正常"清单）
  if (input.rundownSegments?.length) {
    push('dwell', dwellFinding(input.rundownSegments));
  }

  const silenceMs = review.speech.longest_silence_ms;
  let silence: ReviewFinding | null = null;
  if (silenceMs !== null && silenceMs > SILENCE_RED_MS) {
    silence = {
      key: 'silence',
      severity: 'red',
      label: '发言间隔',
      summary: `最长沉默 ${formatMsAsSeconds(silenceMs)}，超过 ${SILENCE_RED_MS / 1000}s`,
      rule: `规则：>${SILENCE_YELLOW_MS / 1000}s 黄 / >${SILENCE_RED_MS / 1000}s 红`,
    };
  } else if (silenceMs !== null && silenceMs > SILENCE_YELLOW_MS) {
    silence = {
      key: 'silence',
      severity: 'yellow',
      label: '发言间隔',
      summary: `最长沉默 ${formatMsAsSeconds(silenceMs)}`,
      rule: `规则：>${SILENCE_YELLOW_MS / 1000}s 黄 / >${SILENCE_RED_MS / 1000}s 红`,
    };
  }
  push('silence', silence);

  const llmFailed = review.llm.overall.failed_calls;
  push(
    'llm_failed',
    llmFailed > 0
      ? {
          key: 'llm_failed',
          severity: 'yellow',
          label: '模型资源失败',
          summary: `LLM 失败 ${llmFailed} 笔（共 ${review.llm.overall.calls} 笔）`,
          rule: '规则：失败 >0 笔出留意（沿用现行阈值）',
        }
      : null,
  );

  const p90 = review.decisions.latency.p90_ms;
  push(
    'latency_p90',
    p90 !== null && p90 > LATENCY_P90_RED_MS
      ? {
          key: 'latency_p90',
          severity: 'red',
          label: '决策→发言时延',
          summary: `p90 ${formatMsAsSeconds(p90)}，超过 ${LATENCY_P90_RED_MS / 1000}s`,
          rule: `规则：p90 >${LATENCY_P90_RED_MS / 1000}s 红（沿用现行阈值）`,
        }
      : null,
  );

  const slowCalls = review.llm.overall.slow_calls;
  push(
    'slow_calls',
    slowCalls > SLOW_CALLS_YELLOW
      ? {
          key: 'slow_calls',
          severity: 'yellow',
          label: '慢调用',
          summary: `慢调用 ${slowCalls} 笔，超过 ${SLOW_CALLS_YELLOW} 笔`,
          rule: `规则：>${SLOW_CALLS_YELLOW} 笔出留意（沿用现行阈值）`,
        }
      : null,
  );

  const taskFailed = review.tasks.failed_count;
  let taskFinding: ReviewFinding | null = null;
  if (taskFailed >= TASK_FAILED_RED) {
    taskFinding = {
      key: 'task_failure',
      severity: 'red',
      label: '任务账目',
      summary: `任务失败 ${taskFailed} 笔（终态 ${review.tasks.total} 笔），失败原因分布见明细段任务区`,
      rule: `规则：失败 ≥${TASK_FAILED_YELLOW} 笔黄 / ≥${TASK_FAILED_RED} 笔红`,
    };
  } else if (taskFailed >= TASK_FAILED_YELLOW) {
    taskFinding = {
      key: 'task_failure',
      severity: 'yellow',
      label: '任务账目',
      summary: `任务失败 ${taskFailed} 笔（终态 ${review.tasks.total} 笔），失败原因分布见明细段任务区`,
      rule: `规则：失败 ≥${TASK_FAILED_YELLOW} 笔黄 / ≥${TASK_FAILED_RED} 笔红`,
    };
  }
  push('task_failure', taskFinding);

  const ttsBad = review.tts.failed_count + review.tts.dropped_count;
  let ttsFinding: ReviewFinding | null = null;
  if (ttsBad >= TTS_FAILED_RED) {
    ttsFinding = {
      key: 'tts',
      severity: 'red',
      label: '语音链路',
      summary: `TTS 失败 ${review.tts.failed_count} 笔 · 丢弃 ${review.tts.dropped_count} 笔（共 ${review.tts.utterance_count} 句）`,
      rule: `规则：失败/丢弃 ≥${TTS_FAILED_YELLOW} 笔黄 / ≥${TTS_FAILED_RED} 笔红`,
    };
  } else if (ttsBad >= TTS_FAILED_YELLOW) {
    ttsFinding = {
      key: 'tts',
      severity: 'yellow',
      label: '语音链路',
      summary: `TTS 失败 ${review.tts.failed_count} 笔 · 丢弃 ${review.tts.dropped_count} 笔（共 ${review.tts.utterance_count} 句）`,
      rule: `规则：失败/丢弃 ≥${TTS_FAILED_YELLOW} 笔黄 / ≥${TTS_FAILED_RED} 笔红`,
    };
  }
  push('tts', ttsFinding);

  const toolTotal = review.tools.total;
  const toolError = review.tools.by_side.reduce((sum, side) => sum + side.error_count, 0);
  const toolRate = toolTotal > 0 ? toolError / toolTotal : 0;
  let toolFinding: ReviewFinding | null = null;
  if (toolRate > TOOL_FAILURE_RATE_RED) {
    toolFinding = {
      key: 'tool_failure_rate',
      severity: 'red',
      label: '工具健康',
      summary: `工具失败率 ${(toolRate * 100).toFixed(1)}%（失败 ${toolError} / ${toolTotal} 笔）`,
      rule: `规则：失败率 >${TOOL_FAILURE_RATE_YELLOW * 100}% 黄 / >${TOOL_FAILURE_RATE_RED * 100}% 红`,
    };
  } else if (toolRate > TOOL_FAILURE_RATE_YELLOW) {
    toolFinding = {
      key: 'tool_failure_rate',
      severity: 'yellow',
      label: '工具健康',
      summary: `工具失败率 ${(toolRate * 100).toFixed(1)}%（失败 ${toolError} / ${toolTotal} 笔）`,
      rule: `规则：失败率 >${TOOL_FAILURE_RATE_YELLOW * 100}% 黄 / >${TOOL_FAILURE_RATE_RED * 100}% 红`,
    };
  }
  push('tool_failure_rate', toolFinding);

  push('delta_drift', deltaDriftFinding(review));
  push('distribution', distributionFinding(review));

  push(
    'gaps',
    review.gaps.count >= GAPS_YELLOW_COUNT
      ? {
          key: 'gaps',
          severity: 'yellow',
          label: '空窗段',
          summary: `${review.gaps.count} 段发言间隔超过 ${review.gaps.threshold_ms / 1000}s（最长沉默只抓单段，这里抓多个中等空窗）`,
          rule: `规则：≥${GAPS_YELLOW_COUNT} 段出留意（段阈值 ${review.gaps.threshold_ms / 1000}s）`,
        }
      : null,
  );

  const unknownCount = review.tools.by_side.reduce((sum, side) => sum + side.unknown_tool_count, 0);
  push(
    'unknown_tool',
    unknownCount > 0
      ? {
          key: 'unknown_tool',
          severity: 'red',
          label: '未知工具调用',
          summary: `模型调用了不存在的工具 ${unknownCount} 笔（${review.tools.unknown_tool_names.join('、')}）`,
          rule: '规则：未知工具调用 >0 即红（模型幻觉工具名）',
        }
      : null,
  );

  const circuitCount = review.tools.by_side.reduce(
    (sum, side) => sum + side.circuit_tripped_count,
    0,
  );
  push(
    'circuit',
    circuitCount > 0
      ? {
          key: 'circuit',
          severity: 'red',
          label: '熔断事件',
          summary: `发生熔断短路 ${circuitCount} 笔（连续失败触发熔断后的撞闸调用）`,
          rule: '规则：熔断事件发生即红',
        }
      : null,
  );

  // 异常前置：红在前、黄在后，同级保持检查表顺序
  hits.sort((a, b) => (a.severity === b.severity ? 0 : a.severity === 'red' ? -1 : 1));
  return { findings: hits, normalChecks };
}

// ==================== 记分板 Δ 对照 ====================

/**
 * 记分板数值的上一场对照标签：prev 为 null（无上一场）返回 null 不显示；
 * 差值带方向符号，绝对值 ≥10 取整，否则保留一位小数。
 */
export function deltaLabel(current: number, previous: number | null): string | null {
  if (previous === null) return null;
  const diff = current - previous;
  const sign = diff > 0 ? '+' : diff < 0 ? '−' : '±';
  const abs = Math.abs(diff);
  const text = abs >= 10 ? String(Math.round(abs)) : abs.toFixed(1).replace(/\.0$/, '');
  return diff === 0 ? 'Δ±0' : `Δ${sign}${text}`;
}
