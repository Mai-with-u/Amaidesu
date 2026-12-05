// ProblemFeedback.vue 页面骨架的源码结构守护测试
//
// 项目无组件挂载测试环境（无 jsdom 环境下的 vue 插件，无法编译 .vue 单文件
// 组件），按既有惯例降级为源码结构断言。
//
// 守护的语义：页面必须有类型筛选与刷新（顶栏）、带场次筛选的清除入口、
// 左列表右详情的主从结构、"加载更多"翻页、?session= / ?selected= 深链的
// 地址栏同步，以及两条空态文案（没有记录 / 没有选中）。误删任何一块都会
// 让页面的基本使用动线断掉。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const sfcSource = readFileSync(
  fileURLToPath(new URL('./ProblemFeedback.vue', import.meta.url)),
  'utf-8',
);

describe('问题反馈页骨架', () => {
  it('顶栏有类型筛选（全部 / 想做但做不成 / 表现不对劲）与刷新按钮', () => {
    expect(sfcSource).toContain('label="全部类型"');
    expect(sfcSource).toContain('label="想做但做不成"');
    expect(sfcSource).toContain('label="表现不对劲"');
    expect(sfcSource).toContain('刷新');
  });

  it('带了场次筛选时有"只看某一场"提示与清除入口', () => {
    expect(sfcSource).toContain('清除场次筛选');
    expect(sfcSource).toContain('clearSessionFilter');
  });

  it('主从两栏：左列记录流 + 右列详情，各有 aria-label', () => {
    expect(sfcSource).toContain('aria-label="问题反馈列表"');
    expect(sfcSource).toContain('aria-label="问题反馈详情"');
  });

  it('列表行显示时间、类型标签、画面标记、场次（或不在开播中记的）、两段原文', () => {
    expect(sfcSource).toContain('pf-row-time');
    expect(sfcSource).toContain('kindTagType(item.kind)');
    expect(sfcSource).toContain('有画面');
    expect(sfcSource).toContain('不在开播中记的');
    expect(sfcSource).toContain('pf-row-intent');
    expect(sfcSource).toContain('pf-row-observed');
  });

  it('分页有"加载更多"按钮', () => {
    expect(sfcSource).toContain('加载更多');
  });

  it('深链：session 与 selected 都从地址栏 query 读取，选中用 replace 同步', () => {
    expect(sfcSource).toContain("queryId('session')");
    expect(sfcSource).toContain("queryId('selected')");
    expect(sfcSource).toContain('router.replace');
  });

  it('空态：没有记录与没有选中各有一句引导文案', () => {
    expect(sfcSource).toContain('她还没有记过问题');
    expect(sfcSource).toContain('从左侧选一条记录');
  });

  it('详情区按种类分块渲染，截图加载失败有兜底文案', () => {
    expect(sfcSource).toContain('groupEvidence');
    expect(sfcSource).toContain('pf-code-block');
    expect(sfcSource).not.toContain('（已截断）');
    expect(sfcSource).toContain('截图取不到');
    expect(sfcSource).toContain('snapshotUrl');
  });

  it('错误文案走 getApiErrorMessage', () => {
    expect(sfcSource).toContain('getApiErrorMessage');
  });
});
