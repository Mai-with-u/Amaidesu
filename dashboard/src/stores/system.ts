import { defineStore } from 'pinia';
import { ref } from 'vue';
import { systemApi } from '@/api';
import { getApiErrorMessage } from '@/utils/apiError';
import type { SystemStatusResponse } from '@/types';

/**
 * 系统状态 store
 *
 * `/api/v1/system/status` 返回 running/uptime_ms/version/python_version + groups.{collectors,agents,tools}
 * + event_bus.total_events。
 */
export const useSystemStore = defineStore('system', () => {
  const status = ref<SystemStatusResponse | null>(null);
  const loading = ref(false);
  const error = ref<string | null>(null);

  async function fetchStatus() {
    loading.value = true;
    error.value = null;
    try {
      const response = await systemApi.getStatus();
      status.value = response.data;
    } catch (e) {
      error.value = getApiErrorMessage(e, 'Failed to fetch status');
    } finally {
      loading.value = false;
    }
  }

  // 引用计数式轮询管理：多个组件可共享同一 setInterval，最后一个使用者离开时才真正停止
  let _pollInterval: ReturnType<typeof setInterval> | null = null;
  let _pollCount = 0;
  let _pollIntervalMs = 1000;

  // 轮询只刷新系统状态。组件清单由消费方自刷新（采集器页 8s 静默轮询、
  // 组件页挂载与控制操作后刷新、直播候场检查自拉），壳层不代拉——
  // 非静默拉取会翻转 components store 的 loading，把组件页左栏每秒打成骨架屏。
  async function _pollOnce() {
    await fetchStatus();
  }

  function startPolling(intervalMs: number = 1000) {
    _pollCount++;
    if (_pollInterval === null) {
      _pollIntervalMs = intervalMs;
      // 首次启动立即调一次
      void _pollOnce();
      _pollInterval = setInterval(() => {
        void _pollOnce();
      }, _pollIntervalMs);
    }
  }

  function stopPolling() {
    _pollCount = Math.max(0, _pollCount - 1);
    if (_pollCount === 0 && _pollInterval !== null) {
      clearInterval(_pollInterval);
      _pollInterval = null;
    }
  }

  return {
    status,
    loading,
    error,
    fetchStatus,
    startPolling,
    stopPolling,
  };
});
