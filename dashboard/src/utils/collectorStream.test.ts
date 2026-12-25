// collectorStream 归因规则的测试
//
// 规则核心：按采集器登记的归属条件匹配 WS 事件——room.message 折叠族按
// payload.message_type 白名单判别，game.body.* 按前缀，精确名直通；
// live_frame 空规则 = 不发布事件流；未登记采集器兜底匹配全部 room.message。

import { describe, expect, it } from 'vitest';

import { collectorStreamAttribution, matchesCollectorStream } from './collectorStream';

describe('matchesCollectorStream · room.message 折叠族', () => {
  it('白名单内的 message_type 命中', () => {
    expect(
      matchesCollectorStream('bili_danmaku_official', 'room.message', { message_type: 'danmaku' }),
    ).toBe(true);
    expect(
      matchesCollectorStream('bili_danmaku_official', 'room.message', { message_type: 'guard' }),
    ).toBe(true);
    expect(
      matchesCollectorStream('bili_danmaku_official', 'room.message', { message_type: 'enter' }),
    ).toBe(true);
  });

  it('白名单外的 message_type 不命中', () => {
    expect(matchesCollectorStream('bili_danmaku', 'room.message', { message_type: 'gift' })).toBe(
      false,
    );
  });

  it('非 room.message 事件不进弹幕族规则', () => {
    expect(
      matchesCollectorStream('bili_danmaku', 'game.body.attacked', { message_type: 'danmaku' }),
    ).toBe(false);
  });

  it('message_type 缺失或载荷非对象不命中白名单规则', () => {
    expect(matchesCollectorStream('bili_danmaku', 'room.message', {})).toBe(false);
    expect(matchesCollectorStream('bili_danmaku', 'room.message', null)).toBe(false);
    expect(matchesCollectorStream('bili_danmaku', 'room.message', { message_type: 3 })).toBe(false);
  });

  it('console_input 认 guard 不认 enter（按实际 emit 代码）', () => {
    expect(matchesCollectorStream('console_input', 'room.message', { message_type: 'guard' })).toBe(
      true,
    );
    expect(matchesCollectorStream('console_input', 'room.message', { message_type: 'enter' })).toBe(
      false,
    );
  });
});

describe('matchesCollectorStream · 前缀族与精确名', () => {
  it('maicraft_attention 认 game.body.* 与 game.milestone', () => {
    expect(matchesCollectorStream('maicraft_attention', 'game.body.attacked', {})).toBe(true);
    expect(matchesCollectorStream('maicraft_attention', 'game.body.reflex_started', {})).toBe(true);
    expect(matchesCollectorStream('maicraft_attention', 'game.milestone', {})).toBe(true);
  });

  it('前缀要求完整段命中，冒充事件名不命中', () => {
    expect(matchesCollectorStream('maicraft_attention', 'game.bodyx.attacked', {})).toBe(false);
    expect(matchesCollectorStream('maicraft_attention', 'game.chat.received', {})).toBe(false);
  });

  it('maicraft_chat 只认 game.chat.received', () => {
    expect(matchesCollectorStream('maicraft_chat', 'game.chat.received', {})).toBe(true);
    expect(matchesCollectorStream('maicraft_chat', 'game.milestone', {})).toBe(false);
    expect(
      matchesCollectorStream('maicraft_chat', 'room.message', { message_type: 'danmaku' }),
    ).toBe(false);
  });
});

describe('matchesCollectorStream · 空规则与兜底', () => {
  it('live_frame 不发布事件流：什么事件都不命中', () => {
    expect(matchesCollectorStream('live_frame', 'room.message', { message_type: 'danmaku' })).toBe(
      false,
    );
    expect(matchesCollectorStream('live_frame', 'game.milestone', {})).toBe(false);
  });

  it('未登记采集器兜底匹配全部 room.message，不认游戏事件', () => {
    expect(matchesCollectorStream('mystery_collector', 'room.message', {})).toBe(true);
    expect(
      matchesCollectorStream('mystery_collector', 'room.message', { message_type: 'gift' }),
    ).toBe(true);
    expect(matchesCollectorStream('mystery_collector', 'game.milestone', {})).toBe(false);
  });

  it('未选中采集器与未登记同走兜底', () => {
    expect(matchesCollectorStream(null, 'room.message', {})).toBe(true);
    expect(matchesCollectorStream(null, 'game.body.attacked', {})).toBe(false);
  });
});

describe('collectorStreamAttribution', () => {
  it('弹幕官方采集器族标签含上舰', () => {
    const attribution = collectorStreamAttribution('bili_danmaku_official');
    expect(attribution.familyLabel).toBe('弹幕 / 礼物 / SC / 上舰 / 进场 / 点赞');
    expect(attribution.modeLabel).toBe('按事件族归属');
    expect(attribution.emptyHint).toContain('尚未产生事件');
  });

  it('minecraft 采集器族标签为前缀与精确名', () => {
    expect(collectorStreamAttribution('maicraft_attention').familyLabel).toBe(
      'game.body.* / game.milestone',
    );
    expect(collectorStreamAttribution('maicraft_chat').familyLabel).toBe('game.chat.received');
  });

  it('live_frame 展示为无事件流并给如实空态文案', () => {
    const attribution = collectorStreamAttribution('live_frame');
    expect(attribution.modeLabel).toBe('无事件流');
    expect(attribution.emptyHint).toContain('不发布事件流');
  });

  it('未登记采集器走兜底文案', () => {
    const attribution = collectorStreamAttribution('mystery_collector');
    expect(attribution.familyLabel).toBe('全部消息族');
    expect(attribution.modeLabel).toContain('兜底');
    expect(attribution.emptyHint).toContain('尚未产生事件');
  });
});
