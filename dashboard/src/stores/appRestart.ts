/**
 * 服务进程生命周期操作的全局单例状态与流程：重启（发请求 → 进度遮罩 → 健康检查
 * 循环）与关闭（发请求 → 遮罩显示已关闭终态）。
 *
 * 遮罩 UI 挂在 AppLayout（全局唯一挂点），任何页面经 beginRestart()/
 * beginShutdown() 触发都会点亮同一遮罩；重启的健康检查失败可重试或整页刷新。
 * 定时器只服务于一次流程，流程终止（成功/失败）即清理；store 与应用壳同
 * 生命周期，不随页面卸载。
 */
import { ref } from 'vue';
import { defineStore } from 'pinia';
import { ElMessage } from 'element-plus';

import { configApi, systemApi } from '@/api';
import { getApiErrorMessage } from '@/utils/apiError';

export type LifecycleOverlayMode = 'restart' | 'shutdown';

export type RestartOverlayStatus =
  | 'requesting'
  | 'restarting'
  | 'checking'
  | 'success'
  | 'failed'
  | 'shutdown';

/** 发出关闭请求后到显示"服务已关闭"终态前的等待（毫秒）：给进程退出留时间 */
const SHUTDOWN_SETTLE_DELAY_MS = 2000;

export const useAppRestartStore = defineStore('app-restart', () => {
  const restarting = ref(false);
  const mode = ref<LifecycleOverlayMode>('restart');
  const overlayVisible = ref(false);
  const overlayStatus = ref<RestartOverlayStatus>('requesting');
  const overlayElapsed = ref(0);
  const overlayCheckAttempts = ref(0);
  const overlayMaxAttempts = 60;

  let elapsedTimer: ReturnType<typeof setInterval> | null = null;
  let healthTimer: ReturnType<typeof setInterval> | null = null;
  let shutdownTimer: ReturnType<typeof setTimeout> | null = null;

  function clearAllTimers(): void {
    if (elapsedTimer !== null) {
      clearInterval(elapsedTimer);
      elapsedTimer = null;
    }
    if (healthTimer !== null) {
      clearInterval(healthTimer);
      healthTimer = null;
    }
  }

  /** 等待秒数计时：真实经过时间，遮罩展示"已等待 N 秒"的唯一数据源 */
  function startElapsedTimer(): void {
    elapsedTimer = setInterval(() => {
      overlayElapsed.value += 1;
    }, 1000);
  }

  /** 健康检查循环：恢复可达即收尾，连续失败到上限置失败（可手动重试） */
  function pollHealth(): void {
    let attempts = 0;
    healthTimer = setInterval(async () => {
      attempts += 1;
      overlayCheckAttempts.value = attempts;
      try {
        await systemApi.getHealth();
        clearAllTimers();
        overlayStatus.value = 'success';
        setTimeout(() => {
          overlayVisible.value = false;
          restarting.value = false;
          ElMessage.success('服务重启完成');
        }, 1200);
      } catch {
        if (attempts >= overlayMaxAttempts) {
          clearAllTimers();
          overlayStatus.value = 'failed';
          restarting.value = false;
        }
      }
    }, 2000);
  }

  /** 触发重启并接管全局遮罩流程；调用方负责先行向用户确认 */
  async function beginRestart(): Promise<void> {
    mode.value = 'restart';
    restarting.value = true;
    overlayVisible.value = true;
    overlayStatus.value = 'requesting';
    overlayElapsed.value = 0;
    overlayCheckAttempts.value = 0;

    try {
      const response = await configApi.restart();
      if (!response.data.success) {
        overlayStatus.value = 'failed';
        ElMessage.error(`重启失败: ${response.data.message}`);
        restarting.value = false;
        return;
      }

      overlayStatus.value = 'restarting';
      startElapsedTimer();

      // 等后端退出后开始检查
      await new Promise(resolve => setTimeout(resolve, 3000));

      overlayStatus.value = 'checking';
      pollHealth();
    } catch (e) {
      clearAllTimers();
      overlayStatus.value = 'failed';
      ElMessage.error(`重启失败: ${getApiErrorMessage(e, '网络错误')}`);
      restarting.value = false;
    }
  }

  /**
   * 触发关闭并接管全局遮罩流程；调用方负责先行向用户确认。
   *
   * 关闭后服务进程退出且不拉起新实例，没有可轮询的目标，因此不走健康
   * 检查：请求成功后短暂等待，直接显示"服务已关闭"终态遮罩。
   */
  async function beginShutdown(): Promise<void> {
    mode.value = 'shutdown';
    restarting.value = true;
    overlayVisible.value = true;
    overlayStatus.value = 'requesting';

    try {
      const response = await configApi.shutdown();
      if (!response.data.success) {
        overlayStatus.value = 'failed';
        ElMessage.error(`关闭失败: ${response.data.message}`);
        restarting.value = false;
        return;
      }

      if (shutdownTimer !== null) {
        clearTimeout(shutdownTimer);
      }
      shutdownTimer = setTimeout(() => {
        shutdownTimer = null;
        overlayStatus.value = 'shutdown';
        restarting.value = false;
      }, SHUTDOWN_SETTLE_DELAY_MS);
    } catch (e) {
      overlayStatus.value = 'failed';
      ElMessage.error(`关闭失败: ${getApiErrorMessage(e, '网络错误')}`);
      restarting.value = false;
    }
  }

  /** 健康检查失败后的手动重试 */
  function retryHealthCheck(): void {
    clearAllTimers();
    overlayStatus.value = 'checking';
    overlayCheckAttempts.value = 0;
    pollHealth();
  }

  return {
    restarting,
    mode,
    overlayVisible,
    overlayStatus,
    overlayElapsed,
    overlayCheckAttempts,
    overlayMaxAttempts,
    beginRestart,
    beginShutdown,
    retryHealthCheck,
  };
});
