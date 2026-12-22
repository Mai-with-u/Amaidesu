<template>
  <div class="intervention-bar">
    <div class="intervention-shell" :class="{ 'is-sending': sending }">
      <el-input
        ref="inputRef"
        v-model="text"
        type="textarea"
        :rows="1"
        :autosize="{ minRows: 1, maxRows: 5 }"
        resize="none"
        class="intervention-main"
        :disabled="sending"
        :placeholder="modeDef.placeholder"
        @keydown="onKeydown"
      />
      <div class="intervention-toolbar">
        <el-select
          :model-value="mode"
          size="small"
          class="intervention-mode"
          popper-class="intervention-mode-popper"
          :disabled="sending"
          :title="modeDef.desc"
          @update:model-value="setMode"
        >
          <el-option v-for="m in modes" :key="m.key" :label="m.label" :value="m.key">
            <div class="intervention-option">
              <span class="intervention-option-label">{{ m.label }}</span>
              <span class="intervention-option-desc">{{ m.desc }}</span>
            </div>
          </el-option>
        </el-select>
        <!-- 页面自有工具项：观众昵称 / 在途状态等，键盘行为与主输入一致 -->
        <slot name="toolbar" :on-keydown="onKeydown" />
        <span class="intervention-kbd mono" title="在输入框内按 Tab 切换模式，↑↓ 回溯发送历史">
          Tab 切模式 · ↑↓ 历史
        </span>
        <el-button
          class="intervention-send"
          type="primary"
          circle
          :loading="sending"
          @click="emitSend"
        >
          <el-icon v-if="!sending"><Promotion /></el-icon>
        </el-button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
/**
 * 干预输入条（code agent 风格）：圆角卡片容器内嵌无边框输入 + 模式下拉 +
 * 圆形发送钮。Tab/Shift+Tab 循环切模式、Enter 发送、↑↓ 回溯发送历史
 * （Terminal 习惯），发送成功才入历史（失败原样留在框里改了重发）。
 *
 * 模式与传输归页面（本组件只管输入交互）：页面监听 send 事件按当前
 * 模式调各自 API；toolbar 具名插槽承载页面自有工具项（如观众昵称、
 * 在途状态），并回传 onKeydown 保持键盘行为一致。
 */
import { computed, nextTick, ref, watch } from 'vue';
import { Promotion } from '@element-plus/icons-vue';

export interface InterventionSendMode {
  key: string;
  label: string;
  /** 模式说明：下拉选项与输入条 title 共用 */
  desc: string;
  placeholder: string;
}

const props = defineProps<{
  modes: InterventionSendMode[];
  /** 默认选中的模式 key（缺省取 modes 首项） */
  defaultMode?: string;
  /** 发送中状态（由页面按在途请求置位） */
  sending?: boolean;
}>();

const emit = defineEmits<{
  send: [modeKey: string, text: string];
  /** 模式切换通知：页面据此切换工具项显隐（如观众昵称仅弹幕模式） */
  modeChange: [modeKey: string];
}>();

const mode = ref<string>(props.defaultMode ?? props.modes[0]?.key ?? '');
function setMode(key: string): void {
  if (key === mode.value) return;
  mode.value = key;
  emit('modeChange', key);
}
// 模式集合变化后当前模式不在集合中（页面按直播状态收窄可用模式）时回落到
// 默认项，并回执 modeChange 让页面侧模式状态同步——本组件的 mode 是显示
// 与发送的唯一出口，不回落会出现下拉显示裸 key、按已收起模式发送的错态
watch(
  () => props.modes,
  modes => {
    if (modes.some(m => m.key === mode.value)) return;
    const fallback = props.defaultMode ?? modes[0]?.key ?? '';
    if (fallback) setMode(fallback);
  },
);
const modeDef = computed<InterventionSendMode>(
  () => props.modes.find(m => m.key === mode.value) ?? props.modes[0],
);
const text = ref('');
const inputRef = ref<{ focus: (options?: { preventScroll?: boolean }) => void } | null>(null);

// 发送历史（跨模式共享，去重保尾，上限 50 条）；↑ 进入历史前暂存草稿，
// ↓ 翻到尽头自动还原草稿
const history = ref<string[]>([]);
const historyIdx = ref<number | null>(null);
let draft = '';

function cycleMode(step: number): void {
  const idx = props.modes.findIndex(m => m.key === mode.value);
  const next = (idx + step + props.modes.length) % props.modes.length;
  setMode(props.modes[next].key);
}

function historyNav(step: number): void {
  const list = history.value;
  if (list.length === 0) return;
  if (historyIdx.value === null) {
    if (step > 0) return;
    draft = text.value;
    historyIdx.value = list.length - 1;
  } else {
    const next = historyIdx.value + step;
    if (next < 0) return;
    if (next >= list.length) {
      historyIdx.value = null;
      text.value = draft;
      return;
    }
    historyIdx.value = next;
  }
  text.value = list[historyIdx.value];
}

function onKeydown(event: Event | KeyboardEvent): void {
  // 挂载源只产生键盘事件；签名按 el-input keydown 回调的联合形态放宽，体内按键盘事件收窄
  const keyEvent = event as KeyboardEvent;
  if (keyEvent.isComposing) return; // IME 组字中不劫持按键
  if (keyEvent.key === 'Tab') {
    event.preventDefault();
    cycleMode(keyEvent.shiftKey ? -1 : 1);
  } else if (keyEvent.key === 'Enter' && !keyEvent.shiftKey) {
    event.preventDefault();
    emitSend();
  } else if (keyEvent.key === 'ArrowUp') {
    event.preventDefault();
    historyNav(-1);
  } else if (keyEvent.key === 'ArrowDown') {
    event.preventDefault();
    historyNav(1);
  }
}

function emitSend(): void {
  emit('send', mode.value, text.value.trim());
}

/** 发送成功收场：文本入历史（去重保尾）+ 清空输入 + 拉回焦点。
 *  失败时页面不调它——输入框里的文字原样保留改了重发。 */
async function settle(): Promise<void> {
  const value = text.value.trim();
  if (value && history.value[history.value.length - 1] !== value) {
    history.value.push(value);
    if (history.value.length > 50) history.value.shift();
  }
  historyIdx.value = null;
  text.value = '';
  // sending 翻转让输入框经历 disabled 往返而失焦——连发/接着切模式都依赖焦点在此
  await nextTick(() => inputRef.value?.focus());
}

defineExpose({ focus: () => inputRef.value?.focus(), settle });
</script>

<style scoped>
/* 视觉规格沿用直播控制台输入条原样式（2026-09-26 抽组件时整体搬入）：
   圆角容器内嵌无边框输入，模式选择器是无边框透明 chip（蓝色加粗标签），
   聚焦描边亮起 + 光晕；下拉选项"标题+说明"两行不裁切 */
.intervention-shell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 8px 10px 6px;
  border-radius: 12px;
  border: 1px solid var(--border-color-light);
  background: var(--bg-hover);
  transition:
    border-color var(--transition-fast),
    box-shadow var(--transition-fast);
}

.intervention-shell:focus-within {
  border-color: var(--color-primary);
  box-shadow: 0 0 0 3px rgba(64, 158, 255, 0.12);
}

.intervention-shell.is-sending {
  opacity: 0.75;
}

/* 内嵌 textarea：去壳自带边框，与容器融为一体 */
.intervention-main :deep(.el-textarea__inner) {
  border: none;
  box-shadow: none;
  background: transparent;
  padding: 2px 4px;
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-primary);
}

.intervention-main :deep(.el-textarea__inner)::placeholder {
  color: var(--text-placeholder);
}

.intervention-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 26px;
}

/* 模式 chip：无边框透明 select，标签即按钮 */
.intervention-mode {
  width: auto;
  min-width: 96px;
  flex-shrink: 0;
}

.intervention-mode :deep(.el-select__wrapper) {
  box-shadow: none;
  background: transparent;
  min-height: 24px;
  padding: 2px 4px;
  gap: 2px;
}

.intervention-mode :deep(.el-select__wrapper:hover) {
  background: var(--bg-active);
  border-radius: var(--radius-sm);
}

.intervention-mode :deep(.el-select__placeholder) {
  font-size: 12px;
  font-weight: 600;
  color: var(--color-primary);
}

.intervention-option {
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding: 2px 0;
  line-height: 1.4;
}

.intervention-option-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}

.intervention-option-desc {
  font-size: 11px;
  color: var(--text-secondary);
  white-space: normal;
}

.intervention-kbd {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 11px;
  color: var(--text-placeholder);
  cursor: default;
}

.intervention-send {
  flex-shrink: 0;
  width: 28px;
  height: 28px;
}
</style>

<style>
/* 模式下拉的 popper 挂在 body 下，scoped 样式够不着——
   全局收窄宽度并放开选项的两行排版（标题+说明不裁切） */
.intervention-mode-popper {
  max-width: 460px;
}

.intervention-mode-popper .el-select-dropdown__item {
  height: auto;
  padding-top: 6px;
  padding-bottom: 6px;
  white-space: normal;
}
</style>
