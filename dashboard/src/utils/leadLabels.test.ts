// leadLabels.ts 主控权交接展示标签的测试

import { describe, expect, it } from 'vitest';

import { formatLeadReasonLabel, formatLeadRoleLabel, handoverBriefOf } from './leadLabels';

describe('formatLeadRoleLabel', () => {
  it('streamer 与空串映射为主播主控，游戏名带括号标注', () => {
    expect(formatLeadRoleLabel('streamer')).toBe('主播主控');
    expect(formatLeadRoleLabel('')).toBe('主播主控');
    expect(formatLeadRoleLabel('minecraft')).toBe('游戏主控（minecraft）');
  });
});

describe('formatLeadReasonLabel', () => {
  it('覆盖后端真实固定原因码、前缀动态码与自定义说明透传', () => {
    // 调度与生命周期原因码
    expect(formatLeadReasonLabel('initial')).toBe('初始主播主控');
    expect(formatLeadReasonLabel('manual_override')).toBe('导演手动切换');
    expect(formatLeadReasonLabel('live_started')).toBe('开播同步主控');
    expect(formatLeadReasonLabel('live_ended')).toBe('直播场次结束');
    expect(formatLeadReasonLabel('rundown_changed')).toBe('流程单环节切换');
    expect(formatLeadReasonLabel('periodic_sync')).toBe('状态周期同步');
    expect(formatLeadReasonLabel('streamer_stop')).toBe('主播 Agent 停止');
    expect(formatLeadReasonLabel('lead_mode_streamer_only')).toBe('已设为固定主播主控');

    // 游戏侧故障、恢复与停止原因码
    expect(formatLeadReasonLabel('mcp_disconnected')).toBe('游戏连接断开，自动收回');
    expect(formatLeadReasonLabel('mcp_reconnected')).toBe('游戏连接恢复，重新评估主控');
    expect(formatLeadReasonLabel('agent_ready')).toBe('游戏 Agent 就绪，重新评估主控');
    expect(formatLeadReasonLabel('llm_unavailable')).toBe('模型不可用，自动收回');
    expect(formatLeadReasonLabel('llm_unsendable')).toBe('模型请求无法发送，自动收回');
    expect(formatLeadReasonLabel('llm_exception')).toBe('模型连续异常，自动收回');
    expect(formatLeadReasonLabel('agent_stopped')).toBe('游戏 Agent 已停止，自动收回');
    expect(formatLeadReasonLabel('game_unavailable')).toBe('游戏 Agent 不可用，自动收回');

    // 带前缀动态原因码：llm_fatal:<detail> 与 fallback_after_refuse:<detail>
    expect(formatLeadReasonLabel('llm_fatal:balance')).toBe('模型致命故障（余额不足），自动收回');
    expect(formatLeadReasonLabel('llm_fatal:auth')).toBe('模型致命故障（鉴权失败），自动收回');
    expect(formatLeadReasonLabel('llm_fatal:unreachable')).toBe(
      '模型致命故障（服务不可达），自动收回',
    );
    expect(formatLeadReasonLabel('llm_fatal:quota_exceeded')).toBe(
      '模型致命故障（quota_exceeded），自动收回',
    );
    expect(formatLeadReasonLabel('llm_fatal:')).toBe('模型致命故障，自动收回');
    expect(formatLeadReasonLabel('fallback_after_refuse:minecraft')).toBe(
      '目标拒收（minecraft），退回主播主控',
    );
    expect(formatLeadReasonLabel('fallback_after_refuse:')).toBe('目标拒收，退回主播主控');

    // 自定义说明原样透传，空白返回空串
    expect(formatLeadReasonLabel('玩家断线重试')).toBe('玩家断线重试');
    expect(formatLeadReasonLabel('   ')).toBe('');
  });
});

describe('handoverBriefOf', () => {
  it('缺省防御：脏形状 / 脏字段 / 全空记忆摘要都安全回退，不炸', () => {
    // 非对象记忆摘要
    expect(handoverBriefOf('oops')).toBeNull();
    expect(handoverBriefOf([1, 2])).toBeNull();
    // 脏字段：数字变字符串、数组混脏项
    expect(
      handoverBriefOf({
        segment_title: '  建房  ',
        expected_ms: 'not-a-number',
        operator_notes: ['ok', 42, null, '   '],
        recent_speech: 'not-an-array',
      }),
    ).toEqual({
      segment_id: '',
      segment_title: '建房',
      segment_goal: '',
      expected_ms: 0,
      save_name: '',
      memory_brief: '',
      operator_notes: ['ok'],
      recent_speech: [],
    });
    // 全空记忆摘要按无记忆摘要处理（segment_id 只有机器标识、无可读内容时不弹展开入口）
    expect(handoverBriefOf({ operator_notes: [] })).toBeNull();
    expect(handoverBriefOf({})).toBeNull();
  });
});
