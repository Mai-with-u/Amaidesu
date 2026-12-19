// @vitest-environment happy-dom
// GameEventsCard 的类型 chips 筛选与文本搜索测试

import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import { ElInput } from 'element-plus';
import GameEventsCard from './GameEventsCard.vue';
import type { ReviewGameEventItem } from '@/types/review';

function item(eventType: string, message: string): ReviewGameEventItem {
  return { game: 'minecraft', event_type: eventType, message, timestamp_ms: 1_700_000_000_000 };
}

const game = {
  total: 4,
  by_type: { task_succeeded: 3, milestone: 1 },
  items: [
    item('task_succeeded', '走到了目的地'),
    item('milestone', '把拴绳当作拴着的船收掉'),
    item('task_succeeded', '繁殖了两头猪'),
    item('task_succeeded', '修好了桥'),
  ],
  truncated: false,
};

async function mountCard(): Promise<ReturnType<typeof mount>> {
  const wrapper = mount(GameEventsCard, {
    props: { game, sessionId: 7 },
    global: { components: { ElInput } },
  });
  return wrapper;
}

describe('GameEventsCard 类型筛选与搜索', () => {
  it('chips 带计数，默认显示全部事件', async () => {
    const wrapper = await mountCard();
    expect(wrapper.text()).toContain('全部');
    expect(wrapper.text()).toContain('task_succeeded');
    expect(wrapper.findAll('.game-item')).toHaveLength(4);
  });

  it('点类型 chip 只显示该类型事件，再点还原全部', async () => {
    const wrapper = await mountCard();
    const chip = wrapper.findAll('.game-chip').find(c => c.text().includes('milestone'))!;
    await chip.trigger('click');
    expect(wrapper.findAll('.game-item')).toHaveLength(1);
    expect(wrapper.text()).toContain('拴绳');

    await chip.trigger('click');
    expect(wrapper.findAll('.game-item')).toHaveLength(4);
  });

  it('文本搜索按消息内容过滤', async () => {
    const wrapper = await mountCard();
    const input = wrapper.find('input');
    await input.setValue('猪');
    const rows = wrapper.findAll('.game-item');
    expect(rows).toHaveLength(1);
    expect(rows[0].text()).toContain('繁殖');
  });

  it('无匹配时显示空态提示', async () => {
    const wrapper = await mountCard();
    await wrapper.find('input').setValue('不存在的关键词');
    expect(wrapper.text()).toContain('无匹配事件');
  });

  it('truncated 时保留"最近 N 条"披露', async () => {
    const wrapper = mount(GameEventsCard, {
      props: { game: { ...game, truncated: true }, sessionId: 7 },
      global: { components: { ElInput } },
    });
    expect(wrapper.text()).toContain('本场共 4 条');
  });
});
