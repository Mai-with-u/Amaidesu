// ProblemFeedback.vue 页面骨架的源码结构守护测试
//
// 项目无组件挂载测试环境（无 jsdom 环境下的 vue 插件，无法编译 .vue 单文件
// 组件），按既有惯例降级为源码结构断言。
//
// 守护的语义：页面必须有类型筛选与解决状态筛选（默认未解决）与刷新（顶栏）、带场次筛选的
// 清除入口、左列表右详情的主从结构、"加载更多"翻页、?session= / ?selected= 深链的
// 地址栏同步、两条空态文案（没有记录 / 没有选中），以及解决标记的入口（标记解决三选一、
// 撤销、已解决行降透明度）。误删任何一块都会让页面的基本使用动线断掉。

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

  it('详情栏有「问题反馈推送」块：开发群与 GitHub issue 两行，渠道名走助手', () => {
    expect(sfcSource).toContain('aria-label="问题反馈推送"');
    expect(sfcSource).toContain('问题反馈推送');
    expect(sfcSource).toContain("deliveryChannelLabel('maigo_group')");
    expect(sfcSource).toContain("deliveryChannelLabel('github_issue')");
    expect(sfcSource).toContain('maigoGroupDeliveryView');
    expect(sfcSource).toContain('githubIssueDeliveryView');
    expect(sfcSource).toContain('latestDeliveryByChannel');
  });

  it('开发群行：状态文案带时刻，重发按钮触发 POST 后重拉结果', () => {
    expect(sfcSource).toContain('maigoView.timeText');
    expect(sfcSource).toContain('redeliverMaigoGroup');
    expect(sfcSource).toContain("problemFeedbackApi.redeliver(id, 'maigo_group')");
    expect(sfcSource).toContain('reloadDeliveries');
  });

  it('GitHub issue 行：推成给新标签链接，其余给起草按钮开弹窗', () => {
    expect(sfcSource).toContain('查看 issue');
    expect(sfcSource).toContain('target="_blank"');
    expect(sfcSource).toContain('起草 issue');
    expect(sfcSource).toContain('IssueDraftDialog');
    expect(sfcSource).toContain('issueDialogVisible');
  });

  it('详情加载后拉推送结果，弹窗保存后重拉，换选中清空结果', () => {
    expect(sfcSource).toContain('void reloadDeliveries()');
    expect(sfcSource).toContain('@saved="reloadDeliveries"');
    expect(sfcSource).toContain('latestDeliveries.value = {}');
  });

  it('现在有手动操作，页面不再有「只读」字样', () => {
    expect(sfcSource).not.toContain('只读');
  });

  it('筛选条有第三个下拉「解决状态」，默认未解决，含全部/未解决/已解决三项', () => {
    expect(sfcSource).toContain('label="全部解决状态"');
    expect(sfcSource).toContain('label="未解决"');
    expect(sfcSource).toContain('label="已解决"');
    expect(sfcSource).toContain("statusFilter = ref<'all' | ProblemFeedbackStatus>('open')");
  });

  it('列表头计数是「共 N 条 · 未解决 M 条」，M 按 openCount 算', () => {
    expect(sfcSource).toContain('共 {{ total }} 条 · 未解决 {{ openCount }} 条');
    expect(sfcSource).toContain("items.value.filter(item => item.status === 'open').length");
  });

  it('已解决列表行降透明度并带原因徽标，未解决行原样', () => {
    expect(sfcSource).toContain("'is-resolved': isResolved(item.status)");
    expect(sfcSource).toContain('closeReasonLabel(item.close_reason)');
  });

  it('详情栏有解决状态行：状态标签、关闭时刻、原因标签', () => {
    expect(sfcSource).toContain('aria-label="解决状态"');
    expect(sfcSource).toContain('statusLabel(detail.status)');
    expect(sfcSource).toContain('formatDateTime(detail.closed_at_ms)');
    expect(sfcSource).toContain('closeReasonLabel(detail.close_reason)');
  });

  it('未解决时给「标记解决」入口：展开三选一（默认已解决）+ 确认', () => {
    expect(sfcSource).toContain('标记解决');
    expect(sfcSource).toContain('closeReason = ref<ProblemFeedbackCloseReason>(\'resolved\')');
    expect(sfcSource).toContain('label="与另一条重复"');
    expect(sfcSource).toContain('label="不打算修"');
    expect(sfcSource).toContain('confirmClose');
  });

  it('已解决时给「撤销」按钮；动作成功后重拉详情与列表', () => {
    expect(sfcSource).toContain('撤销');
    expect(sfcSource).toContain('reopenSelected');
    expect(sfcSource).toContain('reloadFromFirstPage');
  });
});
