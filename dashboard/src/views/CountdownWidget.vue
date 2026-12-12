<template>
  <PopCountdownSticker
    :visible="visible"
    :style-key="activeStyle"
    :theme-key="activeTheme"
    :align="query.align"
    :scale="query.scale"
    :remaining-seconds="remainingSeconds"
    :progress-percent="progressPercent"
    :maintenance="isMaintenance"
    :title-label="effectiveTitleLabel"
    :done-label="effectiveDoneLabel"
    :maintenance-label="maintenanceLabel"
    :mascot-src="query.mascot"
    :mascot-pos="query.mascotPos"
    :font-size="fontSize"
    :font-color="fontColor"
    :preview="preview"
    :preview-bg="query.previewBg"
  />
</template>

<script setup lang="ts">
/**
 * 开播倒计时 / 维护提示嵌入页（透明，供 OBS 浏览器源叠加在自定义背景上）。
 *
 * 支持三种工作模式：
 * 1. Amaidesu 实时联动（默认）：经 /ws/widget/countdown 跟随候场与维护状态，空闲自动隐藏；
 * 2. 独立定时（URL 带 ?minutes= / ?seconds= / ?to=）：不依赖后端 WS，本地独立倒计时；
 * 3. 管理页预览（?preview=1）：未候场时自动演练动态倒计时，并支持 demo=maintenance/done。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue';

import PopCountdownSticker from '@/components/widget/PopCountdownSticker.vue';
import {
  COUNTDOWN_STYLES,
  COUNTDOWN_THEMES,
  parseCountdownQuery,
  parseStandaloneDurationMs,
  type CountdownStyleKey,
  type CountdownThemeKey,
} from '@/components/widget/countdownPresets';
import { useRawWebSocket } from '@/composables/useRawWebSocket';
import { isPreviewMode } from '@/composables/useWidgetCatalog';

interface CountdownState {
  active?: boolean;
  maintenance?: boolean;
  ends_at_ms?: number;
  remaining_ms?: number;
  duration_ms?: number;
  server_now_ms?: number;
  font_size?: number;
  font_color?: string;
  sub_label?: string;
  maintenance_label?: string;
}

const preview = isPreviewMode();
const query = parseCountdownQuery(window.location.search);

const activeStyle = ref<CountdownStyleKey>(query.style);
const activeTheme = ref<CountdownThemeKey>(query.theme);

// 服务端 WS 实时状态
const wsActive = ref(false);
const wsMaintenance = ref(false);
const wsDeadlineLocalMs = ref(0);
const wsDurationMs = ref(300_000);
const fontColor = ref('#ffffff');
const fontSize = ref(84);
const serverSubLabel = ref('');
const maintenanceLabel = ref('技术调整中');

// 独立定时 / 预览演练本地状态
const standaloneInitialMs = parseStandaloneDurationMs(query);
const standaloneBaselineMs = ref(Math.max(1000, standaloneInitialMs));
const standaloneDeadlineMs = ref(Date.now() + standaloneInitialMs);
const pausedRemainingMs = ref<number | null>(null);
const nowTick = ref(Date.now());

// 仅在非独立定时模式下连接 /ws/widget/countdown，避免离线单跑时产生无意义重连日志
const shouldConnectWs = !query.hasStandaloneTimer && (query.demo === 'auto' || !preview);

useRawWebSocket('/ws/widget/countdown', {
  enabled: shouldConnectWs,
  onMessage: event => {
    try {
      const data = JSON.parse(event.data) as { type?: string; state?: CountdownState };
      if (data.type !== 'state' || !data.state) return;
      const state = data.state;
      wsActive.value = state.active === true;
      wsMaintenance.value = state.maintenance === true;
      if (typeof state.font_color === 'string' && state.font_color) {
        fontColor.value = state.font_color;
      }
      if (typeof state.font_size === 'number' && state.font_size > 0) {
        fontSize.value = state.font_size;
      }
      if (typeof state.sub_label === 'string') {
        serverSubLabel.value = state.sub_label;
      }
      if (typeof state.maintenance_label === 'string' && state.maintenance_label.trim()) {
        maintenanceLabel.value = state.maintenance_label.trim();
      }

      const ends = Number(state.ends_at_ms ?? 0);
      const serverNow = Number(state.server_now_ms ?? Date.now());
      const duration = Number(state.duration_ms ?? 0);
      const remaining = ends > 0 ? Math.max(0, ends - serverNow) : 0;
      wsDurationMs.value = Math.max(duration, remaining, 1000);
      // 用服务器时刻对齐本地时钟偏差，避免电脑时钟略慢/略快导致倒数错位
      wsDeadlineLocalMs.value = ends > 0 ? Date.now() + (ends - serverNow) : 0;
    } catch (e) {
      console.error('解析倒计时状态失败:', e);
    }
  },
});

let timer: ReturnType<typeof setInterval> | null = null;

function handleKeydown(event: KeyboardEvent): void {
  if (event.key === 's' || event.key === 'S') {
    const idx = COUNTDOWN_STYLES.findIndex(item => item.key === activeStyle.value);
    activeStyle.value = COUNTDOWN_STYLES[(idx + 1) % COUNTDOWN_STYLES.length]!.key;
    return;
  }
  if (event.key === 't' || event.key === 'T') {
    const idx = COUNTDOWN_THEMES.findIndex(item => item.key === activeTheme.value);
    activeTheme.value = COUNTDOWN_THEMES[(idx + 1) % COUNTDOWN_THEMES.length]!.key;
    return;
  }
  if (!usingLocalClock.value) return;
  if (event.code === 'Space') {
    event.preventDefault();
    if (pausedRemainingMs.value === null) {
      pausedRemainingMs.value = Math.max(0, standaloneDeadlineMs.value - Date.now());
    } else {
      standaloneDeadlineMs.value = Date.now() + pausedRemainingMs.value;
      pausedRemainingMs.value = null;
    }
    nowTick.value = Date.now();
  } else if (event.key === 'r' || event.key === 'R') {
    pausedRemainingMs.value = null;
    standaloneBaselineMs.value = Math.max(1000, standaloneInitialMs);
    standaloneDeadlineMs.value = Date.now() + standaloneInitialMs;
    nowTick.value = Date.now();
  } else if (event.key === '+' || event.key === '=') {
    if (pausedRemainingMs.value !== null) {
      pausedRemainingMs.value += 60_000;
      standaloneBaselineMs.value = Math.max(standaloneBaselineMs.value, pausedRemainingMs.value);
    } else {
      standaloneDeadlineMs.value = Math.max(Date.now(), standaloneDeadlineMs.value) + 60_000;
      standaloneBaselineMs.value = Math.max(
        standaloneBaselineMs.value,
        standaloneDeadlineMs.value - Date.now(),
      );
    }
    nowTick.value = Date.now();
  } else if (event.key === '-') {
    if (pausedRemainingMs.value !== null) {
      pausedRemainingMs.value = Math.max(0, pausedRemainingMs.value - 60_000);
    } else {
      standaloneDeadlineMs.value = Math.max(Date.now(), standaloneDeadlineMs.value - 60_000);
    }
    nowTick.value = Date.now();
  }
}

onMounted(() => {
  timer = setInterval(() => {
    nowTick.value = Date.now();
  }, 150);
  window.addEventListener('keydown', handleKeydown);
});

onUnmounted(() => {
  if (timer !== null) clearInterval(timer);
  window.removeEventListener('keydown', handleKeydown);
});

/** 是否走本地时钟（独立定时模式，或预览模式下当前未候场 / 指定了演示态） */
const usingLocalClock = computed(() => {
  if (query.hasStandaloneTimer) return true;
  if (!preview) return false;
  if (query.demo !== 'auto') return true;
  return !wsActive.value && !wsMaintenance.value;
});

const isMaintenance = computed(() => {
  if (preview && query.demo === 'maintenance') return true;
  if (preview && (query.demo === 'countdown' || query.demo === 'done')) return false;
  if (query.hasStandaloneTimer) return false;
  return wsMaintenance.value;
});

const remainingMs = computed(() => {
  if (preview && query.demo === 'done') return 0;
  if (usingLocalClock.value) {
    if (pausedRemainingMs.value !== null) return pausedRemainingMs.value;
    return Math.max(0, standaloneDeadlineMs.value - nowTick.value);
  }
  return wsDeadlineLocalMs.value > 0 ? Math.max(0, wsDeadlineLocalMs.value - nowTick.value) : 0;
});

const remainingSeconds = computed(() => Math.ceil(remainingMs.value / 1000));

const progressPercent = computed(() => {
  if (preview && query.demo === 'done') return 100;
  const baseline = usingLocalClock.value ? standaloneBaselineMs.value : wsDurationMs.value;
  if (baseline <= 0) return 100;
  const ratio = 1 - remainingMs.value / baseline;
  return Math.round(Math.max(0, Math.min(1, ratio)) * 100);
});

const visible = computed(() => {
  if (preview) return true;
  if (query.hasStandaloneTimer) {
    if (query.hideOnDone && remainingSeconds.value <= 0) return false;
    return true;
  }
  return wsActive.value || wsMaintenance.value;
});

const effectiveTitleLabel = computed(() => {
  if (query.hasCustomText && query.text) return query.text;
  if (!usingLocalClock.value && serverSubLabel.value.trim()) return serverSubLabel.value.trim();
  if (query.style === 'minimal' && serverSubLabel.value.trim()) return serverSubLabel.value.trim();
  return 'STARTING SOON';
});

const effectiveDoneLabel = computed(() => query.done || 'LIVE NOW!');
</script>

<style>
html,
body,
#app {
  background: transparent !important;
}
</style>
