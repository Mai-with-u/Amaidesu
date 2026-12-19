// @vitest-environment happy-dom
// ClipPreviewPlayer.vue 播放器语义的守护测试
//
// 源码结构断言锁关键结构，防止重构时交互语义无声漂移；挂载用例验证
// 快捷键监听随 keep-alive 激活态启停。挂载级交互测试另见
// ClipPreviewPlayer.test.ts 与 SegmentTimeline.test.ts（同款 happy-dom 环境）。
//
// 守护的语义：倍速档位作用于 playbackRate（换源重建后恢复）、循环区间由页
// 面按选中段传入（开时越终点回起点、关时维持自动停点）、逐帧步进播放中先
// 暂停、K/L 播放控制状态机（连按 L 加速，停住即复位）；快捷键不劫持输入框
// 聚焦；定位未完成时合并拖动浏览的连续跳转。

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { mount } from '@vue/test-utils';
import { defineComponent, h, KeepAlive, ref } from 'vue';
import { describe, expect, it } from 'vitest';
import ClipPreviewPlayer from './ClipPreviewPlayer.vue';
import type { ClipPreviewState } from '@/types/clips';

// happy-dom 环境下 import.meta.url 非 file 协议，走 cwd（vitest 运行目录 = dashboard/）解析
const sfcSource = readFileSync(
  resolve(process.cwd(), 'src/components/clips/ClipPreviewPlayer.vue'),
  'utf-8',
);

function makePreview(): ClipPreviewState {
  return {
    src: 'http://localhost/video.mp4',
    title: '测试预览',
    seekS: 0,
    durationS: null,
    wallStartMs: 1_000,
    sourcePath: 'D:/video.mp4',
    wholeFile: true,
  };
}

describe('切片预览播放器（源码结构）', () => {
  it('倍速档位作用于 playbackRate，换源重建后恢复当前档', () => {
    expect(sfcSource).toMatch(/const RATES = \[0\.5, 1, 1\.5, 2, 3, 4\] as const/);
    expect(sfcSource).toContain('player.playbackRate = RATES[rateIndex.value]');
    // 重建与档位变动都重新应用（onLoadedMetadata 与 watch 双路）
    expect(sfcSource).toContain('applyRate(); // 重建后的视频元素恢复当前倍速');
    expect(sfcSource).toMatch(/watch\(\[rateIndex, playerSeq\]/);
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
    // 循环只剩按钮触发，键位已让给 J/K/L 播放控制
    expect(sfcSource).not.toContain("event.key === 'l'");
    expect(sfcSource).not.toContain('循环（L）');
  });

  it('逐帧步进播放中先暂停；逗号/句号不再绑定按键', () => {
    expect(sfcSource).toMatch(/if \(!player\.paused\) player\.pause\(\);/);
    expect(sfcSource).not.toContain("event.key === ','");
    expect(sfcSource).not.toContain("event.key === '.'");
    expect(sfcSource).toContain('resolvePlayerShortcut(event)');
    expect(sfcSource).toContain('isEditableTarget(event)');
  });

  it('快捷键监听随激活态启停：onActivated/onDeactivated 挂摘，onBeforeUnmount 兜底', () => {
    expect(sfcSource).toContain('onActivated(attachKeyShortcutListener)');
    expect(sfcSource).toContain('onDeactivated(detachKeyShortcutListener)');
    expect(sfcSource).toContain('onMounted(attachKeyShortcutListener)');
    // 卸载兜底同时丢弃未补发的定位目标：组件销毁后 seeked 不再来，暂存目标已无意义
    expect(sfcSource).toMatch(
      /onBeforeUnmount\(\(\) => \{\s*detachKeyShortcutListener\(\);\s*pendingSeekWallMs = null;\s*\}\);/,
    );
  });

  it('J 与倒放模拟不落地：无倒向分支、无向后定位定时器', () => {
    expect(sfcSource).not.toContain("pressShuttle('j')");
    expect(sfcSource).not.toContain("'backward'");
    expect(sfcSource).not.toContain('REWIND_TICK_MS');
    expect(sfcSource).toMatch(/pressShuttle\(key: 'k' \| 'l'\)/);
  });

  it('视频停住（pause 事件）即复位 L 加速态，自身暂停路径先复位不二次翻转', () => {
    // 原生按钮/页面拖动/到点自动停都走 video 的 pause 事件
    expect(sfcSource).toContain('@pause="onVideoPause"');
    // 仅加速态未停时才复位——K/空格/逐帧路径先复位再暂停，pause 事件二次进入是空操作
    expect(sfcSource).toMatch(
      /function onVideoPause\(\): void \{\s*if \(shuttle\.value\.mode !== 'stopped'\) resetShuttle\(\);\s*\}/,
    );
  });

  it('定位合并：上一次定位未完成（seeking）时记下最新目标，seeked 后补发；拖动浏览可暂停视频', () => {
    expect(sfcSource).toMatch(/if \(player\.seeking\) \{\s*pendingSeekWallMs = wallMs;/);
    expect(sfcSource).toMatch(/function onSeeked\(\): void \{[\s\S]*?seekToWall\(pending\)/);
    expect(sfcSource).toContain('@seeked="onSeeked"');
    expect(sfcSource).toMatch(/defineExpose\(\{ seekToWall, currentWallMs, togglePlay, pause \}\)/);
  });

  it('提示文字独占一行：flex-basis 100% 排在控制按钮行下方', () => {
    expect(sfcSource).toMatch(/\.clip-player-marks-hint \{\s*flex-basis: 100%;/);
    // 提示在控制按钮（设为起点/终点）之后，flex 换行落在下方整行
    expect(sfcSource.indexOf('clip-player-marks-hint')).toBeGreaterThan(
      sfcSource.indexOf('设为终点（O）'),
    );
  });
});

describe('切片预览播放器（挂载）', () => {
  it('失活后按键不再生效，激活后恢复', async () => {
    const harnessEmitted: number[] = [];
    const shown = ref(true);
    const preview = makePreview();
    // keep-alive + v-if 开关触发 onActivated/onDeactivated（切页不卸载组件的真实形态）
    const Harness = defineComponent({
      setup() {
        return () =>
          h(KeepAlive, () =>
            shown.value
              ? h(ClipPreviewPlayer, {
                  preview,
                  previewConverting: false,
                  canMark: true,
                  sessionStartMs: 0,
                  loopWallRange: null,
                  onMarkStart: (wallMs: number) => harnessEmitted.push(wallMs),
                })
              : null,
          );
      },
    });
    const wrapper = mount(Harness, {
      global: { stubs: { ElButton: true } }, // 测试环境不装 Element Plus，存根掉按钮
    });
    // keep-alive 内首次挂载即触发 onActivated，监听已挂上；I 触发 mark-start
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'i' }));
    expect(harnessEmitted).toHaveLength(1);

    shown.value = false;
    await wrapper.vm.$nextTick();
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'i' }));
    expect(harnessEmitted).toHaveLength(1); // 失活后不再生效

    shown.value = true;
    await wrapper.vm.$nextTick();
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'i' }));
    expect(harnessEmitted).toHaveLength(2); // 激活后恢复

    wrapper.unmount();
  });
});
