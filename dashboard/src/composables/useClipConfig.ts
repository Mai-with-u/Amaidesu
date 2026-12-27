/**
 * 切片页配置子域组合式：切片配置的读取与保存（后端写盘 + 免重启重装配）。
 *
 * 服务未装配时后端也返回当前配置，装配态用 assembled 区分；装配与否决定
 * 场次列表等其余子域是否可用（页面据此引导先配置）。
 */
import { ref } from 'vue';
import { ElMessage } from 'element-plus';
import { clipsApi } from '@/api/clips';
import { getApiErrorMessage } from '@/utils/apiError';
import type { ClipConfig, ClipConfigState } from '@/types/clips';

export function useClipConfig() {
  const configState = ref<ClipConfigState | null>(null);
  const configSaving = ref(false);

  /** 读切片配置（服务未装配时后端也返回当前配置，装配态用 assembled 区分） */
  async function loadConfig(): Promise<ClipConfigState | null> {
    try {
      const { data } = await clipsApi.getConfig();
      configState.value = data;
      return data;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '加载切片配置失败'));
      return null;
    }
  }

  /** 保存切片配置（后端写盘 + 免重启重装配），返回是否成功 */
  async function saveConfig(config: ClipConfig): Promise<boolean> {
    configSaving.value = true;
    try {
      const { data } = await clipsApi.saveConfig(config);
      if (data.success) {
        ElMessage.success(data.message || '切片配置已保存');
        await loadConfig();
        return true;
      }
      ElMessage.error(data.message || '保存失败');
      return false;
    } catch (error) {
      ElMessage.error(getApiErrorMessage(error, '保存切片配置失败'));
      return false;
    } finally {
      configSaving.value = false;
    }
  }

  return { configState, configSaving, loadConfig, saveConfig };
}
