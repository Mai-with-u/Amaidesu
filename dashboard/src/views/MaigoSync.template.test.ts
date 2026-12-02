// MaigoSync.vue 与同步内容面板的源码结构守护测试
//
// 项目无组件挂载测试环境（无 jsdom 环境下的 vue 插件），按既有惯例
// （LLMHistory.template.test.ts）降级为源码结构断言。
//
// 守护的语义：
// 1. 页签化后「同步账目」四区块与「同步内容」页签都要在页上，漏挂一个
//    就等于该内容从界面消失；
// 2. 内容页签必须懒加载（tab-pane lazy + 首次激活 ensureLoaded），不能把
//    五列表拉取挂到页面首屏——账目页签的 3s 轮询不该被放大成内容拉取；
// 3. 内容面板从组合式单实例 prop 接数据，禁止面板各自再建 useMaigoContent
//    实例（会造成多份状态与重复拉取）；
// 4. 内容浏览是主从分栏：左列内容源、右列条目流，不能退回成单列长清单
//    （这是上一版被判定难用的原因）。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const pageSource = readFileSync(
  fileURLToPath(new URL('./MaigoSync.vue', import.meta.url)),
  'utf-8',
);
const panelSource = readFileSync(
  fileURLToPath(new URL('../components/maigo/SyncContentPanel.vue', import.meta.url)),
  'utf-8',
);
const listSource = readFileSync(
  fileURLToPath(new URL('../components/maigo/SyncEntryList.vue', import.meta.url)),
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

  it('内容页签挂内容面板，旧三面板已下线', () => {
    expect(pageSource).toContain('SyncContentPanel');
    expect(pageSource).not.toContain('BackfillContentPanel');
    expect(pageSource).not.toContain('CheckinContentPanel');
    expect(pageSource).not.toContain('ReceivedContentPanel');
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
    expect(panelSource).toContain('defineProps<{ content: MaigoContentState }>');
    expect(panelSource).not.toContain('useMaigoContent()');
  });

  it('内容浏览是主从分栏：左列内容源、右列条目流', () => {
    expect(panelSource).toContain('content-nav');
    expect(panelSource).toContain('content-main');
    // 网格两栏布局
    expect(panelSource).toMatch(/grid-template-columns:\s*\d+px/);
    // 左列按场次/存档级/留档三段分组
    expect(panelSource).toContain('直播场次');
    expect(panelSource).toContain('存档级内容');
    expect(panelSource).toContain('留档');
  });

  it('条目流有渲染上限护栏与总数提示', () => {
    expect(listSource).toContain('RENDER_CAP');
    expect(listSource).toContain('已显示前');
  });
});
