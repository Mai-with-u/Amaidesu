// AudienceTopicSummaryLine.vue 挂载关系的源码结构守护测试
//
// 项目无组件挂载测试环境（无 jsdom 环境下的 vue 插件，无法编译 .vue 单文件
// 组件），按既有惯例（BackgroundTaskBar.template.test.ts）降级为源码结构断言。
//
// 守护的语义：话题行挂在直播控制台环节横幅（RundownSlate）之下、时间线区之前；
// 仅当前场次直播中渲染（live=false 整行隐藏，与 RundownSlate 同型）；
// 数据面在 useAudienceTopicSummary，组件不做事件订阅细节。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const sfcSource = readFileSync(
  fileURLToPath(new URL('./AudienceTopicSummaryLine.vue', import.meta.url)),
  'utf-8',
);
const liveObserverSource = readFileSync(
  fileURLToPath(new URL('../../views/LiveObserver.vue', import.meta.url)),
  'utf-8',
);

describe('观众话题摘要话题行', () => {
  it('LiveObserver 挂了话题行并完成导入', () => {
    expect(liveObserverSource).toContain('<AudienceTopicSummaryLine');
    expect(liveObserverSource).toContain(
      "import AudienceTopicSummaryLine from '@/components/live/AudienceTopicSummaryLine.vue'",
    );
  });

  it('话题行在环节横幅（RundownSlate）之后、断线提示行之前', () => {
    const slateEnd = liveObserverSource.indexOf('@control="onRundownControl"');
    const lineTag = liveObserverSource.indexOf('<AudienceTopicSummaryLine');
    const wsNotice = liveObserverSource.indexOf('ws-down-notice');
    expect(slateEnd).toBeGreaterThan(-1);
    expect(lineTag).toBeGreaterThan(slateEnd);
    expect(wsNotice).toBeGreaterThan(lineTag);
  });

  it('仅当前场次直播中渲染（live 判定与 RundownSlate 同型）', () => {
    expect(sfcSource).toContain('v-if="live"');
    expect(liveObserverSource).toContain(
      `:live="sessionMode === 'live' && activeExplicitSession"`,
    );
  });

  it('数据面在 useAudienceTopicSummary（组件不做 WS 订阅细节）', () => {
    expect(sfcSource).toContain('useAudienceTopicSummary');
    expect(sfcSource).not.toMatch(/subscribe\(/);
  });

  it('空态文案平实，不出现"加载失败"类误导措辞', () => {
    expect(sfcSource).toContain('还没有话题摘要');
    expect(sfcSource).not.toContain('加载失败');
  });
});
