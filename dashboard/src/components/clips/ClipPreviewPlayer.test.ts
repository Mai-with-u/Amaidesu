// @vitest-environment happy-dom
// ClipPreviewPlayer 行为级测试：pauseOnLoad 加载后自动播放开关（true 时
// 元数据可读不调 play()，拖动浏览结束的开窗停在所指时刻保持暂停），以及
// 换入同源预览时丢弃未补发的拖动定位目标。
// 注意 Vue 会把缺省的 Boolean prop 转型为 false，因此缺省语义必须落在"不暂停"一侧。
import { mount } from '@vue/test-utils';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import ClipPreviewPlayer from './ClipPreviewPlayer.vue';
import type { ClipPreviewState } from '@/types/clips';

const wrappers: Array<{ unmount: () => void }> = [];

function makePreview(): ClipPreviewState {
  return {
    src: '/api/v1/clips/preview?path=demo.mkv',
    title: '测试预览',
    seekS: 12,
    durationS: null,
    wallStartMs: 1_000,
    sourcePath: 'demo.mkv',
    wholeFile: true,
  };
}

function mountPlayer(pauseOnLoad: boolean | undefined) {
  const wrapper = mount(ClipPreviewPlayer, {
    props: {
      preview: makePreview(),
      previewConverting: false,
      canMark: false,
      sessionStartMs: 1_000,
      loopWallRange: null,
      ...(pauseOnLoad === undefined ? {} : { pauseOnLoad }),
    },
    global: { stubs: { ElButton: true } },
    attachTo: document.body,
  });
  wrappers.push(wrapper);
  return wrapper;
}

let playSpy: ReturnType<typeof vi.spyOn> | null = null;

beforeAll(() => {
  // happy-dom 的媒体元素播放是无操作的桩，spy 后可数调用次数
  playSpy = vi.spyOn(HTMLMediaElement.prototype, 'play').mockResolvedValue(undefined);
});

afterEach(() => {
  wrappers.splice(0).forEach(wrapper => wrapper.unmount());
  playSpy?.mockClear();
});

afterAll(() => {
  playSpy?.mockRestore();
});

describe('加载后自动播放开关', () => {
  it('pauseOnLoad=true：loadedmetadata 后停在起播位置，不调 play()', async () => {
    const wrapper = mountPlayer(true);
    const video = wrapper.find('video');
    expect(video.exists()).toBe(true);
    await video.trigger('loadedmetadata');
    expect(playSpy).not.toHaveBeenCalled();
    // 位置仍被回报（停在 seekS 对应的墙钟时刻）
    expect(wrapper.emitted('playhead')?.at(-1)).toEqual([1_000 + 12_000]);
  });

  it('默认（不传 pauseOnLoad）：loadedmetadata 后自动开播', async () => {
    const wrapper = mountPlayer(undefined);
    await wrapper.find('video').trigger('loadedmetadata');
    expect(playSpy).toHaveBeenCalledTimes(1);
  });

  it('显式 pauseOnLoad=false：loadedmetadata 后自动开播', async () => {
    const wrapper = mountPlayer(false);
    await wrapper.find('video').trigger('loadedmetadata');
    expect(playSpy).toHaveBeenCalledTimes(1);
  });
});

describe('换入同源预览时丢弃未补发的拖动定位目标', () => {
  it('seeking 中暂存目标后同源换入新预览：写新位置并清掉目标，seeked 后不再跳回旧目标', async () => {
    const wrapper = mountPlayer(true);
    const video = wrapper.find('video').element as HTMLVideoElement;
    await wrapper.find('video').trigger('loadedmetadata');
    // 模拟拖动浏览留下的未完成定位：视频处于 seeking，目标暂存待 seeked 补发
    Object.defineProperty(video, 'seeking', { get: () => true, configurable: true });
    Object.defineProperty(video, 'readyState', { get: () => 1, configurable: true });
    (wrapper.vm as unknown as { seekToWall: (wallMs: number) => void }).seekToWall(60_000);
    // 同源换入新预览（src 相同、seekS 变为 30s）：watch 直接写 currentTime
    await wrapper.setProps({ preview: { ...makePreview(), seekS: 30 } });
    expect(video.currentTime).toBe(30);
    // seeked 触发时暂存目标已被丢弃：不再定位回拖动的最后位置（61s）
    await wrapper.find('video').trigger('seeked');
    expect(video.currentTime).toBe(30);
    expect(wrapper.emitted('playhead')?.at(-1)).toEqual([1_000 + 30_000]);
  });
});
