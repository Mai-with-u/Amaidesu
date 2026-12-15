// MaigoSync.vue 与同步内容面板的源码结构守护测试
//
// 项目无组件挂载测试环境（无 jsdom 环境下的 vue 插件），按既有惯例
// （LLMHistory.template.test.ts）降级为源码结构断言。
//
// 守护的语义：
// 1. 页签化后「同步记录」四区块与「同步内容」页签都要在页上，漏挂一个
//    就等于该内容从界面消失；
// 2. 内容页签必须懒加载（tab-pane lazy + 首次激活 ensureLoaded），不能把
//    五列表拉取挂到页面首屏——记录页签的 3s 轮询不该被放大成内容拉取；
// 3. 内容面板从组合式单实例 prop 接数据，禁止面板各自再建 useMaigoContent
//    实例（会造成多份状态与重复拉取）；
// 4. 内容浏览是主从分栏：左列内容源、右列条目流，不能退回成单列长清单
//    （这是上一版被判定难用的原因）；
// 5. 记录页签的信息结构：连接身份行、单行空态、回填进度分母、签出
//    历史折叠、首屏骨架、错误提示归属页签内。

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

// 记录页签内的模板片段（alert 归属、骨架、身份行都在这段内）
const recordsPaneSource = pageSource.slice(
  pageSource.indexOf('label="同步记录"'),
  pageSource.indexOf('label="同步内容"'),
);

describe('MaigoSync 页签结构', () => {
  it('同步记录与同步内容两页签都在，四区块挂记录页签', () => {
    expect(pageSource).toContain('label="同步记录"');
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
    // 页面 setup 自身不得直接触发内容拉取（只能经 ensureLoaded 懒路径）；
    // 旧断言守护的 loadAll 函数名全仓不存在，改为守护真实拉取入口 refreshContent 只出现在模板绑定处
    expect(pageSource.match(/refreshContent/g)?.length).toBe(2);
    expect(pageSource).not.toMatch(/contentState\.(load|refresh)/);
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
    // 左列按场次/存档级/留档三段分组（面板实际渲染标题为「跨场次内容」）
    expect(panelSource).toContain('直播场次');
    expect(panelSource).toContain('跨场次内容');
    expect(panelSource).toContain('留档');
  });

  it('条目流有渲染上限护栏与总数提示', () => {
    expect(listSource).toContain('RENDER_CAP');
    expect(listSource).toContain('已显示前');
  });
});

describe('MaigoSync 记录页签结构', () => {
  it('错误提示与首屏骨架都在记录页签内，不飘到页签外', () => {
    expect(recordsPaneSource).toContain('loadError');
    expect(recordsPaneSource).toContain('el-skeleton');
    expect(recordsPaneSource.indexOf('el-alert')).toBeGreaterThan(-1);
    // 整页上不再有记录页签之外的 alert 挂点
    expect(pageSource.indexOf('el-alert')).toBeGreaterThan(pageSource.indexOf('el-tabs'));
  });

  it('连接身份行展示服务地址、本端分支与心跳间隔', () => {
    expect(recordsPaneSource).toContain('identity-strip');
    expect(recordsPaneSource).toContain('status.base_url');
    expect(recordsPaneSource).toContain('status.branch_id');
    expect(recordsPaneSource).toContain('heartbeatIntervalSeconds');
    expect(recordsPaneSource).toContain('本端分支');
    expect(recordsPaneSource).toContain('心跳间隔');
  });

  it('本场空态为单行文案，签出失败在页签内以警告色可见', () => {
    expect(pageSource).not.toContain('el-empty\n              v-else\n              description='); // 大图占位已下线（本场空态）
    expect(pageSource).toContain('待开播——签出、心跳与跨端便条在开播后显示');
    expect(pageSource).toContain('本场签出失败，直播照常但本场不与副屏互通');
    expect(pageSource).toContain('idle-note');
    expect(pageSource).toContain('is-warning');
  });

  it('回填进度在有分母时展示总量（分母来自 totals 求和）', () => {
    expect(pageSource).toContain('backfillTotalCount');
    expect(pageSource).toContain('共 {{ formatNumber(backfillTotalCount) }} 条');
    expect(pageSource).toContain('本轮总量');
    // 累计口径与单轮口径区分
    expect(pageSource).toContain('累计断点');
  });

  it('签出历史按分支分组并把连续同题同状态行折叠为 ×N', () => {
    expect(pageSource).toContain('recentSessionGroups');
    expect(pageSource).toContain('repeat-badge');
    expect(pageSource).toContain('×{{ row.repeatCount }}');
    expect(pageSource).toContain('recent-group-head');
  });

  it('status 未到达时记录页签渲染骨架占位', () => {
    expect(recordsPaneSource).toMatch(/el-skeleton[^>]*v-else-if="!status"/);
  });
});
