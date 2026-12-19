// @vitest-environment happy-dom
// ClipPreviewPlayer 加载后自动播放开关的行为级测试：pauseOnLoad=true 时
// 元数据可读不调 play()（拖动浏览结束的开窗停在所指时刻保持暂停），默认调 play()。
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
