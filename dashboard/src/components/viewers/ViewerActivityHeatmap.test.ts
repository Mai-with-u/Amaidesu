// @vitest-environment happy-dom
// 活跃热力图（ViewerActivityHeatmap.vue）挂载级薄测试
//
// 锁四件事：格子数 = 数据天数 + 周对齐空位（周一起始网格，首列前补白）；空数据
// 全灰（不出任何强度档）；月份标签按每月首格列定位渲染；星期标签与强度图例在
// 位。组件纯 CSS 渲染，无交互断言。

import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import ViewerActivityHeatmap from './ViewerActivityHeatmap.vue';
import type { ActivityDayPoint } from '@/types';

// 周六：周一起始网格下首列前补 5 个空位（周日~周五行）
const START = '2024-01-06';

function makeItems(counts: number[]): ActivityDayPoint[] {
  return counts.map((count, index) => {
    const date = new Date(`${START}T00:00:00`);
    date.setDate(date.getDate() + index);
    const month = `${date.getMonth() + 1}`.padStart(2, '0');
    const day = `${date.getDate()}`.padStart(2, '0');
    return { day: `${date.getFullYear()}-${month}-${day}`, count };
  });
}

describe('活跃热力图', () => {
  it('90 天数据渲染 90 个格子，首列前补周对齐空位，空数据全灰', () => {
    const wrapper = mount(ViewerActivityHeatmap, {
      props: { items: makeItems(new Array(90).fill(0)) },
    });

    // 真实格子 90 个 + 首日（周六）之前补 5 个空位（周一起始网格）；
    // 选择器限定 .heatmap-grid，排除图例里的同款小格
    expect(wrapper.findAll('.heatmap-grid .heat-cell:not(.is-blank)')).toHaveLength(90);
    expect(wrapper.findAll('.heatmap-grid .heat-cell.is-blank')).toHaveLength(5);
    // 全零不出任何强度档
    for (const level of [1, 2, 3, 4]) {
      expect(wrapper.findAll(`.heatmap-grid .heat-l${level}`)).toHaveLength(0);
    }
  });

  it('发言越多档位越高：最高档与最低档同时出现', () => {
    // 非零计数 [1,1,1,2,9] 的四分位切点为 1/1/2：1 落最低档、9 落最高档
    const wrapper = mount(ViewerActivityHeatmap, { props: { items: makeItems([1, 1, 1, 2, 9]) } });

    expect(wrapper.findAll('.heatmap-grid .heat-l1').length).toBeGreaterThanOrEqual(3);
    expect(wrapper.findAll('.heatmap-grid .heat-l4')).toHaveLength(1);
  });

  it('渲染月份标签、星期标签与强度图例', () => {
    // 1/6 起的 90 天跨 1/2/3/4 月，标签落在每月首格所在列
    const wrapper = mount(ViewerActivityHeatmap, {
      props: { items: makeItems(new Array(90).fill(0)) },
    });

    const months = wrapper.findAll('.month-label').map(label => label.text());
    expect(months).toEqual(['1月', '2月', '3月', '4月']);
    // 星期列固定三枚标签（一/三/五），图例五档小格 + 少/多文字
    const weekdays = wrapper.findAll('.weekday-label').map(label => label.text());
    expect(weekdays).toEqual(['一', '三', '五']);
    expect(wrapper.findAll('.legend-cell')).toHaveLength(5);
    expect(wrapper.find('.heatmap-legend').text()).toContain('少');
    expect(wrapper.find('.heatmap-legend').text()).toContain('多');
  });
});
