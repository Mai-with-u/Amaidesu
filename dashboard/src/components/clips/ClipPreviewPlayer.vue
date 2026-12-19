<script setup lang="ts">
/**
 * 切片预览播放器：视频元素与播放交互的收拢。
 *
 * - 换源重建、起播定位（seekS）、自动停点（durationS）、播放位置回报（经
 *   wallStartMs 映射回墙钟，段级现转/产物同样有效）都在这里。
 * - 播放快捷键对齐剪辑软件通行按键：空格播放/暂停，←/→ 逐帧步进（Shift 五帧）；
 *   K 暂停、L 正向播放，连按 L 加速（乘在常规倍速上，封顶 8 倍）；[/] 倍速降/升档；
 *   循环只留按钮；I 设入点、O 设出点（无选中段时 I/O 改为新建段，建段语义在页面侧）。
 *   输入框聚焦时不劫持按键。
 * - 转换等待显示已等秒数（每秒跳动），替代黑箱转圈。
 */
import { computed, onActivated, onBeforeUnmount, onDeactivated, onMounted, ref, watch } from 'vue';
import { formatRelClock } from '@/utils/clipsTime';
import { isEditableTarget } from '@/utils/keyboardTarget';
import {
  advanceShuttle,
  initialShuttleState,
  resolvePlayerShortcut,
  type ShuttleState,
} from '@/utils/playerShortcuts';
import type { ClipPreviewState } from '@/types/clips';

const props = defineProps<{
  preview: ClipPreviewState | null;
  previewConverting: boolean;
  /** 预览打开时可标记入出点（无选中段时 I/O 改为新建段，语义在页面侧） */
  canMark: boolean;
  /** 场次起点（位置读数用相对时刻） */
  sessionStartMs: number;
  /** 循环区间（墙钟毫秒）：通常 = 选中段的起止，微调切点时反复看这两点之间 */
  loopWallRange: { startMs: number; endMs: number } | null;
  /** 加载完成后不自动开播、停在起播位置（拖动浏览结束的开窗用，松手保持暂停） */
  pauseOnLoad?: boolean;
}>();

const emit = defineEmits<{
  (e: 'playhead', wallMs: number): void;
  (e: 'ready'): void;
  (e: 'close'): void;
  (e: 'mark-start', wallMs: number): void;
  (e: 'mark-end', wallMs: number): void;
}>();

/** 倍速档位（升序）；核对长段 2x 起步够用，微看细节回 0.5x */
const RATES = [0.5, 1, 1.5, 2, 3, 4] as const;
/** 逐帧步进一步 = 1/60 秒（素材库录像均为 60 帧/秒，浏览器无逐帧 API） */
const FRAME_STEP_S = 1 / 60;

// 播放器重建序号：换源才换 key 重建 <video>；同源（同 src）保持复用，播放
// 位置由 watch 直接改 currentTime——同源时 loadedmetadata 不会再触发，重建
// 反而让画面闪一下且重新拉流
const playerSeq = ref(0);
const videoEl = ref<HTMLVideoElement | null>(null);
/** 当前播放位置（墙钟毫秒）；读数与标记取位用 */
const posWallMs = ref<number | null>(null);
/** 倍速档位下标；换源重建后由 onLoadedMetadata 重新应用，核对连续过段保持速率 */
const rateIndex = ref(RATES.indexOf(1));
/** 循环开关：开时越过循环区间终点即回到起点继续 */
const loopEnabled = ref(false);
/** K/L 播放控制状态（状态机本体在 utils/playerShortcuts） */
const shuttle = ref<ShuttleState>(initialShuttleState());
/** 转换已等待秒数（每秒跳动，给"还在工作"的信号） */
const convertingElapsedS = ref(0);
let elapsedTimer: ReturnType<typeof setInterval> | null = null;

/** 循环区间换算为视频内时间（预览未开或换算基准缺失时不可用） */
const loopRangeS = computed<{ startS: number; endS: number } | null>(() => {
  const range = props.loopWallRange;
  const current = props.preview;
  if (!range || !current) return null;
  return {
    startS: Math.max(0, (range.startMs - current.wallStartMs) / 1000),
    endS: (range.endMs - current.wallStartMs) / 1000,
  };
});

watch(
  () => props.preview,
  (p, old) => {
    if (!p) {
      posWallMs.value = null;
      return;
    }
    if (old && p.src === old.src) {
      const player = videoEl.value;
      if (player && player.readyState >= 1) {
        player.currentTime = p.seekS;
        if (props.pauseOnLoad !== true) {
          void player.play().catch(() => undefined); // 自动播放可能被浏览器策略拦下，交给用户点播放
        }
      }
    } else {
      playerSeq.value += 1;
    }
  },
);

/** 倍速档位变动或换源重建后回到常规倍速（L 加速态无从延续，一并停机） */
watch([rateIndex, playerSeq], () => {
  if (shuttle.value.mode !== 'stopped') resetShuttle();
  else applyRate();
});

function applyRate(): void {
  const player = videoEl.value;
  if (player) player.playbackRate = RATES[rateIndex.value];
}

function setRate(step: number): void {
  const next = Math.min(RATES.length - 1, Math.max(0, rateIndex.value + step));
  rateIndex.value = next;
}

watch(
  () => props.previewConverting,
  converting => {
    if (elapsedTimer !== null) {
      clearInterval(elapsedTimer);
      elapsedTimer = null;
    }
    if (converting) {
      convertingElapsedS.value = 0;
      elapsedTimer = setInterval(() => {
        convertingElapsedS.value += 1;
      }, 1000);
    }
  },
  { immediate: true },
);

onBeforeUnmount(() => {
  if (elapsedTimer !== null) clearInterval(elapsedTimer);
});

const posLabel = computed(() =>
  posWallMs.value === null ? '--:--' : formatRelClock(posWallMs.value - props.sessionStartMs),
);

function currentWallMs(): number | null {
  const player = videoEl.value;
  const current = props.preview;
  if (!player || !current) return null;
  return current.wallStartMs + player.currentTime * 1000;
}

function emitPlayhead(): void {
  const wall = currentWallMs();
  if (wall !== null) {
    posWallMs.value = wall;
    emit('playhead', wall);
  }
}

function onLoadedMetadata(): void {
  const player = videoEl.value;
  const current = props.preview;
  if (player && current && current.seekS > 0) player.currentTime = current.seekS;
  applyRate(); // 重建后的视频元素恢复当前倍速
  if (props.pauseOnLoad !== true) {
    // 自动播放可能被浏览器策略拦下，交给用户点播放；拖动浏览结束的开窗带
    // pauseOnLoad=true，停在所指时刻保持暂停
    void player?.play().catch(() => undefined);
  }
  emitPlayhead();
  emit('ready'); // 元数据可读 = 片段/整场已可播（段级现转在此收尾）
}

function onTimeUpdate(): void {
  const player = videoEl.value;
  const current = props.preview;
  if (!player || !current) return;
  const range = loopRangeS.value;
  const endS = current.durationS !== null ? current.seekS + current.durationS : null;
  if (loopEnabled.value && range !== null && player.currentTime > range.endS) {
    player.currentTime = range.startS; // 循环：越过区间终点回起点继续
  } else if (endS !== null && player.currentTime > endS) {
    player.pause(); // 自动停点：预览到内容跨度终点即停
  }
  emitPlayhead();
}

function togglePlay(): void {
  const player = videoEl.value;
  if (player === null) return;
  if (player.paused) void player.play().catch(() => undefined);
  else player.pause();
}

/** 暂停播放（时间轴拖动浏览开始时由页面调用；已暂停则保持） */
function pause(): void {
  videoEl.value?.pause();
}

/** 跳到墙钟时刻（换算为视频内时间；越界由浏览器夹取），并回报新位置。
 * 上一次定位还没完成（seeking）时不叠加：浏览器会不断中止重来导致画面冻结，
 * 只记下最新目标，等 seeked 后补发——拖动浏览由此获得约十余帧/秒的合并节奏。 */
function seekToWall(wallMs: number): void {
  const player = videoEl.value;
  const current = props.preview;
  if (!player || !current) return;
  if (player.seeking) {
    pendingSeekWallMs = wallMs;
    return;
  }
  player.currentTime = Math.max(0, (wallMs - current.wallStartMs) / 1000);
  emitPlayhead();
}

/** 拖动浏览中上一次定位未完成时暂存的最新目标（seeked 后补发） */
let pendingSeekWallMs: number | null = null;

function onSeeked(): void {
  const pending = pendingSeekWallMs;
  pendingSeekWallMs = null;
  if (pending !== null) seekToWall(pending);
  else emitPlayhead();
}

function nudgeWall(deltaMs: number): void {
  const wall = currentWallMs();
  if (wall !== null) seekToWall(wall + deltaMs);
}

/** L 加速生效时的速度读数（恢复常规倍速即消失） */
const shuttleLabel = computed<string | null>(() => {
  const state = shuttle.value;
  if (state.mode === 'stopped' || state.speed === 1) return null;
  return `${RATES[rateIndex.value] * state.speed}x`;
});

/** 结束 L 的加速状态，回到常规倍速（不清播放/暂停态，交给调用方决定） */
function resetShuttle(): void {
  shuttle.value = initialShuttleState();
  applyRate();
}

/**
 * 视频停住即结束 L 加速：原生暂停按钮、页面拖动调用的 pause、到预览窗口
 * 终点自动停都走这里。加速态已停（自身 K/空格/逐帧路径先复位再暂停）时
 * 直接跳过，避免复位动作引发的 pause 事件造成二次翻转。
 */
function onVideoPause(): void {
  if (shuttle.value.mode !== 'stopped') resetShuttle();
}

/** K/L 状态机推进后的落地：正向改播放速率，停住则暂停并回到常规倍速 */
function applyShuttle(): void {
  const player = videoEl.value;
  const state = shuttle.value;
  if (player === null) return;
  if (state.mode === 'forward') {
    player.playbackRate = RATES[rateIndex.value] * state.speed;
    void player.play().catch(() => undefined); // 自动播放可能被浏览器策略拦下，交给用户点播放
  } else {
    player.pause(); // K：暂停并回到常规倍速
    applyRate();
  }
}

function pressShuttle(key: 'k' | 'l'): void {
  shuttle.value = advanceShuttle(shuttle.value, key);
  applyShuttle();
}

/** 逐帧步进：播放中先暂停再步进（剪辑软件惯例），复用墙钟回报路径 */
function frameStep(step: number, frames: number): void {
  const player = videoEl.value;
  if (player === null) return;
  resetShuttle();
  if (!player.paused) player.pause();
  nudgeWall(step * frames * FRAME_STEP_S * 1000);
}

function onKeydown(event: KeyboardEvent): void {
  if (!props.preview || isEditableTarget(event)) return;
  const action = resolvePlayerShortcut(event);
  if (action === null) return;
  event.preventDefault();
  switch (action) {
    case 'play-pause':
      resetShuttle(); // 空格按常规倍速播放/暂停，并结束 L 的加速状态
      togglePlay();
      break;
    case 'frame-back':
      frameStep(-1, event.shiftKey ? 5 : 1);
      break;
    case 'frame-forward':
      frameStep(1, event.shiftKey ? 5 : 1);
      break;
    case 'rate-down':
      setRate(-1);
      break;
    case 'rate-up':
      setRate(1);
      break;
    case 'shuttle-stop':
      pressShuttle('k');
      break;
    case 'shuttle-forward':
      pressShuttle('l');
      break;
    case 'mark-in': {
      const wall = currentWallMs();
      if (wall !== null && props.canMark) emit('mark-start', wall);
      break;
    }
    case 'mark-out': {
      const wall = currentWallMs();
      if (wall !== null && props.canMark) emit('mark-end', wall);
      break;
    }
  }
}

function markStart(): void {
  const wall = currentWallMs();
  if (wall !== null && props.canMark) emit('mark-start', wall);
}

function markEnd(): void {
  const wall = currentWallMs();
  if (wall !== null && props.canMark) emit('mark-end', wall);
}

/**
 * 快捷键监听随页面激活态启停：本组件处于 keep-alive 内，切页不卸载组件，
 * 只靠 onMounted/onBeforeUnmount 会让按键在其他页面继续生效。onActivated/
 * onDeactivated 负责挂/摘监听（keep-alive 内首次挂载也会触发 onActivated），
 * 同时保留 onMounted/onBeforeUnmount，覆盖不在 keep-alive 内使用与测试挂载。
 */
let keyListenerAttached = false;

function attachKeyShortcutListener(): void {
  if (keyListenerAttached) return;
  window.addEventListener('keydown', onKeydown);
  keyListenerAttached = true;
}

function detachKeyShortcutListener(): void {
  if (!keyListenerAttached) return;
  window.removeEventListener('keydown', onKeydown);
  keyListenerAttached = false;
}

onMounted(attachKeyShortcutListener);
onActivated(attachKeyShortcutListener);
onDeactivated(detachKeyShortcutListener);
onBeforeUnmount(() => {
  detachKeyShortcutListener();
  pendingSeekWallMs = null;
});

defineExpose({ seekToWall, currentWallMs, togglePlay, pause });
</script>

<template>
  <div class="clip-player-shell">
    <div class="clip-player-head">
      <span class="clip-player-title">
        {{
          previewConverting
            ? `预览准备中，就绪自动开播…（已等 ${convertingElapsedS} 秒）`
            : preview?.title || '预览'
        }}
      </span>
      <el-button v-if="preview || previewConverting" size="small" text @click="emit('close')"
        >关闭</el-button
      >
    </div>
    <video
      v-if="preview"
      ref="videoEl"
      :key="playerSeq"
      class="clip-player"
      :src="preview.src"
      controls
      preload="metadata"
      @loadedmetadata="onLoadedMetadata"
      @timeupdate="onTimeUpdate"
      @seeked="onSeeked"
      @pause="onVideoPause"
    />
    <div v-else class="clip-player-empty">
      <slot name="empty" />
    </div>
    <div v-if="preview" class="clip-player-marks">
      <span class="clip-player-pos">播放位置 {{ posLabel }}</span>
      <span v-if="shuttleLabel" class="clip-player-shuttle">{{ shuttleLabel }}</span>
      <span class="clip-player-rate" role="group" aria-label="播放倍速">
        <button
          v-for="(rate, index) in RATES"
          :key="rate"
          class="clip-rate-btn"
          :class="{ 'is-active': index === rateIndex }"
          type="button"
          :title="`${rate}x 倍速（[ / ] 降升档）`"
          @click="rateIndex = index"
        >
          {{ rate }}x
        </button>
      </span>
      <el-button
        size="small"
        :type="loopEnabled ? 'primary' : 'default'"
        :disabled="loopRangeS === null"
        :title="loopRangeS !== null ? '循环选中段范围：到终点回起点' : '选中一段后可循环该段范围'"
        @click="loopEnabled = !loopEnabled"
      >
        循环
      </el-button>
      <el-button size="small" :disabled="!canMark" @click="markStart">设为起点（I）</el-button>
      <el-button size="small" :disabled="!canMark" @click="markEnd">设为终点（O）</el-button>
      <!-- 提示独占一行：flex 容器内 basis 100% 强制换行，不与控制按钮挤同一行 -->
      <span class="clip-player-marks-hint"
        >空格 播放/暂停 · ←→ 逐帧（Shift 五帧）· K 暂停 / L 播放（连按加速）· [ ] 倍速 · I/O
        标入出点</span
      >
    </div>
  </div>
</template>

<style scoped>
.clip-player-shell {
  display: flex;
  flex-direction: column;
  min-height: 0;
  flex: 1;
}

.clip-player-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}

/* 头部坐在卡片底色上（不是视频黑底上），用主题变量——浅色主题下硬编码
   浅色文字会不可读 */
.clip-player-head .el-button {
  color: var(--el-text-color-regular);
}

.clip-player-title {
  font-size: 13px;
  color: var(--el-text-color-regular);
}

.clip-player-shell .clip-player {
  flex: 1;
  min-height: 0;
  width: 100%;
  object-fit: contain;
  border-radius: 4px;
  background: #000;
}

.clip-player-marks {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  padding-top: 8px;
}

.clip-player-pos {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  font-variant-numeric: tabular-nums;
  min-width: 96px;
}

/* 倍速档位排：当前档高亮 */
.clip-player-rate {
  display: flex;
  gap: 2px;
}

/* L 加速生效时的实际速度读数 */
.clip-player-shuttle {
  font-size: 12px;
  color: var(--el-color-primary);
  font-variant-numeric: tabular-nums;
}

.clip-rate-btn {
  border: none;
  background: transparent;
  padding: 2px 6px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  cursor: pointer;
  border-radius: 4px;
  font-variant-numeric: tabular-nums;
}

.clip-rate-btn:hover {
  background: var(--el-fill-color);
  color: var(--el-text-color-primary);
}

.clip-rate-btn.is-active {
  background: var(--el-color-primary);
  color: #fff;
}

/* 提示行：flex-basis 100% 独占一行排在控制按钮行下方，窄窗口整段折行（最多两行） */
.clip-player-marks-hint {
  flex-basis: 100%;
  font-size: 12px;
  color: var(--el-text-color-placeholder);
}

/* 空态不是视频区，走卡片底色；插槽文字样式（概览统计的白字）在页面侧，
   这里给深底会让浅色主题突兀——统一卡片底色 */
.clip-player-empty {
  flex: 1;
  min-height: 220px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 16px 32px;
  text-align: center;
  font-size: 13px;
  line-height: 1.8;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color-lighter);
  border: 1px dashed var(--el-border-color-lighter);
  border-radius: 4px;
}
</style>
