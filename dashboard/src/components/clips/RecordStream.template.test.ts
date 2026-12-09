// RecordStream.vue 合并视图语义的源码结构守护测试
//
// 项目无组件挂载测试环境（无 jsdom 环境下的 vue 插件，无法编译 .vue 单文件
// 组件），按既有惯例（SegmentTimeline.template.test.ts）降级为源码结构断言。
//
// 守护的语义：按任务分两个专职视图——核对队列默认（纯段卡连排、段内素材展开
// 收在控制条里，段卡之间无素材行）、素材浏览找素材（连发聚合成摘要行可展开、
// 类型多选过滤）；播放跟随被用户滚动打断后必须有"回到播放头"的恢复入口；行
// 分组装配的纯函数在 clipRecords.test.ts 单测。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const sfcSource = readFileSync(
  fileURLToPath(new URL('./RecordStream.vue', import.meta.url)),
  'utf-8',
);

const rowSource = readFileSync(
  fileURLToPath(new URL('./ClipRecordRow.vue', import.meta.url)),
  'utf-8',
);

describe('本场记录合并视图', () => {
  it('两种阅读模式共用一个面：核对队列默认、素材浏览一键切', () => {
    expect(sfcSource).toMatch(/const mode = ref<'segments' \| 'all'>\('segments'\)/);
    expect(sfcSource).toContain('核对队列');
    expect(sfcSource).toContain('素材浏览');
  });

  it('核对队列：段队列在上区，选中段素材固定在下区面板（不内联不跟队列滚走）', () => {
    expect(sfcSource).toContain('clip-queue-scroll');
    expect(sfcSource).toContain('clip-member-panel');
    expect(sfcSource).toContain('clip-member-scroll');
    // 素材区内容 = 选中段范围内的记录（不内联在段卡后）
    expect(sfcSource).toContain('memberPanelRecords');
    // 内联展开时代的控制条已退役
    expect(sfcSource).not.toContain('clip-members-toggle');
    expect(sfcSource).not.toContain('expandedSegmentIds');
  });

  it('素材浏览：段头退化成分隔条（完整段卡只在核对队列），连发聚合可展开', () => {
    expect(sfcSource).toContain('clip-stream-divider');
    // 分隔条点击选中该段
    expect(sfcSource).toMatch(
      /clip-stream-divider[\s\S]*?@click\.stop="emit\('select-segment', row\.segment\.id\)"/,
    );
    expect(sfcSource).toContain('clip-bundle-row');
    expect(sfcSource).toContain('expandedBundleIds');
    // 跟随滚动撞上收起的束时自动展开那束（scrollRecordIntoView 的兜底）
    expect(sfcSource).toContain('bundleKeyByRecordId');
  });

  it('记录行主操作 = 跳转播放；行尾次操作建段/设起止经事件抛给页面', () => {
    expect(sfcSource).toContain('@seek="onRecordClick"');
    expect(sfcSource).toContain("emit('create-from-record', record)");
    expect(sfcSource).toContain("emit('set-start', record)");
    expect(sfcSource).toContain("emit('set-end', record)");
    // 行点击恢复跟随：跳转后播放头跟随重新生效
    expect(sfcSource).toMatch(
      /function onRecordClick\(record: ClipRecord\): void \{\s*followEnabled\.value = true;\s*emit\('seek', record\.tsMs\);/,
    );
  });

  it('播放跟随：用户滚轮/触摸滚动即停，"回到播放头"恢复', () => {
    expect(sfcSource).toContain('@wheel="followEnabled = false"');
    expect(sfcSource).toContain('@touchmove="followEnabled = false"');
    expect(sfcSource).toContain('回到播放头');
  });

  it('段头经插槽由页面渲染，空范围段给补全提示', () => {
    expect(sfcSource).toContain('name="segment-head"');
    // 空范围给手动续翻出路（选段自动补窗翻满上限仍不够时）
    expect(sfcSource).toContain('自动补拉没翻到这么早');
  });

  it('状态页签只在核对队列出现，类型多选过滤只在素材浏览出现', () => {
    expect(sfcSource).toMatch(/v-if="mode === 'segments' && searchResults === null"/);
    expect(sfcSource).toMatch(/v-if="mode === 'all' && searchResults === null"/);
    expect(sfcSource).toContain('toggleTypeFilter');
  });

  it('搜索态：命中行替换整个面，空命中与检索范围独立提示', () => {
    expect(sfcSource).toContain('搜索命中');
    expect(sfcSource).toContain('全场没有命中');
    // 搜索态分支与浏览分支结构隔离：加载更早按钮只在素材浏览分支（不受窗口限制的
    // 命中行没有"加载更早"概念）
    expect(sfcSource).toMatch(/v-if="hasMoreOlder"/);
    expect(sfcSource).toMatch(/v-if="searchResults !== null"[\s\S]*?clip-stream-searchbar/);
  });

  it('行装配走 clipRecords 的 buildStreamRows 纯函数，不内联分组逻辑', () => {
    expect(sfcSource).toContain('buildStreamRows({');
    expect(sfcSource).not.toContain('function buildStreamRows');
  });

  it('记录行视觉权重：弹幕行弱化样式存在（台词主、素材稀缺度分层）', () => {
    expect(rowSource).toMatch(/\.clip-record-row\.is-danmaku \{/);
  });

  it('记录行超长文本两行截断、就地展开看全文', () => {
    expect(rowSource).toContain('-webkit-line-clamp');
    expect(rowSource).toContain('clip-record-expand');
  });
});
