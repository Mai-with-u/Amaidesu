// MaigoSync.vue 与三个同步内容面板的源码结构守护测试
//
// 项目无组件挂载测试环境（无 jsdom 环境下的 vue 插件），按既有惯例
// （LLMHistory.template.test.ts）降级为源码结构断言。
//
// 守护的语义：
// 1. 页签化后「同步账目」四区块与「同步内容」三面板都要在页上，漏挂一个
//    就等于该内容从界面消失；
// 2. 内容页签必须懒加载（tab-pane lazy + 首次激活 ensureLoaded），不能把
//    五列表拉取挂到页面首屏——账目页签的 3s 轮询不该被放大成内容拉取；
// 3. 内容面板从组合式单实例 prop 接数据，禁止面板各自再建 useMaigoContent
//    实例（会造成多份状态与重复拉取）。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const pageSource = readFileSync(
  fileURLToPath(new URL('./MaigoSync.vue', import.meta.url)),
  'utf-8',
);
const backfillPanelSource = readFileSync(
  fileURLToPath(new URL('../components/maigo/BackfillContentPanel.vue', import.meta.url)),
  'utf-8',
);
const checkinPanelSource = readFileSync(
  fileURLToPath(new URL('../components/maigo/CheckinContentPanel.vue', import.meta.url)),
  'utf-8',
);
const receivedPanelSource = readFileSync(
  fileURLToPath(new URL('../components/maigo/ReceivedContentPanel.vue', import.meta.url)),
  'utf-8',
);

describe('MaigoSync 页签结构', () => {
  it('同步账目与同步内容两页签都在，四区块挂账目页签', () => {
    expect(pageSource).toContain('label="同步账目"');
    expect(pageSource).toContain('label="同步内容"');
    expect(pageSource).toContain('接入分支');
    expect(pageSource).toContain('本场同步');
    expect(pageSource).toContain('历史回填');
    expect(pageSource).toContain('待补推队列');
  });

  it('三个内容面板都挂在内容页签上', () => {
    expect(pageSource).toContain('BackfillContentPanel');
    expect(pageSource).toContain('CheckinContentPanel');
    expect(pageSource).toContain('ReceivedContentPanel');
  });

  it('内容页签懒加载且首次激活才拉数据', () => {
    expect(pageSource).toContain('lazy');
    const ensureLoadedIdx = pageSource.indexOf('ensureLoaded');
    const tabWatchIdx = pageSource.indexOf('watch(activeTab');
    expect(ensureLoadedIdx).toBeGreaterThan(-1);
    expect(tabWatchIdx).toBeGreaterThan(-1);
    // 页面 setup 自身不得直接触发内容拉取（只能经 ensureLoaded 懒路径）
    expect(pageSource).not.toMatch(/contentState\.loadAll\(\)/);
    expect(pageSource).not.toMatch(/refreshContent\(\);\s*$/m);
  });

  it('内容面板不经组合式自建实例接数据（只用 prop 注入）', () => {
    for (const source of [backfillPanelSource, checkinPanelSource, receivedPanelSource]) {
      expect(source).toContain('defineProps<{ content: MaigoContentState }>');
      expect(source).not.toContain('useMaigoContent()');
    }
  });

  it('L0 原件明细有渲染上限护栏与总数提示', () => {
    expect(backfillPanelSource).toContain('RECORD_RENDER_CAP');
    expect(backfillPanelSource).toContain('仅显示前');
  });
});
