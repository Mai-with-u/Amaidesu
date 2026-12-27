/**
 * useClipConfig 组合式测试：mock 的 api 驱动，验证配置读面的装配态填充与
 * 保存成功/失败路径（形态对齐 useSessionRecords.test.ts）。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  clipsApi: {
    getConfig: vi.fn(),
    saveConfig: vi.fn(),
  },
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

vi.mock('@/api/clips', () => ({ clipsApi: mocks.clipsApi }));
vi.mock('element-plus', () => ({ ElMessage: mocks.ElMessage }));

import { useClipConfig } from '@/composables/useClipConfig';
import { getApiErrorMessage } from '@/utils/apiError';

function ok<T>(data: T) {
  return Promise.resolve({ data });
}

const CONFIG_STATE = {
  assembled: false,
  config: {
    enabled: false,
    recording_dir: '',
    ffmpeg_path: '',
    output_dir: '',
    llm_profile: 'settle',
    reencode: false,
    min_segment_seconds: 30,
    max_segment_seconds: 300,
  },
  recording_dir_exists: false,
};

beforeEach(() => {
  vi.clearAllMocks();
});

describe('useClipConfig', () => {
  it('loadConfig 填充装配态并原样返回', async () => {
    const config = useClipConfig();
    mocks.clipsApi.getConfig.mockReturnValue(ok(CONFIG_STATE));
    expect(await config.loadConfig()).toEqual(CONFIG_STATE);
    expect(config.configState.value).toEqual(CONFIG_STATE);
  });

  it('saveConfig 成功回读配置并弹成功提示；失败（业务拒绝或网络错）返回 false 并弹错', async () => {
    const config = useClipConfig();
    mocks.clipsApi.saveConfig.mockReturnValue(
      ok({
        success: true,
        message: '切片配置已保存并生效',
        assembled: true,
        recording_dir_exists: true,
      }),
    );
    mocks.clipsApi.getConfig.mockReturnValue(
      ok({ ...CONFIG_STATE, assembled: true, recording_dir_exists: true }),
    );
    expect(await config.saveConfig({ ...CONFIG_STATE.config, recording_dir: 'E:\\rec' })).toBe(
      true,
    );
    expect(config.configState.value?.assembled).toBe(true);
    expect(mocks.ElMessage.success).toHaveBeenCalled();

    // 业务拒绝（success=false）：不回读，弹后端给的失败信息
    mocks.clipsApi.saveConfig.mockReturnValue(ok({ success: false, message: '录播目录不存在' }));
    expect(await config.saveConfig(CONFIG_STATE.config)).toBe(false);
    expect(mocks.ElMessage.error).toHaveBeenCalledWith('录播目录不存在');

    mocks.clipsApi.saveConfig.mockRejectedValue(new Error('写盘失败'));
    expect(await config.saveConfig(CONFIG_STATE.config)).toBe(false);
    expect(mocks.ElMessage.error).toHaveBeenCalledWith(
      getApiErrorMessage(new Error('写盘失败'), '保存切片配置失败'),
    );
  });
});
