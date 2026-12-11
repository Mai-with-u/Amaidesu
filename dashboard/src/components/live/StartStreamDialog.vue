<template>
  <el-dialog
    class="start-stream-dialog"
    :model-value="modelValue"
    title="开播"
    width="560px"
    :close-on-click-modal="false"
    :close-on-press-escape="!submitting"
    @update:model-value="onVisibleChange"
  >
    <div v-if="loadError" class="ss-load-error">
      <span>{{ loadError }}</span>
      <el-button size="small" @click="reload">重试</el-button>
    </div>
    <div v-else v-loading="loading" class="ss-body">
      <p class="ss-title-hint">
        直播进行中，这一场在页面上按开播时间显示；下播整理完会自动换成一句话标题，之后可以在场次管理页修改。
      </p>

      <div class="ss-field">
        <span class="ss-field-label">场次类型</span>
        <el-radio-group v-model="kind" size="small" aria-label="场次类型">
          <el-radio-button value="live">正式直播</el-radio-button>
          <el-radio-button value="rehearsal">彩排（模拟 / 回放 / 调试）</el-radio-button>
        </el-radio-group>
        <p class="ss-section-hint">
          {{
            kind === 'live'
              ? '面向真实观众：回顾进正式记忆线，近况同步给 MaiBot；观众模拟器会自动让路。'
              : '观众是假的或只有自己：回顾只在彩排时被读到，不对外同步；观众模拟器在这里注入，消息会存档。'
          }}
        </p>
      </div>

      <div class="ss-section-title">本次直播内容</div>
      <p class="ss-section-hint">
        勾选的开播时运行；正在运行但未勾选的会被关闭——调试残留看这里清掉。
      </p>

      <div v-for="group in planGroups" :key="group.id" class="ss-group">
        <div class="ss-group-title">{{ group.title }}</div>

        <!-- 弹幕接入为三选一（身份不互通），单选而非复选 -->
        <div v-if="group.id === 'input'" class="ss-row ss-danmaku-row">
          <el-radio-group v-model="danmaku" size="small" aria-label="B站弹幕接入">
            <el-radio-button v-for="variant in DANMAKU_VARIANTS" :key="variant" :value="variant">
              {{ DANMAKU_LABELS[variant] }}
            </el-radio-button>
            <el-radio-button value="">不接入</el-radio-button>
          </el-radio-group>
        </div>

        <div v-for="item in group.items" :key="`${item.group}/${item.name}`" class="ss-row">
          <el-checkbox
            :model-value="isChecked(item)"
            @update:model-value="toggle(item, $event as boolean)"
          >
            {{ labelOf(item) }}
          </el-checkbox>
          <span
            v-if="item.is_started && !isChecked(item)"
            class="ss-stop-hint"
            title="正在运行，且不在本次开播清单里"
          >
            开播时关闭
          </span>
          <span v-if="companionNotes[item.name]" class="ss-companion-note">
            附属：{{ companionNotes[item.name] }}
          </span>
          <span
            class="ss-run-dot"
            :class="{ 'is-on': item.is_started }"
            :title="item.is_started ? '运行中' : '未运行'"
          />
        </div>
      </div>

      <!-- TTS 开播期可见性：探针失败只提示不拦开播；引导里打开开关且引擎未装配则拦开播 -->
      <div class="ss-group">
        <div class="ss-group-title">语音合成（TTS）</div>
        <div class="ss-row">
          <el-checkbox
            :model-value="ttsEnabled"
            :disabled="ttsSaving"
            @update:model-value="onToggleTts($event as boolean)"
          >
            语音合成（TTS）
          </el-checkbox>
          <span
            class="ss-run-dot"
            :class="{ 'is-on': ttsEngineReady }"
            :title="
              ttsEngineReady ? '语音引擎已装配' : '语音引擎未装配（打开开关需重启进程才生效）'
            "
          />
        </div>
        <p v-if="ttsNotice" class="ss-tts-notice">{{ ttsNotice }}</p>
      </div>

      <div class="ss-group">
        <div class="ss-group-title">开播前候场</div>
        <div class="ss-row">
          <el-checkbox
            :model-value="preliveEnabled"
            :disabled="kind !== 'live' || !preliveAllowed"
            @update:model-value="preliveEnabled = $event as boolean"
          >
            候场倒计时
          </el-checkbox>
          <span v-if="kind !== 'live'" class="ss-section-hint">彩排直接开播，不走候场</span>
          <span v-else-if="!preliveAllowed" class="ss-section-hint">
            配置已关闭（infra.toml [prelive].enabled=false）
          </span>
        </div>
        <template v-if="preliveEnabled && kind === 'live' && preliveAllowed">
          <div class="ss-row">
            <span class="ss-field-label">倒计时</span>
            <el-input-number
              v-model="preliveDurationSec"
              :min="30"
              :max="3600"
              :step="30"
              size="small"
            />
            <span class="ss-section-hint">秒</span>
          </div>
          <div class="ss-row">
            <span class="ss-field-label">直播间地址</span>
            <el-input
              v-model="preliveStreamUrl"
              size="small"
              :placeholder="
                preliveStreamUrlHint
                  ? `留空将使用：${preliveStreamUrlHint}`
                  : '留空则按配置或 B 站房间号拼接'
              "
            />
          </div>
          <div class="ss-row ss-obs-summary">
            <span class="ss-field-label">OBS 场景</span>
            <span class="ss-obs-text">
              <template v-if="obsScenes">
                候场: {{ obsScenes.countdown_scene || '未标' }} · 正式:
                {{ obsScenes.live_scene || '未标' }} · 维护:
                {{ obsScenes.maintenance_scene || '未标' }}
              </template>
              <template v-else>读取中...</template>
            </span>
            <el-button size="small" link type="primary" @click="obsMappingVisible = true">
              标注场景
            </el-button>
          </div>
          <p class="ss-section-hint">
            候场期间主播静默、不落库；倒计时结束自动切正式场景开播，也可在控制台加时或立即开播。
          </p>
        </template>
      </div>

      <ObsSceneMappingDialog v-model="obsMappingVisible" @saved="onObsScenesSaved" />

      <div class="ss-group">
        <div class="ss-group-title">流程单</div>
        <div class="ss-row">
          <el-select
            v-model="selectedRundownId"
            class="ss-rundown-select"
            aria-label="选择本次直播的流程单"
          >
            <el-option
              v-for="option in rundownOptions"
              :key="option.value"
              :label="option.label"
              :value="option.value"
            />
          </el-select>
        </div>
      </div>

      <!-- 提交结果：失败不清弹窗，可改单重试 -->
      <div v-if="report" class="ss-report" :class="{ 'is-clean': !hasFailures }">
        <template v-if="!hasFailures"> 场次已开启，组件已按清单对齐。 </template>
        <template v-else>
          <div class="ss-report-title">场次已开启，但部分组件未对齐：</div>
          <div
            v-for="item in failedItems"
            :key="`${item.group}/${item.name}`"
            class="ss-report-item"
          >
            {{ item.name }}（{{ actionLabel(item.action) }}失败）：{{ item.detail || '原因未知' }}
          </div>
          <div v-if="report.config_error" class="ss-report-item">
            启用名单写盘失败：{{ report.config_error }}
          </div>
          <div class="ss-report-hint">
            可修正后重新点「开播」重试；未对齐项也可稍后在组件页处理。
          </div>
        </template>
      </div>
      <div v-if="submitError" class="ss-submit-error">{{ submitError }}</div>
    </div>

    <template #footer>
      <div class="ss-footer">
        <span class="ss-footer-note">
          主播与语音合成等基础设施常驻运行，不在此清单内<span v-if="hasActiveSessionHint"
            >；已有进行中场次，开播将自动结束它</span
          >
        </span>
        <span class="ss-footer-actions">
          <el-button :disabled="submitting" @click="onVisibleChange(false)">取消</el-button>
          <el-button type="primary" :loading="submitting" @click="onSubmit">{{
            kind === 'live' && preliveEnabled && preliveAllowed
              ? '开始候场'
              : kind === 'live'
                ? '开播'
                : '开始彩排'
          }}</el-button>
        </span>
      </div>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
/**
 * 开播引导弹窗：声明场次类型（正式 / 彩排）、配置本次直播要开哪些内容（组件
 * 意图清单）+ 流程单选择，
 * 单请求完成开场次与组件对齐。清单数据与提交逻辑在 useStartStream；
 * 本组件只负责展示与交互编排。干净成功即关弹窗并上抛 opened（父级刷新
 * 侧栏、回实时视图）；部分失败保留弹窗展示回执，允许改单重试。
 */
import { computed, ref, watch } from 'vue';
import { ElMessage } from 'element-plus';
import ObsSceneMappingDialog from '@/components/live/ObsSceneMappingDialog.vue';
import { useStartStream } from '@/composables/live/useStartStream';
import type { ObsSceneState } from '@/types';

const props = defineProps<{
  /** 弹窗显隐（v-model） */
  modelValue: boolean;
  /** 打开时是否已有进行中场次（提示将自动结束） */
  activeSessionExists: boolean;
}>();

const emit = defineEmits<{
  'update:modelValue': [value: boolean];
  /** 干净成功（场次开启且组件全对齐）后上抛，父级刷新场次侧栏 */
  opened: [];
}>();

const stream = useStartStream();
const {
  loading,
  loadError,
  submitting,
  submitError,
  report,
  hasFailures,
  failedItems,
  kind,
  planGroups,
  companionNotes,
  rundowns,
  currentRundownId,
  selectedRundownId,
  danmaku,
  hasActiveSessionHint,
  ttsEnabled,
  ttsEngineReady,
  ttsNotice,
  ttsSaving,
  toggleTts,
  preliveAllowed,
  preliveEnabled,
  preliveDurationSec,
  preliveStreamUrl,
  preliveStreamUrlHint,
  obsScenes,
  startedPrelive,
  labelOf,
  DANMAKU_VARIANTS,
  DANMAKU_LABELS,
  isChecked,
  toggle,
} = stream;

const lastActiveHint = ref(props.activeSessionExists);
const obsMappingVisible = ref(false);

function onObsScenesSaved(next: ObsSceneState): void {
  obsScenes.value = next;
}

watch(
  () => props.modelValue,
  visible => {
    if (visible) {
      lastActiveHint.value = props.activeSessionExists;
      void stream.load(props.activeSessionExists);
    }
  },
);

function reload(): void {
  void stream.load(lastActiveHint.value);
}

/** 流程单选项：首位恒为「跟随当前」（不切换就不调 activate），其余为库内模板 */
const rundownOptions = computed(() => {
  const current = currentRundownId.value;
  const options: Array<{ value: string; label: string }> = [];
  const currentDef = rundowns.value.find(r => r.rundown_id === current);
  options.push({
    value: current,
    label: current ? `跟随当前：${currentDef?.title ?? current}` : '跟随当前（内置默认单）',
  });
  for (const definition of rundowns.value) {
    if (definition.rundown_id && definition.rundown_id !== current) {
      options.push({
        value: definition.rundown_id,
        label: `${definition.title}（${definition.segments.length} 环节）`,
      });
    }
  }
  return options;
});

function actionLabel(action: 'start' | 'stop' | 'skip'): string {
  if (action === 'start') return '启动';
  if (action === 'stop') return '关闭';
  return '处理';
}

function onVisibleChange(visible: boolean): void {
  if (submitting.value) return;
  emit('update:modelValue', visible);
}

function onToggleTts(enabled: boolean): void {
  void toggleTts(enabled);
}

async function onSubmit(): Promise<void> {
  const clean = await stream.submit();
  if (!clean) return;
  ElMessage.success(startedPrelive.value ? '候场已开始，倒计时结束后自动开播' : '场次已开启');
  emit('opened');
  emit('update:modelValue', false);
}
</script>

<style scoped>
.ss-body {
  min-height: 120px;
}

.ss-load-error {
  display: flex;
  align-items: center;
  gap: 12px;
  color: var(--color-danger);
}

.ss-field {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 16px;
}

.ss-title-hint {
  margin: 0 0 16px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.ss-section-title {
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.ss-section-hint {
  margin: 4px 0 8px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.ss-group {
  padding: 8px 0;
}

.ss-group + .ss-group {
  border-top: 1px solid var(--el-border-color-lighter);
}

.ss-group-title {
  margin-bottom: 4px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.ss-row {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 28px;
}

.ss-row .el-checkbox {
  margin-right: 0;
}

.ss-danmaku-row {
  padding: 2px 0 6px;
}

.ss-stop-hint {
  font-size: 12px;
  color: var(--color-warning);
}

.ss-companion-note {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.ss-run-dot {
  flex-shrink: 0;
  width: 7px;
  height: 7px;
  margin-left: auto;
  border-radius: 50%;
  background: var(--el-border-color);
}

.ss-run-dot.is-on {
  background: var(--color-success);
}

.ss-rundown-select {
  width: 100%;
}

.ss-report {
  margin-top: 12px;
  padding: 10px 12px;
  font-size: 13px;
  border-radius: 6px;
  background: var(--color-success-bg);
  color: var(--color-success);
}

.ss-report.is-clean {
  color: var(--color-success);
}

.ss-report:not(.is-clean) {
  background: var(--color-danger-bg);
  color: var(--color-danger);
}

.ss-report-title {
  font-weight: 600;
}

.ss-report-item {
  margin-top: 4px;
}

.ss-report-hint {
  margin-top: 6px;
  color: var(--el-text-color-secondary);
}

.ss-tts-notice {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--color-warning);
}

.ss-obs-summary {
  justify-content: flex-start;
}

.ss-obs-text {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ss-submit-error {
  margin-top: 8px;
  font-size: 13px;
  color: var(--color-danger);
}

.ss-footer {
  display: flex;
  gap: 12px;
  align-items: center;
  justify-content: space-between;
}

.ss-footer-note {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.ss-footer-actions {
  display: flex;
  flex-shrink: 0;
  gap: 8px;
}
</style>
