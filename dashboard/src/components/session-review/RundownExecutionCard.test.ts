// @vitest-environment happy-dom
// RundownExecutionCard 的"占全场"列（8px 微条 + 百分比）测试

import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import RundownExecutionCard from './RundownExecutionCard.vue';
import type { SessionRundownExecutionResponse } from '@/types';

const START = 1_700_000_000_000;

function makeRundown(): SessionRundownExecutionResponse {
  return {
    live_session_id: 9,
    rundown_id: 'r1',
    segments: [
      {
        seg_index: 0,
        seg_id: 's0',
        seg_title: '开场交代',
        entered_at_ms: START,
        left_at_ms: START + 100_000,
        dwell_ms: 100_000,
        expected_ms: 300_000,
        pause_ms: 0,
        pause_count: 0,
        by: 'agent',
        action: 'begin',
      },
      {
        seg_index: 1,
        seg_id: 's1',
        seg_title: '推进主段',
        entered_at_ms: START + 100_000,
        left_at_ms: START + 900_000,
        dwell_ms: 800_000,
        expected_ms: 2_400_000,
        pause_ms: 0,
        pause_count: 0,
        by: 'agent',
        action: 'begin',
      },
    ],
    planned_segments: [],
    pause_total_ms: 0,
    transitions_count: 2,
  };
}

describe('RundownExecutionCard 占全场列', () => {
  it('每行渲染占比微条与百分比，占比按停留占总停留计', () => {
    const wrapper = mount(RundownExecutionCard, { props: { rundown: makeRundown() } });
    const shares = wrapper.findAll('.rundown-share');
    expect(shares).toHaveLength(2);
    // 总停留 900s：开场 100/900 ≈ 11.1%，主段 800/900 ≈ 88.9%
    expect(shares[0].text()).toContain('11.1%');
    expect(shares[1].text()).toContain('88.9%');
    expect(shares[0].find('.share-bar i').attributes('style')).toContain('width: 11.1%');
  });

  it('未封口环节（停留到收播）也计占比', () => {
    const rundown = makeRundown();
    rundown.segments[1].left_at_ms = null;
    const wrapper = mount(RundownExecutionCard, { props: { rundown } });
    expect(wrapper.findAll('.rundown-share')).toHaveLength(2);
  });
});
