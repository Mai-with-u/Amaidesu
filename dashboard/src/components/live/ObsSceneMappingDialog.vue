<template>
  <el-dialog
    :model-value="modelValue"
    title="OBS 场景标注"
    width="460px"
    :close-on-click-modal="false"
    @update:model-value="emit('update:modelValue', $event as boolean)"
  >
    <div v-loading="loading" class="obs-map-body">
      <p class="obs-map-status" :class="{ 'is-connected': state?.connected }">
        <template v-if="!state">正在读取 OBS 场景列表...</template>
        <template v-else-if="!state.assembled">
          {{ state.detail || 'OBS 提供者未启用，可先手填场景名保存到 tools.toml' }}
        </template>
        <template v-else-if="!state.connected">
          {{ state.detail || 'OBS 未连接，可先手动输入场景名；连上 OBS 后再核对下拉选择' }}
        </template>
        <template v-else>
          OBS 已连接（共 {{ state.scenes.length }} 个场景<span v-if="state.current_scene"
            >，当前：{{ state.current_scene }}</span
          >）
        </template>
      </p>

      <el-form label-width="96px" size="small" class="obs-map-form">
        <el-form-item label="候场倒计时">
          <el-select
            v-if="useSelect"
            v-model="form.countdown_scene"
            filterable
            clearable
            allow-create
            default-first-option
            placeholder="留空 = 候场不切场景"
            class="obs-map-input"
          >
            <el-option v-for="name in sceneOptions" :key="name" :label="name" :value="name" />
          </el-select>
          <el-input
            v-else
            v-model="form.countdown_scene"
            clearable
            placeholder="留空 = 候场不切场景"
          />
        </el-form-item>

        <el-form-item label="正式直播">
          <el-select
            v-if="useSelect"
            v-model="form.live_scene"
            filterable
            clearable
            allow-create
            default-first-option
            placeholder="留空 = 开播/恢复不切场景"
            class="obs-map-input"
          >
            <el-option v-for="name in sceneOptions" :key="name" :label="name" :value="name" />
          </el-select>
          <el-input
            v-else
            v-model="form.live_scene"
            clearable
            placeholder="留空 = 开播/恢复不切场景"
          />
        </el-form-item>

        <el-form-item label="临时维护">
          <el-select
            v-if="useSelect"
            v-model="form.maintenance_scene"
            filterable
            clearable
            allow-create
            default-first-option
            placeholder="留空 = 维护不切场景"
            class="obs-map-input"
          >
            <el-option v-for="name in sceneOptions" :key="name" :label="name" :value="name" />
          </el-select>
          <el-input
            v-else
            v-model="form.maintenance_scene"
            clearable
            placeholder="留空 = 维护不切场景"
          />
        </el-form-item>
      </el-form>

      <p v-if="error" class="obs-map-error">{{ error }}</p>
    </div>

    <template #footer>
      <el-button size="small" :disabled="saving" @click="loadScenes">刷新列表</el-button>
      <el-button size="small" :disabled="saving" @click="emit('update:modelValue', false)"
        >取消</el-button
      >
      <el-button size="small" type="primary" :loading="saving" @click="save">保存并应用</el-button>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
/**
 * OBS 三角色场景标注弹窗（候场 / 正式 / 维护）。
 *
 * OBS 已连接且返回场景列表时用可搜索下拉选择；未连接或未装配时自动退化为手填输入框。
 * 保存走 PUT /api/v1/studio/obs/scenes，写盘 tools.toml 并立即热更新运行中 OBSProvider。
 */
import { computed, reactive, ref, watch } from 'vue';
import { ElMessage } from 'element-plus';
import { studioApi } from '@/api';
import type { ObsSceneState } from '@/types';
import { getApiErrorMessage } from '@/utils/apiError';

const props = defineProps<{
  modelValue: boolean;
}>();

const emit = defineEmits<{
  'update:modelValue': [value: boolean];
  saved: [state: ObsSceneState];
}>();

const loading = ref(false);
const saving = ref(false);
const error = ref('');
const state = ref<ObsSceneState | null>(null);

const form = reactive({
  countdown_scene: '',
  live_scene: '',
  maintenance_scene: '',
});

const useSelect = computed(() => Boolean(state.value?.connected && state.value.scenes.length > 0));
const sceneOptions = computed(() => {
  const base = state.value?.scenes ?? [];
  const merged = new Set(base);
  for (const configured of [form.countdown_scene, form.live_scene, form.maintenance_scene]) {
    const trimmed = configured.trim();
    if (trimmed) merged.add(trimmed);
  }
  return Array.from(merged);
});

async function loadScenes(): Promise<void> {
  loading.value = true;
  error.value = '';
  try {
    const { data } = await studioApi.getObsScenes();
    state.value = data;
    form.countdown_scene = data.countdown_scene;
    form.live_scene = data.live_scene;
    form.maintenance_scene = data.maintenance_scene;
  } catch (e) {
    error.value = getApiErrorMessage(e, '读取 OBS 场景列表失败');
  } finally {
    loading.value = false;
  }
}

async function save(): Promise<void> {
  saving.value = true;
  error.value = '';
  try {
    const { data } = await studioApi.updateObsSceneRoles({
      countdown_scene: form.countdown_scene.trim(),
      live_scene: form.live_scene.trim(),
      maintenance_scene: form.maintenance_scene.trim(),
    });
    state.value = data;
    ElMessage.success('OBS 场景标注已保存并生效');
    emit('saved', data);
    emit('update:modelValue', false);
  } catch (e) {
    error.value = getApiErrorMessage(e, '保存 OBS 场景标注失败');
  } finally {
    saving.value = false;
  }
}

watch(
  () => props.modelValue,
  visible => {
    if (visible) void loadScenes();
  },
);
</script>

<style scoped>
.obs-map-status {
  margin: 0 0 12px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.obs-map-status.is-connected {
  color: var(--el-color-success);
}

.obs-map-input {
  width: 100%;
}

.obs-map-error {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--el-color-danger);
}
</style>
