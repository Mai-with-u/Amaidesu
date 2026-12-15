/**
 * LLM 请求挂载图片的懒取缓存（时间线卡片"图片 N"入口的查询接口）。
 *
 * 入口胶囊的数字来自批量统计（useRoundTokenStats 的 image_count），点击弹出
 * 弹层时才按 request_id 取实际图片（GET /llm/history/{id}/images，data URL
 * 数组）。模块级缓存按 request_id 记成功结果：同会话内多张卡共用同一指针、
 * 同卡重复开合都不重发；失败不缓存，重开弹层即重试。
 */
import { ref } from 'vue';
import { llmApi } from '@/api';
import { getApiErrorMessage } from '@/utils/apiError';

/** request_id → 已取到的图片（data URL，按消息顺序）；只记成功结果 */
const imagesCache = new Map<string, string[]>();

export function useRequestImages() {
  const loading = ref(false);
  const images = ref<string[]>([]);
  const errorText = ref('');
  /** 已成功加载的指针：同一指针重复打开直接命中本地状态，不重发请求 */
  let loadedRequestId: string | null = null;

  /** 弹层打开时调用：确保该指针的图片已就位（缓存命中不发网络请求） */
  async function ensureImages(requestId: string): Promise<void> {
    if (loadedRequestId === requestId) return;
    loading.value = true;
    errorText.value = '';
    try {
      const cached = imagesCache.get(requestId);
      if (cached) {
        images.value = cached;
      } else {
        const response = await llmApi.getRequestImages(requestId);
        imagesCache.set(requestId, response.data.images);
        images.value = response.data.images;
      }
      loadedRequestId = requestId;
    } catch (error) {
      // 失败不缓存：文案展示后端 detail（如"请求正文已过保留期"），重开可重试
      errorText.value = getApiErrorMessage(error, '图片加载失败');
    } finally {
      loading.value = false;
    }
  }

  return { loading, images, errorText, ensureImages };
}
