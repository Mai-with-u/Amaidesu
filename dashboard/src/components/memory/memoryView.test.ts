import { describe, expect, it } from 'vitest';
import {
  ARCHIVE_TITLE_MAX_LENGTH,
  CLOSE_QUOTE_MAX_LENGTH,
  archiveLineTags,
  candidateApproveWarning,
  candidateKindLabel,
  candidateReportText,
  candidateStatusLabel,
  commitmentQuoteState,
  commitmentStatusLabel,
  commitmentStatusQuery,
  commitmentStatusTagType,
  commitmentTargetLabel,
  gameSaveLabel,
  hasLaterSettledSession,
  sideEffectText,
  nearestCommitmentsText,
  isPinFull,
  pinnedFullHint,
  quoteFitsSpeech,
  reviewStateLabel,
  settleAttemptsExhausted,
  settleAttemptsText,
  settleStateLabel,
  snapshotChangeLabel,
  unregisteredKindLabel,
  validateArchiveTitle,
  validateCloseQuote,
} from './memoryView';

describe('承诺状态展示', () => {
  it('三种状态各有中文标签与对应颜色档', () => {
    expect(commitmentStatusLabel('open')).toBe('未了结');
    expect(commitmentStatusLabel('closed')).toBe('已了结');
    expect(commitmentStatusLabel('void')).toBe('误记');
    expect(commitmentStatusTagType('open')).toBe('warning');
    expect(commitmentStatusTagType('closed')).toBe('success');
    expect(commitmentStatusTagType('void')).toBe('info');
  });

  it('筛选值换算：全部不发 status 参数，其余原样透传', () => {
    expect(commitmentStatusQuery('all')).toBeUndefined();
    expect(commitmentStatusQuery('open')).toBe('open');
    expect(commitmentStatusQuery('closed')).toBe('closed');
    expect(commitmentStatusQuery('void')).toBe('void');
  });
});

describe('承诺对谁', () => {
  it('有观众昵称用昵称，读不到昵称用内部 ID 兜底', () => {
    expect(commitmentTargetLabel({ viewer_id: 7, viewer_name: '阿澈' })).toBe('阿澈');
    expect(commitmentTargetLabel({ viewer_id: 7, viewer_name: null })).toBe('观众 #7');
  });

  it('对全场是默认态，返回 null 不显示', () => {
    expect(commitmentTargetLabel({ viewer_id: null, viewer_name: null })).toBeNull();
  });
});

describe('承诺原话状态', () => {
  it('有原话就是 quoted', () => {
    expect(commitmentQuoteState({ quote: '我下周唱', created_session_id: 3 })).toBe('quoted');
    expect(commitmentQuoteState({ quote: '手写的原话', created_session_id: null })).toBe('quoted');
  });

  it('手工登记的承诺没有原话是 manual', () => {
    expect(commitmentQuoteState({ quote: '', created_session_id: null })).toBe('manual');
  });

  it('场次登记的承诺没原话只可能是台词被删，显示“原句已删除”', () => {
    expect(commitmentQuoteState({ quote: '', created_session_id: 3 })).toBe('deleted');
  });
});

describe('了结原话校验', () => {
  it('上限 200 字，边界内通过、超长给提示', () => {
    expect(CLOSE_QUOTE_MAX_LENGTH).toBe(200);
    expect(validateCloseQuote('')).toBeNull();
    expect(validateCloseQuote('好'.repeat(200))).toBeNull();
    expect(validateCloseQuote('好'.repeat(201))).toBe('最多 200 字');
  });
});

describe('整理状态展示', () => {
  it('已整理 / 待整理', () => {
    expect(settleStateLabel(null)).toBe('待整理');
    expect(settleStateLabel(1_700_000_000_000)).toBe('已整理');
  });

  it('自动重试进度与用满判定', () => {
    expect(settleAttemptsText(1, 3)).toBe('重试 1/3');
    expect(settleAttemptsText(2, 0)).toBe('重试 2');
    expect(settleAttemptsExhausted(2, 3)).toBe(false);
    expect(settleAttemptsExhausted(3, 3)).toBe(true);
    expect(settleAttemptsExhausted(3, 0)).toBe(false);
  });

  it('未登记条目按类型区分承诺与档案', () => {
    expect(unregisteredKindLabel('commitment')).toBe('承诺');
    expect(unregisteredKindLabel('archive')).toBe('档案');
  });

  it('之后已有整理好的正式场时才算"较早的一场"', () => {
    const items = [
      { live_session_id: 3, started_at_ms: 3_000, settled_at_ms: null },
      { live_session_id: 2, started_at_ms: 2_000, settled_at_ms: 2_500 },
      { live_session_id: 1, started_at_ms: 1_000, settled_at_ms: 1_500 },
    ];
    expect(hasLaterSettledSession(items[2], items)).toBe(true);
    expect(hasLaterSettledSession(items[1], items)).toBe(false);
    expect(hasLaterSettledSession(items[0], items)).toBe(false);
  });

  it('档案快照改动按操作给中文标签', () => {
    expect(snapshotChangeLabel('drop')).toBe('去掉');
    expect(snapshotChangeLabel('replace')).toBe('替换');
    expect(snapshotChangeLabel('evicted')).toBe('挤出');
    expect(snapshotChangeLabel('refused')).toBe('没采纳');
  });
});

describe('游戏与存档标签', () => {
  it('有名字写名字、没名字写编号前 8 位、没记存档只写游戏、不挂游戏不出标签', () => {
    expect(gameSaveLabel({ game: 'minecraft', save_id: 'b', save_name: '新档' })).toBe(
      'minecraft「新档」',
    );
    expect(gameSaveLabel({ game: 'minecraft', save_id: '0123456789abcdef', save_name: '' })).toBe(
      'minecraft「编号 01234567」',
    );
    expect(gameSaveLabel({ game: 'minecraft', save_id: '', save_name: '' })).toBe('minecraft');
    expect(gameSaveLabel({ game: null, save_id: '', save_name: '' })).toBeNull();
  });
});

describe('记忆页审核', () => {
  it('档案行标签：在不在快照里、稳定的事只在快照里才标、人放回与人改过各一个', () => {
    const base = { in_snapshot: false, lasting: false, pinned: false, human_locked: false };
    expect(archiveLineTags(base).map(tag => tag.label)).toEqual(['不在快照里']);
    expect(archiveLineTags({ ...base, lasting: true }).map(tag => tag.label)).toEqual([
      '不在快照里',
    ]);
    expect(
      archiveLineTags({ in_snapshot: true, lasting: true, pinned: true, human_locked: true }).map(
        tag => tag.label,
      ),
    ).toEqual(['下一场记得', '稳定的事', '人放回的', '人改过']);
  });

  it('放回满 4 行才提示，要先取消一条', () => {
    expect(isPinFull(3, 4)).toBe(false);
    expect(pinnedFullHint(3, 4)).toBeNull();
    expect(isPinFull(4, 4)).toBe(true);
    expect(pinnedFullHint(4, 4)).toContain('取消一条放回');
    expect(pinnedFullHint(6, 4)).toContain('6 行');
  });

  it('原话要是那句台词的逐字片段，连续空白压成一个空格的写法也认', () => {
    expect(quoteFitsSpeech('就叫 团子', '以后这只猫就叫  团子了')).toBe(true);
    expect(quoteFitsSpeech('这只猫', '以后这只猫就叫团子了')).toBe(true);
    expect(quoteFitsSpeech('这只狗', '以后这只猫就叫团子了')).toBe(false);
    expect(quoteFitsSpeech('  ', '以后这只猫就叫团子了')).toBe(false);
  });

  it('标题不能为空、不能超过上限；审核状态分待审与已审', () => {
    expect(validateArchiveTitle(' 狼叫阿黄 ')).toBeNull();
    expect(validateArchiveTitle('   ')).toBe('标题不能为空');
    expect(validateArchiveTitle('长'.repeat(ARCHIVE_TITLE_MAX_LENGTH + 1))).toContain('最多');
    expect(reviewStateLabel(null)).toBe('待审');
    expect(reviewStateLabel(5)).toBe('已审');
  });
});

describe('观众候选', () => {
  it('类型、状态、批准提示与未登记条目各有中文标签', () => {
    expect(candidateKindLabel('viewer_defined')).toBe('观众定下的');
    expect(candidateKindLabel('claimed_missing')).toBe('她说欠着的');
    expect(candidateKindLabel('viewer_self')).toBe('老观众近况');
    expect(candidateApproveWarning('viewer_self', 'ta 养了一只橘猫', '阿杰')).toContain(
      '只记在 阿杰 的老观众线索上',
    );
    expect(candidateApproveWarning('viewer_self', 'ta 喜欢喝美式')).toContain('不进开播记忆摘要');
    expect(candidateStatusLabel('pending')).toBe('待审');
    expect(candidateStatusLabel('rejected')).toBe('已驳回');
    expect(unregisteredKindLabel('candidate')).toBe('观众候选');
    expect(unregisteredKindLabel('social_fact')).toBe('社交事实');
    expect(unregisteredKindLabel('interaction')).toBe('玩家互动');
  });

  it('整理报告里的候选一句话：按类型列数，个人信息只报条数；都没有不出这一句', () => {
    expect(candidateReportText({ viewer_defined: 2 }, 1)).toBe(
      '列进待审区：观众定下的 2 条；含个人信息丢掉 1 条',
    );
    expect(candidateReportText({ viewer_self: 2, claimed_missing: 1, player_self: 2 }, 0)).toBe(
      '列进待审区：老观众近况 2 条、她说欠着的 1 条、玩家自述 2 条',
    );
    expect(candidateReportText({ viewer_defined: 1, claimed_missing: 1 }, 0)).toBe(
      '列进待审区：观众定下的 1 条、她说欠着的 1 条',
    );
    expect(candidateReportText(undefined, undefined)).toBeNull();
    expect(candidateReportText({}, 0)).toBeNull();
  });

  it('整理报告里的唠叨指标一句话：超过建议值的标偏多，没点名也没推卡不出这一句', () => {
    const stats = {
      mentions: 22,
      items: 14,
      max_per_item: 2,
      max_item: '档#34',
      p95_per_item: 2,
      unprompted: 22,
      unprompted_per_hour: 11.25,
      circling_items: 0,
      cards: { game: { pushed: 8, used: 4 }, vector: { pushed: 2, used: 0 } },
      self_triggered_cards: 0,
      max_cards_per_player: 0,
    };
    expect(sideEffectText(stats)).toBe(
      '点名旧事 22 次、14 条，同一条最多 2 次；没人问时主动提 22 次（每小时 11.25 次）（偏多）；记忆线索推了 10 张、用上 4 张',
    );
    expect(
      sideEffectText({
        ...stats,
        mentions: 0,
        cards: {},
        max_cards_per_player: 3,
        self_triggered_cards: 0,
      }),
    ).toBe('同一位玩家被推线索 3 条（偏多）');
    expect(sideEffectText(null)).toBeNull();
    expect(sideEffectText({ ...stats, mentions: 0, cards: {} })).toBeNull();
  });

  it('她说欠着的：旁边列记录里最接近的几条，一条不沾时提醒可能是编的', () => {
    expect(
      nearestCommitmentsText([
        { id: 12, what: '给大家唱歌', status: 'open' },
        { id: 5, what: '唱完那首歌', status: 'closed' },
      ]),
    ).toBe('记录里最接近的：约#12「给大家唱歌」、约#5「唱完那首歌」（已了结）');
    expect(nearestCommitmentsText([])).toContain('可能是她顺着观众的话编的');
    expect(nearestCommitmentsText(undefined)).toContain('记录里没有沾边的承诺');
  });
});
