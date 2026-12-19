// @vitest-environment happy-dom
// ReviewToolsCard 的明细表、失败率染色与幻觉工具名披露测试

import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import ReviewToolsCard from './ReviewToolsCard.vue';
import type { ReviewTools } from '@/types/review';

function makeTools(): ReviewTools {
  return {
    total: 33,
    by_side: [
      {
        side: 'game',
        total: 13,
        success_count: 11,
        error_count: 2,
        rejected_count: 1,
        unknown_tool_count: 1,
        disabled_count: 0,
        circuit_tripped_count: 0,
        avg_duration_ms: 800,
        slowest_duration_ms: 8_200,
      },
      {
        side: 'streamer',
        total: 20,
        success_count: 20,
        error_count: 0,
        rejected_count: 0,
        unknown_tool_count: 0,
        disabled_count: 0,
        circuit_tripped_count: 0,
        avg_duration_ms: 100,
        slowest_duration_ms: 0,
      },
    ],
    by_tool: [
      {
        tool_name: 'minecraft.use',
        total: 10,
        success_count: 7,
        error_count: 3,
        rejected_count: 0,
        avg_duration_ms: 900,
        slowest_duration_ms: 8_200,
      },
      {
        tool_name: 'streamer_reply',
        total: 20,
        success_count: 20,
        error_count: 0,
        rejected_count: 0,
        avg_duration_ms: 100,
        slowest_duration_ms: 0,
      },
    ],
    unknown_tool_names: ['minecraft.fly'],
  };
}

describe('ReviewToolsCard', () => {
  it('按工具渲染明细行，分侧汇总展示', () => {
    const wrapper = mount(ReviewToolsCard, { props: { tools: makeTools() } });
    const text = wrapper.text();
    expect(text).toContain('minecraft.use');
    expect(text).toContain('streamer_reply');
    expect(text).toContain('游戏侧');
    expect(text).toContain('主播侧');
  });

  it('失败率 >20% 染红、>5% 染黄、零失败不染', () => {
    const wrapper = mount(ReviewToolsCard, { props: { tools: makeTools() } });
    // minecraft.use 失败 3/10 = 30% → 红
    const redCell = wrapper.find('.cell-red');
    expect(redCell.exists()).toBe(true);
    expect(redCell.text()).toBe('3');
    expect(wrapper.find('.cell-yellow').exists()).toBe(false);
  });

  it('幻觉工具名披露为备注行', () => {
    const wrapper = mount(ReviewToolsCard, { props: { tools: makeTools() } });
    expect(wrapper.text()).toContain('minecraft.fly');
  });

  it('零失败行的拒回与最慢一次显示占位符', () => {
    const wrapper = mount(ReviewToolsCard, { props: { tools: makeTools() } });
    const row = wrapper.findAll('tbody tr').find(r => r.text().includes('streamer_reply'))!;
    expect(row.text()).toContain('—');
  });
});
