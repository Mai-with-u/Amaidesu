// ClipPreviewPlayer.vue 播放器语义的源码结构守护测试
//
// 挂载级交互测试见 SegmentTimeline.test.ts 同款 happy-dom 环境；本文件锁的是
// 源码里的关键结构，防止重构时交互语义无声漂移。
//
// 守护的语义：倍速档位作用于 playbackRate（换源重建后恢复）、循环区间由页
// 面按选中段传入（开时越终点回起点、关时维持自动停点）、逐帧步进播放中先
// 暂停；快捷键不劫持输入框聚焦；定位未完成时合并拖动浏览的连续跳转。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const sfcSource = readFileSync(
  fileURLToPath(new URL('./ClipPreviewPlayer.vue', import.meta.url)),
  'utf-8',
);

describe('切片预览播放器', () => {
  it('倍速档位作用于 playbackRate，换源重建后恢复当前档', () => {
    expect(sfcSource).toMatch(/const RATES = \[0\.5, 1, 1\.5, 2, 3, 4\] as const/);
    expect(sfcSource).toContain('player.playbackRate = RATES[rateIndex.value]');
    // 重建与档位变动都重新应用（onLoadedMetadata 与 watch 双路）
    expect(sfcSource).toContain('applyRate(); // 重建后的视频元素恢复当前倍速');
    expect(sfcSource).toMatch(/watch\(\[rateIndex, playerSeq\], applyRate\)/);
  });

  it('循环区间由页面按选中段传入，开时越终点回起点，关时维持自动停点', () => {
    expect(sfcSource).toContain('loopWallRange');
    // 墙钟区间换算为视频内时间；无区间（无选中段/预览未开）时不可用
    expect(sfcSource).toMatch(/const loopRangeS = computed/);
    expect(sfcSource).toMatch(
      /if \(loopEnabled\.value && range !== null && player\.currentTime > range\.endS\) \{\s*player\.currentTime = range\.startS;/,
    );
    expect(sfcSource).toMatch(
      /else if \(endS !== null && player\.currentTime > endS\) \{\s*player\.pause\(\);/,
    );
    // 快捷键同样以区间可用为前提
    expect(sfcSource).toContain(
      'if (loopRangeS.value !== null) loopEnabled.value = !loopEnabled.value;',
    );
  });

  it('逐帧步进播放中先暂停，复用墙钟回报路径；快捷键扩展不劫持输入框', () => {
    expect(sfcSource).toMatch(/if \(!player\.paused\) player\.pause\(\);/);
    expect(sfcSource).toContain("event.key === ','");
    expect(sfcSource).toContain("event.key === '.'");
    expect(sfcSource).toContain("event.key === '['");
    expect(sfcSource).toContain("event.key === ']'");
    expect(sfcSource).toContain('isEditableTarget(event)');
  });

  it('定位合并：上一次定位未完成（seeking）时记下最新目标，seeked 后补发；拖动浏览可暂停视频', () => {
    expect(sfcSource).toMatch(/if \(player\.seeking\) \{\s*pendingSeekWallMs = wallMs;/);
    expect(sfcSource).toMatch(/function onSeeked\(\): void \{[\s\S]*?seekToWall\(pending\)/);
    expect(sfcSource).toContain('@seeked="onSeeked"');
    expect(sfcSource).toMatch(/defineExpose\(\{ seekToWall, currentWallMs, togglePlay, pause \}\)/);
  });
});
