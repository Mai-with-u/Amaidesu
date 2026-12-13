// useRequestImages.ts 请求图片懒取缓存的测试
//
// 覆盖：首次打开才发请求、成功结果按 request_id 缓存（二次打开不重发）、
// 失败展示后端 detail 文案且不缓存（重开可重试）。
// 注意：图片缓存是模块级（同会话跨卡共享），各用例用互不相同的 request_id。

import { describe, expect, it, vi } from 'vitest';

import { llmApi } from '@/api';
import { useRequestImages } from '@/composables/live/useRequestImages';

vi.mock('@/api', async importOriginal => ({
  ...(await importOriginal<object>()),
  llmApi: {
    getRequestImages: vi.fn(),
  },
}));

const getRequestImagesMock = vi.mocked(llmApi.getRequestImages);

describe('useRequestImages', () => {
  it('首次打开才发请求，返回图片列表', async () => {
    getRequestImagesMock.mockResolvedValue({
      data: {
        request_id: 'img-r1',
        images: ['data:image/jpeg;base64,a', 'data:image/png;base64,b'],
      },
    } as never);
    const { loading, images, errorText, ensureImages } = useRequestImages();

    await ensureImages('img-r1');
    expect(getRequestImagesMock).toHaveBeenCalledTimes(1);
    expect(getRequestImagesMock).toHaveBeenCalledWith('img-r1');
    expect(images.value).toHaveLength(2);
    expect(errorText.value).toBe('');
    expect(loading.value).toBe(false);
  });

  it('同指针二次打开走缓存不重发，加载中状态先归位', async () => {
    getRequestImagesMock.mockClear();
    let resolveFetch: (value: unknown) => void = () => {};
    getRequestImagesMock.mockReturnValue(
      new Promise(resolve => {
        resolveFetch = resolve;
      }) as never,
    );
    const state = useRequestImages();
    const pending = state.ensureImages('img-cache-1');
    expect(state.loading.value).toBe(true);
    resolveFetch({ data: { request_id: 'img-cache-1', images: ['data:image/x'] } });
    await pending;

    const second = useRequestImages();
    await second.ensureImages('img-cache-1');
    expect(getRequestImagesMock).toHaveBeenCalledTimes(1);
    expect(second.images.value).toEqual(['data:image/x']);
  });

  it('失败展示后端 detail 文案且不缓存，重开弹层可重试', async () => {
    getRequestImagesMock.mockClear();
    getRequestImagesMock
      .mockRejectedValueOnce({
        response: { status: 404, data: { detail: '请求正文已过保留期或不存在' } },
      })
      .mockResolvedValueOnce({
        data: { request_id: 'img-retry', images: ['data:image/jpeg;base64,c'] },
      } as never);
    const first = useRequestImages();
    await first.ensureImages('img-retry');
    expect(first.errorText.value).toBe('请求正文已过保留期或不存在');
    expect(first.images.value).toEqual([]);

    // 失败不缓存：再次打开重发请求并成功
    const second = useRequestImages();
    await second.ensureImages('img-retry');
    expect(getRequestImagesMock).toHaveBeenCalledTimes(2);
    expect(second.errorText.value).toBe('');
    expect(second.images.value).toEqual(['data:image/jpeg;base64,c']);
  });

  it('非 HTTP 的 Error 透出自身消息（兜底串仅用于非 Error 抛掷）', async () => {
    getRequestImagesMock.mockClear();
    getRequestImagesMock.mockRejectedValueOnce(new Error('网络中断'));
    const { errorText, ensureImages } = useRequestImages();
    await ensureImages('img-fallback');
    expect(errorText.value).toBe('网络中断');
  });
});
