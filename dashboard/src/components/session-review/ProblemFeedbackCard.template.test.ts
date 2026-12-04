// ProblemFeedbackCard 与 SessionReview 接线的源码结构守护测试
//
// 项目无组件挂载测试环境，按既有惯例降级为源码结构断言。
//
// 守护的语义：复盘页必须在单场语义（archiveSessionId）下挂问题反馈卡，
// 且必须带 v-if（多选合并视图没有单场可挂）；卡片自身在有记录时才渲染
// 内容行，跳转链接要带上场次与选中两个深链参数。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const cardSource = readFileSync(
  fileURLToPath(new URL('./ProblemFeedbackCard.vue', import.meta.url)),
  'utf-8',
);
const reviewSource = readFileSync(
  fileURLToPath(new URL('../../views/SessionReview.vue', import.meta.url)),
  'utf-8',
);

describe('复盘页问题反馈卡', () => {
  it('复盘页引用了卡片且带 v-if（单场语义才挂）', () => {
    expect(reviewSource).toContain('ProblemFeedbackCard');
    const usage = /<ProblemFeedbackCard[\s\S]*?\/>/;
    expect(usage.test(reviewSource)).toBe(true);
    const match = usage.exec(reviewSource);
    expect(match?.[0]).toContain('v-if');
    expect(match?.[0]).toContain(':session-id');
  });

  it('卡片标题是「本场她记的问题」', () => {
    expect(cardSource).toContain('本场她记的问题');
  });

  it('行内跳转链接带上场次与选中两个参数', () => {
    expect(cardSource).toContain('/problem-feedback?session=');
    expect(cardSource).toContain('&selected=');
  });

  it('空场与加载中整块不显示（visible 门控），失败只显示一句', () => {
    expect(cardSource).toContain('v-if="visible"');
    expect(cardSource).toContain('本场问题反馈加载失败');
  });

  it('错误文案走 getApiErrorMessage', () => {
    expect(cardSource).toContain('getApiErrorMessage');
  });
});
