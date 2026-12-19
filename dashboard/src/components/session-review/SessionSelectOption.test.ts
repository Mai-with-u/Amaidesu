// @vitest-environment happy-dom
// SessionSelectOption 的两行制渲染测试：第二行概览（备注优先）与无概览不渲染第二行

import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import SessionSelectOption from './SessionSelectOption.vue';
import type { LiveSessionItem, SessionKind } from '@/types';

function makeSession(
  id: number,
  options: {
    title?: string;
    ended?: boolean;
    startedAtMs?: number;
    kind?: SessionKind;
    notes?: string | null;
    overview?: string | null;
  } = {},
): LiveSessionItem {
  const startedAt = options.startedAtMs ?? 1_700_000_000_000 + id * 3_600_000;
  return {
    live_session_id: id,
    source: 'manual',
    kind: options.kind ?? 'live',
    title: options.title ?? `第 ${id} 场`,
    notes: options.notes ?? null,
    room_id: 'room-1',
    platform: 'bilibili',
    started_at_ms: startedAt,
    ended_at_ms: options.ended === false ? null : startedAt + 1_800_000,
    message_count: 12,
    is_active: options.ended === false,
    settled_at_ms: options.ended === false ? null : startedAt + 1_900_000,
    settle_attempts: 0,
    reviewed_at_ms: null,
    overview: options.overview ?? null,
    state: 'settled',
    settle_failure: null,
  };
}

describe('SessionSelectOption 两行制渲染', () => {
  it('第一行为开播时间在前 + 标题，进行中场带标注', () => {
    const wrapper = mount(SessionSelectOption, {
      props: { item: makeSession(78, { title: '正常场', ended: true }) },
    });
    expect(wrapper.find('.session-select-option-line1').text()).toMatch(
      /^\d{4}\/\d{2}\/\d{2}[ T\u202F]\d{2}:\d{2} · 正常场$/,
    );

    const ongoing = mount(SessionSelectOption, {
      props: { item: makeSession(79, { title: '进行中场次', ended: false }) },
    });
    expect(ongoing.find('.session-select-option-line1').text()).toContain('进行中场次（进行中）');

    const rehearsal = mount(SessionSelectOption, {
      props: { item: makeSession(1, { title: '彩排场', kind: 'rehearsal' }) },
    });
    expect(rehearsal.find('.session-select-option-line1').text()).toContain('彩排 · 彩排场');
  });

  it('第二行概览：备注优先于模型概览', () => {
    const wrapper = mount(SessionSelectOption, {
      props: {
        item: makeSession(78, { notes: '运营备注', overview: '模型概览' }),
      },
    });
    const line2 = wrapper.find('.session-select-option-line2');
    expect(line2.exists()).toBe(true);
    expect(line2.text()).toBe('运营备注');
  });

  it('无备注时第二行兜底显示模型概览；双空时第二行不渲染', () => {
    const fallback = mount(SessionSelectOption, {
      props: { item: makeSession(78, { overview: '模型概览' }) },
    });
    expect(fallback.find('.session-select-option-line2').text()).toBe('模型概览');

    const empty = mount(SessionSelectOption, {
      props: { item: makeSession(78) },
    });
    expect(empty.find('.session-select-option-line2').exists()).toBe(false);
  });
});
