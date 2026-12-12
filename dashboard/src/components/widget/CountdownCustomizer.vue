<template>
  <div class="countdown-customizer">
    <div class="section-block">
      <div class="section-head">
        <span class="section-title">外观样式</span>
        <button type="button" class="reset-link" @click="resetAll">恢复默认</button>
      </div>
      <div class="chip-grid">
        <button
          v-for="item in COUNTDOWN_STYLES"
          :key="item.key"
          type="button"
          class="option-chip"
          :class="{ active: modelValue.style === item.key }"
          :title="item.description"
          @click="update({ style: item.key })"
        >
          <span class="chip-label">{{ item.label }}</span>
        </button>
      </div>
    </div>

    <div class="section-block">
      <div class="section-head">
        <span class="section-title">配色主题</span>
        <span v-if="modelValue.style === 'minimal'" class="section-note">
          极简纯字使用下方字号与文字颜色配置
        </span>
      </div>
      <div class="chip-grid" :class="{ disabled: modelValue.style === 'minimal' }">
        <button
          v-for="item in COUNTDOWN_THEMES"
          :key="item.key"
          type="button"
          class="option-chip"
          :class="{ active: modelValue.theme === item.key }"
          :disabled="modelValue.style === 'minimal'"
          @click="update({ theme: item.key })"
        >
          <span class="theme-swatch" :style="{ backgroundColor: item.swatch }" />
          <span class="chip-label">{{ item.label }}</span>
        </button>
      </div>
    </div>

    <div class="params-grid">
      <label class="param-item">
        <span class="param-label">自定义文案（text）</span>
        <ElInput
          size="small"
          clearable
          placeholder="留空默认 STARTING SOON 或跟随候场标签"
          :model-value="modelValue.text"
          @update:model-value="v => update({ text: String(v ?? '') })"
        />
      </label>

      <label class="param-item">
        <span class="param-label">归零文案（done）</span>
        <ElInput
          size="small"
          clearable
          placeholder="默认 LIVE NOW!"
          :model-value="modelValue.done"
          @update:model-value="v => update({ done: String(v ?? '') })"
        />
      </label>

      <label class="param-item">
        <span class="param-label">画面停靠位置（align）</span>
        <ElSelect
          size="small"
          :model-value="modelValue.align"
          @update:model-value="v => update({ align: v as CountdownAlignKey })"
        >
          <ElOption
            v-for="opt in COUNTDOWN_ALIGNS"
            :key="opt.key"
            :label="opt.label"
            :value="opt.key"
          />
        </ElSelect>
      </label>

      <label class="param-item">
        <span class="param-label">缩放倍率（scale）</span>
        <ElInputNumber
          size="small"
          :min="0.4"
          :max="2.5"
          :step="0.05"
          :precision="2"
          :model-value="modelValue.scale"
          @update:model-value="v => update({ scale: typeof v === 'number' ? v : 1 })"
        />
      </label>

      <label class="param-item">
        <span class="param-label">独立定时分钟（留空跟随开播候场）</span>
        <ElInputNumber
          size="small"
          :min="0"
          :max="720"
          :step="1"
          placeholder="跟随候场"
          :model-value="modelValue.minutes ?? undefined"
          @update:model-value="
            v => update({ minutes: typeof v === 'number' && Number.isFinite(v) ? v : null })
          "
        />
      </label>

      <label class="param-item">
        <span class="param-label">顶角吉祥物图片（mascot，留空隐藏）</span>
        <div class="mascot-row">
          <ElInput
            size="small"
            clearable
            placeholder="例如 /icon.png 或图片链接"
            :model-value="modelValue.mascot"
            @update:model-value="v => update({ mascot: String(v ?? '') })"
          />
          <ElSelect
            size="small"
            class="mascot-pos-select"
            :model-value="modelValue.mascotPos"
            @update:model-value="v => update({ mascotPos: v as CountdownMascotPos })"
          >
            <ElOption label="左上" value="tl" />
            <ElOption label="右上" value="tr" />
          </ElSelect>
        </div>
      </label>
    </div>

    <div class="preview-toolbar">
      <div class="toolbar-group">
        <span class="toolbar-label">预览模拟背景（仅预览生效）</span>
        <div class="toolbar-buttons">
          <button
            v-for="bg in PREVIEW_BGS"
            :key="bg.key"
            type="button"
            class="mini-btn"
            :class="{ active: previewBg === bg.key }"
            @click="emit('update:previewBg', bg.key)"
          >
            {{ bg.label }}
          </button>
        </div>
      </div>

      <div class="toolbar-group">
        <span class="toolbar-label">预览演示状态</span>
        <div class="toolbar-buttons">
          <button
            v-for="mode in DEMO_MODES"
            :key="mode.key"
            type="button"
            class="mini-btn"
            :class="{ active: demoMode === mode.key }"
            @click="emit('update:demoMode', mode.key)"
          >
            {{ mode.label }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
/**
 * 开播倒计时小部件的外观与网址参数定制器。
 *
 * 所有选项即时拼入上方嵌入网址（无需重启服务），方便直接复制到 OBS，
 * 并通过独立的 previewBg / demoMode 控制下方预览框显示效果。
 */
import { ElInput, ElInputNumber, ElOption, ElSelect } from 'element-plus';

import {
  COUNTDOWN_ALIGNS,
  COUNTDOWN_STYLES,
  COUNTDOWN_THEMES,
  defaultCountdownDisplayOptions,
  type CountdownAlignKey,
  type CountdownDemoMode,
  type CountdownDisplayOptions,
  type CountdownMascotPos,
  type CountdownPreviewBg,
} from './countdownPresets';

const PREVIEW_BGS: readonly { key: CountdownPreviewBg; label: string }[] = [
  { key: 'checker', label: '深色透明格' },
  { key: 'vibrant', label: '花哨彩底' },
  { key: 'light', label: '浅色底' },
  { key: 'transparent', label: '无底色' },
];

const DEMO_MODES: readonly { key: CountdownDemoMode; label: string }[] = [
  { key: 'auto', label: '倒计时' },
  { key: 'maintenance', label: '维护中' },
  { key: 'done', label: '归零欢庆' },
];

const props = defineProps<{
  modelValue: CountdownDisplayOptions;
  previewBg: CountdownPreviewBg;
  demoMode: CountdownDemoMode;
}>();

const emit = defineEmits<{
  'update:modelValue': [value: CountdownDisplayOptions];
  'update:previewBg': [value: CountdownPreviewBg];
  'update:demoMode': [value: CountdownDemoMode];
}>();

function update(patch: Partial<CountdownDisplayOptions>): void {
  emit('update:modelValue', { ...props.modelValue, ...patch });
}

function resetAll(): void {
  emit('update:modelValue', defaultCountdownDisplayOptions());
  emit('update:previewBg', 'checker');
  emit('update:demoMode', 'auto');
}
</script>

<style scoped>
.countdown-customizer {
  display: flex;
  flex-direction: column;
  gap: 14px;
  max-width: 780px;
  padding: 14px 16px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-color-light);
  background-color: var(--bg-card);
}

.section-block {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.section-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.section-note {
  font-size: 12px;
  color: var(--text-placeholder);
}

.reset-link {
  border: none;
  background: transparent;
  padding: 0;
  font-size: 12px;
  color: var(--color-primary);
  cursor: pointer;
}

.reset-link:hover {
  text-decoration: underline;
}

.chip-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}

.chip-grid.disabled {
  opacity: 0.5;
}

.option-chip {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 7px 10px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-color-light);
  background-color: var(--bg-hover);
  color: var(--text-regular);
  font-size: 12.5px;
  cursor: pointer;
  text-align: left;
  transition:
    border-color var(--transition-fast),
    background-color var(--transition-fast),
    color var(--transition-fast);
}

.option-chip:hover:not(:disabled) {
  color: var(--text-primary);
  border-color: var(--color-primary);
}

.option-chip.active {
  border-color: var(--color-primary);
  background-color: var(--color-primary-bg);
  color: var(--color-primary);
  font-weight: 600;
}

.option-chip:disabled {
  cursor: not-allowed;
}

.theme-swatch {
  width: 12px;
  height: 12px;
  border-radius: 50%;
  flex-shrink: 0;
  border: 1.5px solid rgba(255, 255, 255, 0.85);
  box-shadow: 0 0 0 1px rgba(0, 0, 0, 0.18);
}

.chip-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.params-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px 14px;
}

.param-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.param-label {
  font-size: 12px;
  color: var(--text-regular);
}

.mascot-row {
  display: flex;
  gap: 6px;
}

.mascot-pos-select {
  width: 78px;
  flex-shrink: 0;
}

.preview-toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 12px 20px;
  padding-top: 10px;
  border-top: 1px dashed var(--border-color-light);
}

.toolbar-group {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.toolbar-label {
  font-size: 12px;
  color: var(--text-placeholder);
}

.toolbar-buttons {
  display: inline-flex;
  gap: 6px;
}

.mini-btn {
  padding: 3px 9px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-color-light);
  background: transparent;
  color: var(--text-regular);
  font-size: 12px;
  cursor: pointer;
}

.mini-btn:hover {
  background-color: var(--bg-hover);
  color: var(--text-primary);
}

.mini-btn.active {
  border-color: var(--color-primary);
  background-color: var(--color-primary-bg);
  color: var(--color-primary);
  font-weight: 600;
}
</style>
