// maigoEntries.ts 五个数据源适配器的测试
//
// 守护的语义：五种来源的原始行归一成统一条目时，类别判定、状态文案与
// 缺行标记必须正确——归一错了，内容会以错误的类别和文案出现在界面上。

import { describe, expect, it } from 'vitest';

import {
  SYNC_ENTRY_LABELS,
  toCheckinEntries,
  toInteractionEntries,
  toL0Entries,
  toL1Entries,
  toReceivedEntries,
  toSessionSource,
  toSocialFactEntries,
  toWorldEntries,
} from '@/components/maigo/maigoEntries';

describe('maigoEntries 适配器', () => {
  it('L1 承诺与里程碑分流，承诺带状态文案', () => {
    const entries = toL1Entries([
      {
        idempotency_key: 'k1',
        source: 'commitment',
        kind: 'promise_update',
        occurred_at_ms: 1000,
        summary: '下周铺铁路',
        verbatim: '一定铺完',
        save_id: 's1',
        live_session_id: 84,
        highlight: false,
        promise_action: 'closed',
        missing: false,
      },
      {
        idempotency_key: 'k2',
        source: 'archive_line',
        kind: 'milestone',
        occurred_at_ms: 2000,
        summary: '灯塔建好了',
        verbatim: '',
        save_id: null,
        live_session_id: 84,
        highlight: true,
        promise_action: null,
        missing: false,
      },
    ]);
    expect(entries[0]?.kind).toBe('promise');
    expect(entries[0]?.meta).toBe('已了结');
    expect(entries[1]?.kind).toBe('milestone');
    expect(entries[1]?.meta).toBe('高亮');
    expect(entries[1]?.body).toBe('');
  });

  it('L0 原件按记录类型映射类别', () => {
    const entries = toL0Entries([
      {
        idempotency_key: 'r1',
        record_type: 'archive_line',
        actor_role: 'self',
        occurred_at_ms: 1,
        save_id: 's1',
        title: '档案行',
        content: '正文',
        verbatim: '',
        metadata: {},
        missing: false,
      },
      {
        idempotency_key: 'r2',
        record_type: 'speech',
        actor_role: 'self',
        occurred_at_ms: 2,
        save_id: 's1',
        title: '主播原话',
        content: '高炉终于亮起来了',
        verbatim: '高炉终于亮起来了',
        metadata: {},
        missing: false,
      },
      {
        idempotency_key: 'r3',
        record_type: 'timeline_chunk',
        actor_role: 'system',
        occurred_at_ms: 3,
        save_id: null,
        title: '分段实录',
        content: '铺铁轨',
        verbatim: '',
        metadata: {},
        missing: false,
      },
    ]);
    expect(entries.map(e => e.kind)).toEqual(['archive_line', 'speech', 'timeline']);
    // 原件行没有场次归属（由所属源决定）
    expect(entries[0]?.liveSessionId).toBe(0);
  });

  it('L2 三桶各自映射，社交事实与世界笔记不带场次', () => {
    const interactions = toInteractionEntries([
      {
        interaction_id: 7,
        live_session_id: 84,
        player_name: '好友甲',
        game: 'minecraft',
        kind: 'gift',
        fact_text: '好友甲：送了面包',
        occurred_at_ms: 1000,
        save_id: 's1',
        missing: false,
      },
    ]);
    expect(interactions[0]?.kind).toBe('interaction');
    expect(interactions[0]?.meta).toBe('好友甲');
    expect(interactions[0]?.liveSessionId).toBe(84);

    const facts = toSocialFactEntries([
      {
        fact_id: 3,
        game: 'minecraft',
        save_id: 's1',
        save_name: '麦麦小窝',
        kind: 'works',
        text: '灯塔建好了',
        quote: '建好了',
        status: 'active',
        occurred_at_ms: 1000,
        missing: false,
      },
    ]);
    expect(facts[0]?.kind).toBe('social_fact');
    expect(facts[0]?.liveSessionId).toBe(0);
    expect(facts[0]?.saveName).toBe('麦麦小窝');

    const world = toWorldEntries([
      {
        idempotency_key: 'w1',
        record_type: 'work_doc',
        occurred_at_ms: 1000,
        title: '存档工作笔记',
        content: '高炉配料表',
        save_id: 's1',
        metadata: {},
        missing: false,
      },
      {
        idempotency_key: 'w2',
        record_type: 'creature',
        occurred_at_ms: 2000,
        title: '同伴名册：小花',
        content: '小花（种类：狼）',
        save_id: 's1',
        metadata: {},
        missing: false,
      },
    ]);
    expect(world.map(e => e.kind)).toEqual(['work_doc', 'creature']);
  });

  it('签入留档摘要带各分区条数', () => {
    const entries = toCheckinEntries([
      {
        live_session_id: 84,
        title: '2026-12-01',
        checkout_id: 'chk-84',
        sent_at_ms: 3000,
        discarded: false,
        archive_line_count: 8,
        record_count: 352,
        promise_count: 3,
        interaction_count: 5,
        social_fact_count: 1,
      },
    ]);
    expect(entries[0]?.kind).toBe('checkin');
    expect(entries[0]?.meta).toContain('档案行 8');
    expect(entries[0]?.meta).toContain('原件 352');
  });

  it('接收留档按 kind 分流', () => {
    const entries = toReceivedEntries([
      {
        kind: 'checkout_brief',
        live_session_id: 84,
        received_at_ms: 1000,
        title: '早场',
        stable_brief: '简报正文',
      },
      {
        kind: 'signal',
        live_session_id: 84,
        received_at_ms: 2000,
        content: '帮我带杯水',
        requester: '憧憬少',
        reply_note: '带了',
      },
      {
        kind: 'topic_used',
        live_session_id: 84,
        received_at_ms: 3000,
        title: '粘土手工视频',
        seed_id: 21,
      },
      {
        kind: 'board_message',
        live_session_id: 48,
        received_at_ms: 4000,
        message_id: 12,
        source_branch: 'maibot',
        summary: '周五改到周六播',
        reaction: '已经确认过时间',
        materials: [
          {
            kind: 'link',
            url: 'https://example.com/a',
            title: '改期公告',
            material_id: null,
            mime_type: '',
          },
          { kind: 'image', url: '', title: '', material_id: 3, mime_type: 'image/png' },
        ],
        received_via: 'live',
      },
    ]);
    expect(entries.map(e => e.kind)).toEqual([
      'received_brief',
      'received_signal',
      'received_topic',
      'received_board',
    ]);
    expect(entries[0]?.body).toBe('简报正文');
    expect(entries[1]?.title).toBe('帮我带杯水');
    expect(entries[1]?.meta).toBe('憧憬少');
    expect(entries[2]?.title).toBe('粘土手工视频');
    // 留言板留言：标题取 summary，材料与备注拼正文，来源分支作 meta
    expect(entries[3]?.title).toBe('周五改到周六播');
    expect(entries[3]?.body).toBe('附链接：改期公告；附图；对方备注：已经确认过时间');
    expect(entries[3]?.meta).toBe('maibot');
    expect(entries[3]?.liveSessionId).toBe(48);
    expect(entries[3]?.occurredAtMs).toBe(4000);
  });

  it('留言板留言只展示链接标题不展示 URL，无标题链接只写附链接', () => {
    const entries = toReceivedEntries([
      {
        kind: 'board_message',
        live_session_id: 48,
        received_at_ms: 1000,
        summary: '看看这个',
        materials: [
          {
            kind: 'link',
            url: 'https://example.com/b',
            title: '',
            material_id: null,
            mime_type: '',
          },
        ],
      },
    ]);
    expect(entries[0]?.body).toBe('附链接');
    expect(entries[0]?.body).not.toContain('example.com');
  });

  it('留言板留言全空字段时标题占位、正文为空', () => {
    const entries = toReceivedEntries([
      {
        kind: 'board_message',
        live_session_id: 48,
        received_at_ms: 1000,
        summary: '   ',
        reaction: '',
        materials: [],
        source_branch: '',
      },
    ]);
    expect(entries[0]?.title).toBe('（无内容）');
    expect(entries[0]?.body).toBe('');
    expect(entries[0]?.meta).toBe('');
  });

  it('场次源带场次号与条目数', () => {
    const source = toSessionSource(
      {
        id: 84,
        title: '2026-12-01 周二 20:10',
        platform: 'bilibili',
        started_at_ms: 1000,
        ended_at_ms: 2000,
        record_count: 0,
      },
      12,
    );
    expect(source.key).toBe('session:84');
    expect(source.liveSessionId).toBe(84);
    expect(source.count).toBe(12);
    expect(source.group).toBe('session');
  });

  it('类别标签齐全（新增类别时守护会红）', () => {
    expect(SYNC_ENTRY_LABELS.milestone).toBe('里程碑');
    expect(SYNC_ENTRY_LABELS.promise).toBe('承诺');
    expect(SYNC_ENTRY_LABELS.speech).toBe('主播原话');
    expect(SYNC_ENTRY_LABELS.received_signal).toBe('跨端便条');
    expect(SYNC_ENTRY_LABELS.received_board).toBe('留言板留言');
  });
});
