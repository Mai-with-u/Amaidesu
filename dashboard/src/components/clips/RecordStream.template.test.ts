// RecordStream.vue 合并视图语义的源码结构守护测试
//
// 项目无组件挂载测试环境（无 jsdom 环境下的 vue 插件，无法编译 .vue 单文件
// 组件），按既有惯例（SegmentTimeline.template.test.ts）降级为源码结构断言。
//
// 守护的语义：合并视图 = 记录流是底稿、切片段锚在其上；只看段默认（核对是
// 第一任务）、全部记录是浏览找素材的主模式；播放跟随被用户滚动打断后必须
// 有"回到播放头"的恢复入口；行分组装配的纯函数在 clipRecords.test.ts 单测。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const sfcSource = readFileSync(
  fileURLToPath(new URL('./RecordStream.vue', import.meta.url)),
  'utf-8',
);

describe('本场记录合并视图', () => {
  it('两种阅读模式共用一个面：只看段默认、全部记录一键切', () => {
    expect(sfcSource).toMatch(/const mode = ref<'segments' \| 'all'>\('segments'\)/);
    expect(sfcSource).toContain('只看段');
    expect(sfcSource).toContain('全部记录');
  });

  it('记录行主操作 = 跳转播放；行尾次操作建段/设起止经事件抛给页面', () => {
    expect(sfcSource).toContain('@click="onRecordClick(row.record)"');
    expect(sfcSource).toContain("emit('create-from-record', row.record)");
    expect(sfcSource).toContain("emit('set-start', row.record)");
    expect(sfcSource).toContain("emit('set-end', row.record)");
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
    expect(sfcSource).toContain('这段范围内没有已加载的记录');
  });

  it('状态页签只在只看段模式出现，类型过滤只在全部记录模式出现', () => {
    expect(sfcSource).toMatch(/v-if="mode === 'segments' && searchResults === null"/);
    expect(sfcSource).toMatch(/v-if="mode === 'all' && searchResults === null"/);
  });

  it('搜索态：命中行替换记录流，空命中与检索范围独立提示', () => {
    expect(sfcSource).toContain('搜索命中');
    expect(sfcSource).toContain('全场没有命中');
    // 搜索态不显示"加载更早"（整场检索不受已加载窗口限制）
    expect(sfcSource).toMatch(/v-else-if="hasMoreOlder"/);
  });

  it('行装配走 clipRecords 的 buildStreamRows 纯函数，不内联分组逻辑', () => {
    expect(sfcSource).toContain('buildStreamRows({');
    expect(sfcSource).not.toContain('function buildStreamRows');
  });

  it('记录行视觉权重：弹幕行弱化样式存在（台词主、素材稀缺度分层）', () => {
    expect(sfcSource).toMatch(/\.clip-record-row\.is-danmaku \{/);
  });
});
