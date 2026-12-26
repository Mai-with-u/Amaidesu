import { describe, expect, it } from 'vitest';
import {
  buildInputTokenChartData,
  cacheRateLabel,
  consoleReplayLink,
  dwellLevel,
  formatDurationMs,
  formatMsAsSeconds,
  inputTokenColorForProfile,
  latencyLevel,
  minSlowThresholdMs,
  slowCallsLevel,
  splitInputTokenPoints,
  triggerReasonLabel,
  INPUT_TOKEN_GAP_MS,
  INPUT_TOKEN_PROFILE_COLOR_VARS,
} from './sessionReview';
import type { InputTokenPoint } from '@/types/review';

function point(ts: number, tokens: number, session: number): InputTokenPoint {
  return { timestamp_ms: ts, prompt_tokens: tokens, session_id: session };
}

/** 测试用 CSS 变量读取替身：变量名 → 稳定色值，模拟主题运行时取色 */
function fakeReadVar(name: string): string {
  return `var${name}`;
}

describe('latencyLevel / slowCallsLevel', () => {
  it('p90 超过 30s 染红，空样本无色', () => {
    expect(latencyLevel(30_000)).toBeNull();
    expect(latencyLevel(30_001)).toBe('red');
    expect(latencyLevel(null)).toBeNull();
  });

  it('慢调用超过 10 笔染黄', () => {
    expect(slowCallsLevel(10)).toBeNull();
    expect(slowCallsLevel(11)).toBe('yellow');
  });
});

describe('splitInputTokenPoints', () => {
  it('跨场边界断线留空隙', () => {
    const data = splitInputTokenPoints([
      point(1_000, 10_000, 1),
      point(2_000, 20_000, 1),
      point(3_600_000, 30_000, 2),
    ]);
    expect(data).toEqual([
      [1_000, 10],
      [2_000, 20],
      [2_000, null],
      [3_600_000, 30],
    ]);
  });

  it('同场超时间隔同样断线', () => {
    const data = splitInputTokenPoints([
      point(0, 1_000, 1),
      point(INPUT_TOKEN_GAP_MS + 1, 2_000, 1),
    ]);
    expect(data).toEqual([
      [0, 1],
      [0, null],
      [INPUT_TOKEN_GAP_MS + 1, 2],
    ]);
  });

  it('空序列返回空数据', () => {
    expect(splitInputTokenPoints([])).toEqual([]);
  });

  it('零输入笔按断点处理（对数轴下 log(0) 无定义）', () => {
    const data = splitInputTokenPoints([
      point(1_000, 5_000, 1),
      point(2_000, 0, 1),
      point(3_000, 6_000, 1),
    ]);
    expect(data).toEqual([
      [1_000, 5],
      [2_000, null],
      [3_000, 6],
    ]);
  });
});

describe('buildInputTokenChartData', () => {
  it('按 profile 分组并换算千 tokens', () => {
    const result = buildInputTokenChartData([
      { profile_name: 'planner', points: [point(1_000, 123_456, 1)] },
    ]);
    expect(result).toEqual([{ profile: 'planner', data: [[1_000, 123.456]] }]);
  });
});

describe('配色与格式化', () => {
  it('已知 profile 按主题变量取色，未知 profile 按排序下标取兜底变量', () => {
    expect(inputTokenColorForProfile('planner', ['planner'], fakeReadVar)).toBe(
      fakeReadVar(INPUT_TOKEN_PROFILE_COLOR_VARS.planner),
    );
    expect(inputTokenColorForProfile('minecraft', ['planner'], fakeReadVar)).toBe(
      fakeReadVar(INPUT_TOKEN_PROFILE_COLOR_VARS.minecraft),
    );
    // 排序下标驱动兜底变量分配：排序后 alpha 第 0、zebra 第 3，取值不同
    const full = ['minecraft', 'planner', 'zebra-model', 'alpha-model'];
    expect(inputTokenColorForProfile('alpha-model', full, fakeReadVar)).not.toBe(
      inputTokenColorForProfile('zebra-model', full, fakeReadVar),
    );
    // 全集缺席时按下标 0 兜底，不抛错
    expect(inputTokenColorForProfile('ghost', [], fakeReadVar)).toBe(
      inputTokenColorForProfile('alpha-model', full, fakeReadVar),
    );
  });

  it('同 profile 在全集任意排列下取色一致（色圈与折线同色）', () => {
    const full = ['minecraft', 'planner', 'zebra-model', 'alpha-model'];
    for (const profile of full) {
      const fromFull = inputTokenColorForProfile(profile, full, fakeReadVar);
      // 传入子集或乱序全集，同一 profile 色不变
      expect(inputTokenColorForProfile(profile, [...full].reverse(), fakeReadVar)).toBe(fromFull);
    }
  });

  it('触发原因映射封闭词表，未收录原样透出', () => {
    expect(triggerReasonLabel('batch_full')).toBe('弹幕攒满');
    expect(triggerReasonLabel('proactive:signoff')).toBe('主动·收播道别');
    expect(triggerReasonLabel('proactive:wrapup')).toBe('主动·准备下播');
    expect(triggerReasonLabel('dashboard:debug_test')).toBe('调试·手动决策');
    expect(triggerReasonLabel('proactive:future_kind')).toBe('proactive:future_kind');
  });

  it('缓存命中率标签与时长秒标签', () => {
    expect(cacheRateLabel(null)).toBe('—');
    expect(cacheRateLabel(0.5)).toBe('50%');
    expect(cacheRateLabel(0.836)).toBe('84%');
    expect(formatDurationMs(2_052_000)).toBe('34.2 分钟');
    expect(formatDurationMs(7_200_000)).toBe('2 小时');
    expect(formatMsAsSeconds(35_300)).toBe('35.3s');
    expect(formatMsAsSeconds(null)).toBe('—');
  });

  it('慢调用深链耗时下限取各 profile 阈值最小值，无配置用注入的缺省', () => {
    expect(minSlowThresholdMs({ planner: 8_000, minecraft: 20_000 }, 15_000)).toBe(8_000);
    expect(minSlowThresholdMs({}, 15_000)).toBe(15_000);
    expect(minSlowThresholdMs({}, 9_000)).toBe(9_000);
  });

  it('响应携带的缺省兜底阈值被前端用作深链下限', () => {
    const review = healthyReview({
      default_slow_threshold_ms: 12_000,
      llm: {
        ...healthyReview().llm,
        slow_thresholds: {},
      },
    });
    expect(
      minSlowThresholdMs(review.llm.slow_thresholds ?? {}, review.default_slow_threshold_ms),
    ).toBe(12_000);
  });
});

describe('consoleReplayLink / dwellLevel', () => {
  it('回看深链：无 at 只带场次，有 at 追加时刻', () => {
    expect(consoleReplayLink(7)).toBe('/live?session=7');
    expect(consoleReplayLink(7, 1234)).toBe('/live?session=7&at=1234');
  });

  it('停留染色：超一倍红、超 25% 黄、未封口/无预计不比', () => {
    expect(dwellLevel(2_000_001, 1_000_000, 9_999)).toBe('red');
    expect(dwellLevel(1_300_000, 1_000_000, 9_999)).toBe('yellow');
    expect(dwellLevel(1_000_000, 1_000_000, 9_999)).toBeNull();
    // 未封口（仍在该环节）与无预计不参与比较
    expect(dwellLevel(9_999_999, 1_000, null)).toBeNull();
    expect(dwellLevel(9_999_999, null, 9_999)).toBeNull();
    expect(dwellLevel(0, 1_000, 9_999)).toBeNull();
  });
});

// ==================== 体检结论判定（buildFindings） ====================

import { buildFindings, deltaLabel, isBelowP20, type FindingsResult } from './sessionReview';
import type { SessionReviewResponse } from '@/types/review';

/** 体检判定的基线场：全部指标处于正常带（各检查项均不命中） */
function healthyReview(overrides: Partial<SessionReviewResponse> = {}): SessionReviewResponse {
  return {
    session: {
      live_session_id: 9,
      title: null,
      source: 'manual',
      started_at_ms: 0,
      ended_at_ms: 3_600_000,
      duration_ms: 3_600_000,
      heat: 0,
      viewer_count: 0,
      audience_total: 0,
    },
    window_start_ms: 0,
    window_end_ms: 3_600_000,
    chips: {
      danmaku_count: 10,
      enter_count: 2,
      distinct_visitor_count: 3,
      gift_count: 1,
      super_chat_count: 0,
      gift_total_cny: null,
      super_chat_total_cny: null,
    },
    speech: {
      count: 50,
      rate_per_min: 1,
      longest_silence_ms: 60_000,
      longest_silence_start_ms: null,
    },
    decisions: {
      total: 10,
      distribution: {},
      silent_count: 0,
      failed_count: 0,
      latency: { sample_count: 10, p50_ms: 1_000, p90_ms: 5_000, max_ms: 6_000, max_at_ms: null },
    },
    llm: {
      overall: {
        profile_name: '',
        calls: 100,
        slow_calls: 3,
        failed_calls: 0,
        prompt_tokens: 0,
        completion_tokens: 0,
        cache_hit_rate: 0.9,
        cost: 1,
        max_prompt_tokens: 0,
      },
      by_profile: [],
      slow_thresholds: {},
    },
    input_token_series: [],
    game: {
      total: 5,
      by_type: {},
      items: [],
      truncated: false,
      died_count: 0,
      dimension_changed_count: 0,
    },
    viewers: null,
    tasks: {
      total: 10,
      succeeded_count: 10,
      partial_count: 0,
      failed_count: 0,
      cancelled_count: 0,
      timeout_count: 0,
      undelivered_count: 0,
      closed_by_initiator_count: 0,
      status_counts: {},
      failure_reasons: {},
    },
    tts: {
      utterance_count: 50,
      failed_count: 0,
      dropped_count: 0,
      speak_latency: { sample_count: 0, p50_ms: null, p90_ms: null, max_ms: null },
    },
    tools: { total: 100, by_tool: [], by_side: [], unknown_tool_names: [] },
    compare: null,
    gaps: { threshold_ms: 60_000, count: 0, segments: [] },
    report_file: null,
    degraded: false,
    ...overrides,
  } as unknown as SessionReviewResponse;
}

function findingKeys(result: FindingsResult): string[] {
  return result.findings.map(f => f.key);
}

/** 构造带单侧工具统计的场（短路路径检查用） */
function withToolSide(
  base: SessionReviewResponse,
  side: Partial<SessionReviewResponse['tools']['by_side'][number]>,
): SessionReviewResponse {
  return {
    ...base,
    tools: {
      ...base.tools,
      by_side: [
        {
          side: 'game',
          total: 0,
          success_count: 0,
          error_count: 0,
          rejected_count: 0,
          unknown_tool_count: 0,
          disabled_count: 0,
          circuit_tripped_count: 0,
          avg_duration_ms: 0,
          slowest_duration_ms: 0,
          ...side,
        },
      ],
    },
  };
}

describe('buildFindings：全部正常', () => {
  it('各项均在正常带时 findings 为空，normalChecks 列全检查名', () => {
    const result = buildFindings(healthyReview());
    expect(result.findings).toEqual([]);
    expect(result.normalChecks).toContain('发言间隔');
    expect(result.normalChecks).toContain('任务账目');
    expect(result.normalChecks).toContain('工具健康');
    // 环节节奏需要流程单数据，未提供时不做该检查
    expect(result.normalChecks).not.toContain('环节节奏');
  });
});

describe('buildFindings：沉默阈值三档', () => {
  it('>120s 黄、>300s 红、<=120s 不命中', () => {
    const withSilence = (ms: number | null): SessionReviewResponse =>
      healthyReview({
        speech: {
          count: 1,
          rate_per_min: null,
          longest_silence_ms: ms,
          longest_silence_start_ms: null,
        },
      });
    const yellow = buildFindings(withSilence(121_000));
    expect(yellow.findings.find(f => f.key === 'silence')?.severity).toBe('yellow');
    const red = buildFindings(withSilence(301_000));
    expect(red.findings.find(f => f.key === 'silence')?.severity).toBe('red');
    expect(findingKeys(buildFindings(withSilence(120_000)))).not.toContain('silence');
  });
});

describe('buildFindings：任务失败阈值三档', () => {
  it('>=5 黄、>=15 红、<5 不命中', () => {
    const withFailed = (failed: number): SessionReviewResponse =>
      healthyReview({ tasks: { ...healthyReview().tasks, failed_count: failed, total: 20 } });
    expect(
      buildFindings(withFailed(5)).findings.find(f => f.key === 'task_failure')?.severity,
    ).toBe('yellow');
    expect(
      buildFindings(withFailed(15)).findings.find(f => f.key === 'task_failure')?.severity,
    ).toBe('red');
    expect(findingKeys(buildFindings(withFailed(4)))).not.toContain('task_failure');
  });
});

describe('buildFindings：TTS 失败/丢弃阈值三档', () => {
  it('>=1 黄、>=5 红、0 不命中', () => {
    const withTts = (failed: number, dropped: number): SessionReviewResponse =>
      healthyReview({
        tts: { ...healthyReview().tts, failed_count: failed, dropped_count: dropped },
      });
    expect(buildFindings(withTts(1, 0)).findings.find(f => f.key === 'tts')?.severity).toBe(
      'yellow',
    );
    expect(buildFindings(withTts(3, 2)).findings.find(f => f.key === 'tts')?.severity).toBe('red');
    expect(findingKeys(buildFindings(withTts(0, 0)))).not.toContain('tts');
  });
});

describe('buildFindings：工具失败率与短路路径', () => {
  const base = healthyReview();

  it('失败率 >5% 黄、>20% 红，阈值上不命中', () => {
    expect(
      buildFindings(
        withToolSide(base, { total: 100, success_count: 94, error_count: 6 }),
      ).findings.find(f => f.key === 'tool_failure_rate')?.severity,
    ).toBe('yellow');
    expect(
      buildFindings(
        withToolSide(base, { total: 100, success_count: 79, error_count: 21 }),
      ).findings.find(f => f.key === 'tool_failure_rate')?.severity,
    ).toBe('red');
    expect(
      findingKeys(
        buildFindings(withToolSide(base, { total: 100, success_count: 95, error_count: 5 })),
      ),
    ).not.toContain('tool_failure_rate');
  });

  it('未知工具调用 >0 即红；熔断短路 >0 即红', () => {
    const unknown = buildFindings(
      withToolSide(base, { total: 10, rejected_count: 1, unknown_tool_count: 1 }),
    );
    expect(unknown.findings.find(f => f.key === 'unknown_tool')?.severity).toBe('red');
    const circuit = buildFindings(
      withToolSide(base, { total: 10, rejected_count: 2, circuit_tripped_count: 2 }),
    );
    expect(circuit.findings.find(f => f.key === 'circuit')?.severity).toBe('red');
    const clean = buildFindings(withToolSide(base, { total: 10 }));
    expect(findingKeys(clean)).not.toContain('unknown_tool');
    expect(findingKeys(clean)).not.toContain('circuit');
  });
});

describe('buildFindings：空窗段与环节停留', () => {
  it('空窗段 >=5 段黄，<5 不命中', () => {
    const gaps = healthyReview({ gaps: { threshold_ms: 60_000, count: 5, segments: [] } });
    expect(buildFindings(gaps).findings.find(f => f.key === 'gaps')?.severity).toBe('yellow');
    expect(findingKeys(buildFindings(healthyReview()))).not.toContain('gaps');
  });

  it('环节停留超预计 25% 黄、超一倍红，取最严重环节', () => {
    const makeSeg = (index: number, title: string, dwellMs: number) => ({
      seg_index: index,
      seg_id: `s${index}`,
      seg_title: title,
      entered_at_ms: index,
      left_at_ms: index + 1,
      dwell_ms: dwellMs,
      expected_ms: 1_000_000,
      pause_ms: 0,
      pause_count: 0,
      by: 'agent',
      action: 'begin',
    });
    const red = buildFindings(healthyReview(), {
      rundownSegments: [makeSeg(0, '开场', 1_100_000), makeSeg(1, '主段', 2_100_000)],
    });
    expect(red.findings.find(f => f.key === 'dwell')?.severity).toBe('red');
    expect(red.findings.find(f => f.key === 'dwell')?.summary).toContain('主段');
    const yellow = buildFindings(healthyReview(), {
      rundownSegments: [makeSeg(0, '开场', 1_300_000)],
    });
    expect(yellow.findings.find(f => f.key === 'dwell')?.severity).toBe('yellow');
  });
});

describe('buildFindings：Δ 环比越幅与分布位置', () => {
  /** 上一场/分布条目工厂 */
  const item = (id: number, speechCount: number) => ({
    live_session_id: id,
    started_at_ms: id,
    speech_count: speechCount,
    danmaku_count: 10,
    decision_count: 10,
    game_event_count: 5,
    llm_cost: 1,
    llm_failed_calls: 0,
    llm_slow_calls: 3,
    cache_hit_rate: null,
  });

  it('任一头行指标 vs 上一场超 ±30% 出留意', () => {
    // 当前发言 50 vs 上场 100 → -50% 越幅
    const review = healthyReview({ compare: { previous: item(8, 100), distribution: [] } });
    const result = buildFindings(review);
    expect(result.findings.find(f => f.key === 'delta_drift')?.severity).toBe('yellow');
    expect(result.findings.find(f => f.key === 'delta_drift')?.summary).toContain('场内发言');
  });

  it('越幅在 ±30% 内不命中', () => {
    const review = healthyReview({ compare: { previous: item(8, 55), distribution: [] } });
    expect(findingKeys(buildFindings(review))).not.toContain('delta_drift');
  });

  it('isBelowP20：严格低于 P20 边界为真，边界值与高位为假，样本 <5 不判', () => {
    // 10 个样本，升序后 sorted[2] = 30；当前 <30 为真
    expect(isBelowP20([10, 20, 30, 40, 50, 60, 70, 80, 90, 100], 29)).toBe(true);
    expect(isBelowP20([10, 20, 30, 40, 50, 60, 70, 80, 90, 100], 30)).toBe(false);
    expect(isBelowP20([10, 20, 30, 40, 50, 60, 70, 80, 90, 100], 100)).toBe(false);
    expect(isBelowP20([1, 2, 3, 4], 1)).toBe(false);
  });

  it('当前指标落近 10 场后 20% 出留意', () => {
    const distribution = [100, 90, 80, 70, 60, 50, 40, 30, 20, 15].map((v, i) => item(i, v));
    const review = healthyReview({
      speech: {
        count: 12,
        rate_per_min: null,
        longest_silence_ms: null,
        longest_silence_start_ms: null,
      },
      compare: { previous: distribution[0], distribution },
    });
    const result = buildFindings(review);
    expect(result.findings.find(f => f.key === 'distribution')?.severity).toBe('yellow');
    expect(result.findings.find(f => f.key === 'distribution')?.summary).toContain('场内发言');
  });
});

describe('buildFindings：异常前置排序', () => {
  it('红条目排在黄条目之前', () => {
    const review = healthyReview({
      speech: {
        count: 1,
        rate_per_min: null,
        longest_silence_ms: 301_000,
        longest_silence_start_ms: null,
      },
      tasks: { ...healthyReview().tasks, failed_count: 5, total: 20 },
    });
    const result = buildFindings(review);
    expect(result.findings[0].severity).toBe('red');
    expect(result.findings[result.findings.length - 1].severity).toBe('yellow');
  });
});

describe('deltaLabel', () => {
  it('带方向符号；无上一场返回 null；整数差取整', () => {
    expect(deltaLabel(12, null)).toBeNull();
    expect(deltaLabel(12, 10)).toBe('Δ+2');
    expect(deltaLabel(8, 10)).toBe('Δ−2');
    expect(deltaLabel(10, 10)).toBe('Δ±0');
    expect(deltaLabel(120, 100)).toBe('Δ+20');
  });
});
