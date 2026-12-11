<template>
  <div class="countdown-widget">
    <div v-if="!active && !maintenance" class="idle" :class="{ preview }">
      {{ preview ? '候场未开始（预览占位）' : '' }}
    </div>
    <div v-else class="stack">
      <div class="label" :style="labelStyle">
        {{ maintenance ? maintenanceLabel : subLabel }}
      </div>
      <div v-if="!maintenance" class="time" :style="timeStyle">{{ display }}</div>
    </div>
  </div>
</template>

<script setup lang="ts">
/**
 * 开播倒计时 / 维护提示嵌入页（透明，供 OBS 浏览器源叠加在自定义背景上）。
 *
 * 服务端只在候场/维护状态变化时推一份快照（含服务器时刻与剩余时长），
 * 页面按本地时钟插值倒数；状态里带样式配置，嵌入页无需再读配置接口。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { useRawWebSocket } from '@/composables/useRawWebSocket';
import { isPreviewMode } from '@/composables/useWidgetCatalog';

interface CountdownState {
  active?: boolean;
  maintenance?: boolean;
  ends_at_ms?: number;
  remaining_ms?: number;
  server_now_ms?: number;
  font_size?: number;
  font_color?: string;
  sub_label?: string;
  maintenance_label?: string;
}

const preview = isPreviewMode();

const active = ref(false);
const maintenance = ref(false);
const deadlineLocalMs = ref(0);
const fontColor = ref('#ffffff');
const fontSize = ref(84);
const subLabel = ref('距开播');
const maintenanceLabel = ref('技术调整中');
const nowTick = ref(Date.now());

let timer: ReturnType<typeof setInterval> | null = null;
onMounted(() => {
  timer = setInterval(() => {
    nowTick.value = Date.now();
  }, 250);
});
onUnmounted(() => {
  if (timer !== null) clearInterval(timer);
});

useRawWebSocket('/ws/widget/countdown', {
  onMessage: event => {
    try {
      const data = JSON.parse(event.data) as { type?: string; state?: CountdownState };
      if (data.type !== 'state' || !data.state) return;
      const state = data.state;
      active.value = state.active === true;
      maintenance.value = state.maintenance === true;
      if (typeof state.font_color === 'string' && state.font_color)
        fontColor.value = state.font_color;
      if (typeof state.font_size === 'number' && state.font_size > 0)
        fontSize.value = state.font_size;
      if (typeof state.sub_label === 'string') subLabel.value = state.sub_label;
      if (typeof state.maintenance_label === 'string')
        maintenanceLabel.value = state.maintenance_label;

      const ends = Number(state.ends_at_ms ?? 0);
      const serverNow = Number(state.server_now_ms ?? Date.now());
      // 用服务器时刻对齐本地时钟偏差，避免电脑时钟略慢/略快导致倒数错位
      deadlineLocalMs.value = ends > 0 ? Date.now() + (ends - serverNow) : 0;
    } catch (e) {
      console.error('解析倒计时状态失败:', e);
    }
  },
});

const remainingMs = computed(() =>
  deadlineLocalMs.value > 0 ? Math.max(0, deadlineLocalMs.value - nowTick.value) : 0,
);

function formatRemaining(ms: number): string {
  const total = Math.ceil(ms / 1000);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;
  const pad = (n: number) => String(n).padStart(2, '0');
  return hours > 0
    ? `${pad(hours)}:${pad(minutes)}:${pad(seconds)}`
    : `${pad(minutes)}:${pad(seconds)}`;
}

const display = computed(() => formatRemaining(remainingMs.value));
const timeStyle = computed(() => ({
  color: fontColor.value,
  fontSize: `${fontSize.value}px`,
  textShadow: '0 2px 12px rgba(0, 0, 0, 0.75)',
  fontVariantNumeric: 'tabular-nums',
}));
const labelStyle = computed(() => ({
  color: fontColor.value,
  fontSize: `${Math.max(18, Math.round(fontSize.value * 0.4))}px`,
  textShadow: '0 2px 10px rgba(0, 0, 0, 0.75)',
}));
</script>

<style>
html,
body,
#app {
  background: transparent !important;
}
</style>

<style scoped>
.countdown-widget {
  width: 100%;
  height: 100vh;
  background: transparent !important;
  display: flex;
  align-items: center;
  justify-content: center;
  box-sizing: border-box;
  font-family: 'PingFang SC', 'Microsoft YaHei', 'Noto Sans CJK SC', sans-serif;
}

.stack {
  text-align: center;
  line-height: 1.1;
}

.label {
  margin-bottom: 8px;
  opacity: 0.9;
}

.time {
  font-weight: 700;
  letter-spacing: 0.04em;
}

.idle {
  color: rgba(255, 255, 255, 0.45);
  font-size: 20px;
}

.idle.preview {
  color: rgba(255, 255, 255, 0.55);
}
</style>
