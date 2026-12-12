<template>
  <div
    class="pop-countdown-viewport"
    :class="[previewBgClass, { 'is-hidden': !visible }]"
    :data-align="align"
    :data-sticker-theme="themeKey"
    :data-sticker-style="styleKey"
    :style="{ '--widget-scale': String(scale) }"
  >
    <!-- 极简纯字样式：保留原有居中纯白文字形态，沿用配置中的 font_size / font_color -->
    <div v-if="styleKey === 'minimal'" class="minimal-stack">
      <div class="minimal-label" :style="minimalLabelStyle">
        {{ maintenance ? maintenanceLabel : isDone ? doneLabel : titleLabel }}
      </div>
      <div v-if="!maintenance" class="minimal-time" :style="minimalTimeStyle">
        {{ plainTimeDisplay }}
      </div>
    </div>

    <!-- 5 套高饱和甜美波普手绘贴纸外观（均带 SVG 模切纯白贴纸边与微动效） -->
    <template v-else>
      <svg class="svg-defs" aria-hidden="true" width="0" height="0" focusable="false">
        <defs>
          <filter
            :id="filterId"
            x="-25%"
            y="-25%"
            width="150%"
            height="150%"
            color-interpolation-filters="sRGB"
          >
            <feMorphology in="SourceAlpha" operator="dilate" radius="6" result="dilated" />
            <feGaussianBlur in="dilated" stdDeviation="2.1" result="softened" />
            <feComponentTransfer in="softened" result="roundedMask">
              <feFuncA type="linear" slope="18" intercept="-7" />
            </feComponentTransfer>
            <feFlood flood-color="#FFFFFF" flood-opacity="1" result="whiteFill" />
            <feComposite in="whiteFill" in2="roundedMask" operator="in" result="whiteSticker" />
            <feDropShadow
              in="whiteSticker"
              dx="0"
              dy="7"
              stdDeviation="5.5"
              :flood-color="activeTheme.shadowColor"
              flood-opacity="0.34"
              result="stickerShadow"
            />
            <feMerge>
              <feMergeNode in="stickerShadow" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
        </defs>
      </svg>

      <div class="sticker-scale-wrap">
        <div class="sticker-stage">
          <section
            class="sticker-diecut"
            :class="{
              'is-done': isDone && !maintenance,
              'has-mascot-tl': mascotVisible && mascotPos === 'tl',
              'has-mascot-tr': mascotVisible && mascotPos === 'tr',
            }"
            :style="{ filter: `url(#${filterId})` }"
            aria-label="开播倒计时"
          >
            <!-- 预留顶角吉祥物挂件位：传入 mascot 路径加载成功后显示，并自动获得同款贴纸白边 -->
            <div v-if="mascotSrc" v-show="mascotVisible" class="mascot-slot" :data-pos="mascotPos">
              <img
                class="mascot-img"
                :src="mascotSrc"
                alt="吉祥物挂件"
                @load="mascotLoaded = true"
                @error="mascotLoaded = false"
              />
            </div>

            <!-- 周围错落闪烁的纯矢量 SVG 装饰 -->
            <svg class="sparkle sparkle--1" viewBox="0 0 48 48" aria-hidden="true">
              <path
                d="M24 4 C26.6 15.6 32.4 21.4 44 24 C32.4 26.6 26.6 32.4 24 44 C21.4 32.4 15.6 26.6 4 24 C15.6 21.4 21.4 15.6 24 4 Z"
                style="fill: var(--sparkle-1); stroke: var(--ink)"
                stroke-width="4.2"
                stroke-linejoin="round"
              />
              <circle cx="24" cy="24" r="3.4" fill="#FFFFFF" />
            </svg>

            <!-- 主题内置静态纯矢量 SVG 挂饰，不含用户输入 -->
            <!-- eslint-disable-next-line vue/no-v-html -->
            <div class="sparkle sparkle--2" aria-hidden="true" v-html="activeTheme.decoBr" />

            <svg class="sparkle sparkle--3" viewBox="0 0 48 48" aria-hidden="true">
              <path
                d="M24 6 C26.8 16.5 31.5 21.2 42 24 C31.5 26.8 26.8 31.5 24 42 C21.2 31.5 16.5 26.8 6 24 C16.5 21.2 21.2 16.5 24 6 Z"
                style="fill: var(--sparkle-3); stroke: var(--ink)"
                stroke-width="5.2"
                stroke-linejoin="round"
              />
            </svg>

            <svg class="sparkle sparkle--4" viewBox="0 0 48 48" aria-hidden="true">
              <path
                d="M24 7 C26.6 17 31 21.4 41 24 C31 26.6 26.6 31 24 41 C21.4 31 17 26.6 7 24 C17 21.4 21.4 17 24 7 Z"
                style="fill: var(--sparkle-4); stroke: var(--ink)"
                stroke-width="5.4"
                stroke-linejoin="round"
              />
            </svg>

            <svg class="sparkle sparkle--5" viewBox="0 0 48 48" aria-hidden="true">
              <path
                d="M24 7 C26.6 17 31 21.4 41 24 C31 26.6 26.6 31 24 41 C21.4 31 17 26.6 7 24 C17 21.4 21.4 17 24 7 Z"
                style="fill: var(--sparkle-5); stroke: var(--ink)"
                stroke-width="5.6"
                stroke-linejoin="round"
              />
            </svg>

            <!-- 主外形壳：5 种不同结构骨架 -->
            <div class="main-shell">
              <!-- eslint-disable-next-line vue/no-v-html -->
              <div class="deco-tr" aria-hidden="true" v-html="activeTheme.decoTr" />
              <!-- eslint-disable-next-line vue/no-v-html -->
              <div class="deco-bl" aria-hidden="true" v-html="activeTheme.decoBl" />

              <!-- capsule 底衬与耳饰 -->
              <div class="capsule-offset-layer only-capsule" aria-hidden="true" />
              <div class="capsule-accent-tab only-capsule" aria-hidden="true" />

              <!-- console 双天线与底衬 -->
              <svg
                class="console-antenna only-console is-block"
                viewBox="0 0 110 42"
                aria-hidden="true"
              >
                <line
                  x1="36"
                  y1="36"
                  x2="20"
                  y2="11"
                  style="stroke: var(--ink)"
                  stroke-width="6"
                  stroke-linecap="round"
                />
                <line
                  x1="68"
                  y1="36"
                  x2="86"
                  y2="9"
                  style="stroke: var(--ink)"
                  stroke-width="6"
                  stroke-linecap="round"
                />
                <circle
                  cx="19"
                  cy="10"
                  r="7.5"
                  style="fill: var(--accent-a); stroke: var(--ink)"
                  stroke-width="4.5"
                />
                <circle
                  cx="87"
                  cy="9"
                  r="7.5"
                  style="fill: var(--accent-b); stroke: var(--ink)"
                  stroke-width="4.5"
                />
              </svg>
              <div class="console-offset only-console is-block" aria-hidden="true" />

              <!-- ticket 真镂空半圆打孔入场券底座 -->
              <svg
                class="ticket-svg-bg only-ticket is-block"
                viewBox="0 0 430 166"
                preserveAspectRatio="none"
                aria-hidden="true"
              >
                <defs>
                  <linearGradient :id="ticketGradId" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" style="stop-color: var(--primary-top)" />
                    <stop offset="55%" style="stop-color: var(--primary-mid)" />
                    <stop offset="100%" style="stop-color: var(--primary-bot)" />
                  </linearGradient>
                </defs>
                <path
                  d="M28 16 H402 A14 14 0 0 1 416 30 V66 A17 17 0 0 0 416 102 V138 A14 14 0 0 1 402 152 H28 A14 14 0 0 1 14 138 V102 A17 17 0 0 0 14 66 V30 A14 14 0 0 1 28 16 Z"
                  transform="translate(8, 9)"
                  style="fill: var(--accent-a); stroke: var(--ink)"
                  stroke-width="5.5"
                  stroke-linejoin="round"
                  vector-effect="non-scaling-stroke"
                />
                <path
                  d="M24 12 H398 A14 14 0 0 1 412 26 V62 A17 17 0 0 0 412 98 V134 A14 14 0 0 1 398 148 H24 A14 14 0 0 1 10 134 V98 A17 17 0 0 0 10 62 V26 A14 14 0 0 1 24 12 Z"
                  :fill="`url(#${ticketGradId})`"
                  style="stroke: var(--ink)"
                  stroke-width="5.5"
                  stroke-linejoin="round"
                  vector-effect="non-scaling-stroke"
                />
                <path
                  d="M332 15 H398 A11 11 0 0 1 409 26 V60 A20 20 0 0 0 409 100 V134 A11 11 0 0 1 398 145 H332 Z"
                  style="fill: var(--ticket-stub)"
                  opacity="0.95"
                />
                <rect
                  x="22"
                  y="21"
                  width="300"
                  height="118"
                  rx="10"
                  fill="none"
                  stroke="#FFFFFF"
                  stroke-width="2.2"
                  stroke-dasharray="6 6"
                  opacity="0.45"
                  vector-effect="non-scaling-stroke"
                />
              </svg>

              <!-- cloud 双层蓬松大云朵底座 -->
              <svg
                class="cloud-svg-bg only-cloud"
                viewBox="0 0 450 230"
                preserveAspectRatio="none"
                aria-hidden="true"
              >
                <defs>
                  <linearGradient :id="cloudGradId" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" style="stop-color: var(--primary-top)" />
                    <stop offset="56%" style="stop-color: var(--primary-mid)" />
                    <stop offset="100%" style="stop-color: var(--primary-bot)" />
                  </linearGradient>
                </defs>
                <path
                  d="M84 190 C44 190 18 164 20 130 C21 104 38 84 62 77 C68 42 102 20 142 26 C164 12 200 10 226 24 C256 10 296 14 316 38 C354 34 388 56 394 88 C422 96 436 122 430 150 C425 178 398 194 364 192 C338 206 300 208 272 196 C244 210 202 210 174 196 C142 208 106 206 84 190 Z"
                  transform="translate(9, 10)"
                  style="fill: var(--accent-a); stroke: var(--ink)"
                  stroke-width="5.5"
                  stroke-linejoin="round"
                  vector-effect="non-scaling-stroke"
                />
                <path
                  d="M80 184 C40 184 14 158 16 124 C17 98 34 78 58 71 C64 36 98 14 138 20 C160 6 196 4 222 18 C252 4 292 8 312 32 C350 28 384 50 390 82 C418 90 432 116 426 144 C421 172 394 188 360 186 C334 200 296 202 268 190 C240 204 198 204 170 190 C138 202 102 200 80 184 Z"
                  :fill="`url(#${cloudGradId})`"
                  style="stroke: var(--ink)"
                  stroke-width="5.5"
                  stroke-linejoin="round"
                  vector-effect="non-scaling-stroke"
                />
                <path
                  d="M78 64 C90 42 118 32 146 36 M174 26 C192 18 214 18 232 28"
                  fill="none"
                  stroke="#FFFFFF"
                  stroke-width="7"
                  stroke-linecap="round"
                  opacity="0.72"
                  vector-effect="non-scaling-stroke"
                />
              </svg>

              <!-- window 错位副窗 -->
              <div class="window-offset only-window" aria-hidden="true" />

              <div class="body-frame">
                <svg class="capsule-gloss only-capsule" viewBox="0 0 110 38" aria-hidden="true">
                  <path
                    d="M12 28 C18 13 38 7 68 8"
                    fill="none"
                    stroke="#FFFFFF"
                    stroke-width="7"
                    stroke-linecap="round"
                    opacity="0.82"
                  />
                  <circle cx="84" cy="9" r="4.5" fill="#FFFFFF" opacity="0.82" />
                </svg>

                <div class="console-top-bar only-console" aria-hidden="true">
                  <span class="console-led-group">
                    <span class="console-led" />
                    <span class="console-badge-txt">LIVE-BOX</span>
                  </span>
                  <span class="console-speaker"><i /><i /><i /><i /></span>
                </div>

                <div class="window-titlebar only-window">
                  <span class="window-dots" aria-hidden="true">
                    <span class="window-dot window-dot--1" />
                    <span class="window-dot window-dot--2" />
                    <span class="window-dot window-dot--3" />
                  </span>
                  <span class="window-title-text">{{ bannerCaption }}</span>
                  <span class="window-close-btn" aria-hidden="true">×</span>
                </div>

                <div class="ticket-main-col">
                  <div class="ticket-kicker only-ticket" aria-hidden="true">
                    <span>ADMIT ONE // LIVE PASS</span>
                    <span>★ NO.01</span>
                  </div>

                  <div class="screen-bezel">
                    <div v-if="!maintenance" class="time-display" aria-live="off">
                      <template
                        v-for="(token, idx) in timeTokens"
                        :key="token.kind === 'colon' ? token.key : `slot-${idx}`"
                      >
                        <span v-if="token.kind === 'colon'" class="colon-slot" aria-hidden="true">
                          <span class="colon-dot" />
                          <span class="colon-dot" />
                        </span>
                        <span
                          v-else
                          class="digit-slot"
                          :data-role="token.role"
                          :data-pos="token.pos"
                        >
                          <span
                            :key="`${idx}-${token.value}`"
                            class="digit-char"
                            :class="{ 'is-pop': allowPop }"
                            :data-char="token.value"
                          >
                            {{ token.value }}
                          </span>
                        </span>
                      </template>
                    </div>
                    <div v-else class="maintenance-banner">{{ maintenanceLabel }}</div>
                  </div>
                </div>

                <div class="ticket-stub only-ticket" aria-hidden="true">
                  <span class="ticket-stub-tag">VIP</span>
                  <svg class="ticket-barcode" viewBox="0 0 38 60">
                    <g style="fill: var(--ink)">
                      <rect x="2" y="2" width="34" height="4" rx="1.5" />
                      <rect x="2" y="9" width="34" height="2" rx="1" />
                      <rect x="2" y="14" width="34" height="6" rx="1.5" />
                      <rect x="2" y="23" width="34" height="2.5" rx="1" />
                      <rect x="2" y="29" width="34" height="4.5" rx="1.5" />
                      <rect x="2" y="36" width="34" height="2" rx="1" />
                      <rect x="2" y="41" width="34" height="5.5" rx="1.5" />
                      <rect x="2" y="49" width="34" height="2.5" rx="1" />
                      <rect x="2" y="54" width="34" height="4" rx="1.5" />
                    </g>
                  </svg>
                </div>

                <div class="console-controls only-console" aria-hidden="true">
                  <svg class="console-dpad" viewBox="0 0 40 40">
                    <path
                      d="M15 4 H25 V15 H36 V25 H25 V36 H15 V25 H4 V15 H15 Z"
                      style="fill: var(--accent-a); stroke: var(--ink)"
                      stroke-width="4"
                      stroke-linejoin="round"
                    />
                    <circle cx="20" cy="20" r="3" style="fill: var(--ink)" opacity="0.35" />
                  </svg>
                  <span class="console-badge-txt">PRESS START</span>
                  <span class="console-ab">
                    <span class="console-btn console-btn--a" />
                    <span class="console-btn console-btn--b" />
                  </span>
                </div>

                <div class="window-progress-row only-window" aria-hidden="true">
                  <div class="window-progress-track">
                    <div
                      class="window-progress-fill"
                      :style="{ width: `${Math.max(8, progressPercent)}%` }"
                    />
                  </div>
                  <span class="window-progress-pct">{{ progressPercent }}%</span>
                </div>
              </div>
            </div>

            <!-- 底部波普铭牌飘带（window 样式下通过 CSS 隐藏，文案已置顶到标题栏） -->
            <div class="ribbon-wrap">
              <svg
                class="ribbon-tail ribbon-tail--left only-capsule"
                viewBox="0 0 44 44"
                aria-hidden="true"
              >
                <path
                  d="M40 6 L10 9 C5 9.5 4 14 7 17 L15 23 L6 30 C3 32.5 4.5 37 9 37 L40 36 Z"
                  style="fill: var(--tail-left); stroke: var(--ink)"
                  stroke-width="5"
                  stroke-linejoin="round"
                />
              </svg>
              <svg
                class="ribbon-tail ribbon-tail--right only-capsule"
                viewBox="0 0 44 44"
                aria-hidden="true"
              >
                <path
                  d="M40 6 L10 9 C5 9.5 4 14 7 17 L15 23 L6 30 C3 32.5 4.5 37 9 37 L40 36 Z"
                  style="fill: var(--tail-right); stroke: var(--ink)"
                  stroke-width="5"
                  stroke-linejoin="round"
                />
              </svg>

              <div class="ribbon-offset only-capsule" aria-hidden="true" />
              <div class="ribbon-plate">
                <span class="ribbon-slashes" aria-hidden="true">
                  <span class="ribbon-slash ribbon-slash--a" />
                  <span class="ribbon-slash ribbon-slash--b" />
                </span>
                <span class="ribbon-text">
                  <span v-for="(word, wIdx) in ribbonWords" :key="wIdx" class="ribbon-word">
                    {{ word }}
                  </span>
                </span>
                <svg class="ribbon-gem" viewBox="0 0 24 24" aria-hidden="true">
                  <path
                    d="M12 1.5 L15 9 L22.5 12 L15 15 L12 22.5 L9 15 L1.5 12 L9 9 Z"
                    style="fill: var(--gem-color)"
                  />
                </svg>
              </div>
            </div>
          </section>
        </div>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
/**
 * 开播倒计时手绘波普贴纸展示组件（6 套外观样式 × 6 套主题配色）。
 *
 * 所有样式作用域隔离在组件根节点 data-sticker-theme / data-sticker-style 上，
 * 不碰 html[data-theme]，避免与控制台自身的亮/暗色主题冲突。
 */
import { computed, onMounted, ref, watch } from 'vue';

import {
  getCountdownTheme,
  tokenizeCountdownSeconds,
  type CountdownAlignKey,
  type CountdownMascotPos,
  type CountdownPreviewBg,
  type CountdownStyleKey,
  type CountdownThemeKey,
} from './countdownPresets';

const POP_FONT_LINK_ID = 'amaidesu-countdown-pop-fonts';

function ensurePopFontLoaded(): void {
  if (typeof document === 'undefined') return;
  if (document.getElementById(POP_FONT_LINK_ID)) return;
  const link = document.createElement('link');
  link.id = POP_FONT_LINK_ID;
  link.rel = 'stylesheet';
  link.href =
    'https://fonts.googleapis.com/css2?family=Fredoka:wght@600;700&family=M+PLUS+Rounded+1c:wght@800;900&display=swap';
  document.head.appendChild(link);
}

let uidSeed = 0;

interface Props {
  visible?: boolean;
  styleKey?: CountdownStyleKey;
  themeKey?: CountdownThemeKey;
  align?: CountdownAlignKey;
  scale?: number;
  remainingSeconds?: number;
  progressPercent?: number;
  maintenance?: boolean;
  titleLabel?: string;
  doneLabel?: string;
  maintenanceLabel?: string;
  mascotSrc?: string;
  mascotPos?: CountdownMascotPos;
  fontSize?: number;
  fontColor?: string;
  /** 仅当 preview=true 时才允许展示模拟预览背景，正式 OBS 嵌入强制透明 */
  preview?: boolean;
  previewBg?: CountdownPreviewBg;
}

const props = withDefaults(defineProps<Props>(), {
  visible: true,
  styleKey: 'capsule',
  themeKey: 'mikan',
  align: 'br',
  scale: 1,
  remainingSeconds: 300,
  progressPercent: 0,
  maintenance: false,
  titleLabel: 'STARTING SOON',
  doneLabel: 'LIVE NOW!',
  maintenanceLabel: '技术调整中',
  mascotSrc: '',
  mascotPos: 'tl',
  fontSize: 84,
  fontColor: '#ffffff',
  preview: false,
  previewBg: 'transparent',
});

uidSeed += 1;
const uid = uidSeed;
const filterId = `countdown-sticker-diecut-${uid}`;
const ticketGradId = `countdown-ticket-grad-${uid}`;
const cloudGradId = `countdown-cloud-grad-${uid}`;

// 首次挂载完成后才允许跳变数字触发 Q 弹果冻动画，避免首帧全部数字一齐抖动
const allowPop = ref(false);
const mascotLoaded = ref(false);

watch(
  () => props.mascotSrc,
  () => {
    mascotLoaded.value = false;
  },
);

onMounted(() => {
  ensurePopFontLoaded();
  requestAnimationFrame(() => {
    allowPop.value = true;
  });
});

const mascotVisible = computed(() => Boolean(props.mascotSrc) && mascotLoaded.value);
const activeTheme = computed(() => getCountdownTheme(props.themeKey));
const isDone = computed(() => !props.maintenance && props.remainingSeconds <= 0);
const timeTokens = computed(() => tokenizeCountdownSeconds(props.remainingSeconds));

const bannerCaption = computed(() => {
  if (props.maintenance) return 'BE RIGHT BACK';
  if (isDone.value) return props.doneLabel || 'LIVE NOW!';
  return props.titleLabel || 'STARTING SOON';
});

const ribbonWords = computed(() => {
  const parts = bannerCaption.value.split(/\s+/).filter(Boolean);
  return parts.length >= 2 ? parts : [bannerCaption.value];
});

const plainTimeDisplay = computed(() => {
  const safeSec = Math.max(0, Math.floor(props.remainingSeconds));
  const hours = Math.floor(safeSec / 3600);
  const minutes = Math.floor((safeSec % 3600) / 60);
  const seconds = safeSec % 60;
  const pad = (n: number): string => String(n).padStart(2, '0');
  return hours > 0
    ? `${pad(hours)}:${pad(minutes)}:${pad(seconds)}`
    : `${pad(minutes)}:${pad(seconds)}`;
});

const minimalTimeStyle = computed(() => ({
  color: props.fontColor,
  fontSize: `${props.fontSize}px`,
  textShadow: '0 2px 12px rgba(0, 0, 0, 0.75)',
  fontVariantNumeric: 'tabular-nums',
}));

const minimalLabelStyle = computed(() => ({
  color: props.fontColor,
  fontSize: `${Math.max(18, Math.round(props.fontSize * 0.4))}px`,
  textShadow: '0 2px 10px rgba(0, 0, 0, 0.75)',
}));

const previewBgClass = computed(() => {
  if (!props.preview || props.previewBg === 'transparent') return '';
  return `preview-bg--${props.previewBg}`;
});
</script>

<style scoped>
/* ========================================================
   6 套主题配色变量（隔离在组件根元素 data-sticker-theme）
   ======================================================== */
.pop-countdown-viewport {
  --ink: #43242e;
  --stroke-ribbon: #331822;
  --white: #ffffff;
  --widget-scale: 1;
  --font-pop:
    'Fredoka', 'M PLUS Rounded 1c', 'PingFang SC', 'Microsoft YaHei', ui-rounded, sans-serif;

  --primary-top: #ffba5c;
  --primary-mid: #ff9233;
  --primary-bot: #f86f1c;
  --accent-a: #ffe066;
  --accent-b: #80c93f;
  --screen-bg: #361d27;
  --screen-grid: rgba(255, 200, 120, 0.14);
  --window-body: #fff8ee;
  --window-grid: rgba(255, 146, 51, 0.16);
  --ticket-stub: #fff3d4;

  --capsule-bg:
    radial-gradient(circle at 6px 6px, rgba(255, 250, 232, 0.28) 2.2px, transparent 2.5px) 0 0 /
      14px 14px,
    linear-gradient(180deg, #ffba5c 0%, #ff9233 52%, #f86f1c 100%);
  --capsule-inset-top: rgba(255, 248, 224, 0.72);
  --capsule-inset-bottom: rgba(204, 72, 10, 0.38);
  --offset-bg: linear-gradient(135deg, #fff099 0%, #ffe066 62%, #ffc940 100%);
  --tab-bg: linear-gradient(180deg, #b4e86c 0%, #80c93f 100%);

  --digit-sheen: rgba(255, 224, 150, 0.28);
  --colon-dot-1: #ffffff;
  --colon-dot-2: #ffe066;

  --ribbon-bg: linear-gradient(180deg, #5f3644 0%, #462631 100%);
  --ribbon-dash: rgba(255, 180, 84, 0.48);
  --ribbon-offset-bg: linear-gradient(135deg, #b4e86c 0%, #80c93f 100%);
  --ribbon-done-bg: linear-gradient(135deg, #80c93f 0%, #5ca227 100%);
  --ribbon-done-offset-bg: #ffe066;

  --tail-left: #ff8c2e;
  --tail-right: #ffe066;
  --slash-a: #ff8c2e;
  --slash-b: #ffe066;
  --gem-color: #9be252;

  --sparkle-1: #ffe066;
  --sparkle-3: #ffa940;
  --sparkle-4: #ffe57f;
  --sparkle-5: #9a7ef0;

  box-sizing: border-box;
  width: 100%;
  height: 100vh;
  display: flex;
  align-items: flex-end;
  justify-content: flex-end;
  padding: 10px 12px;
  overflow: hidden;
  user-select: none;
  background: transparent;
  font-family: var(--font-pop);
  transition: opacity 0.35s ease;
}

.pop-countdown-viewport.is-hidden {
  opacity: 0;
  pointer-events: none;
}

.pop-countdown-viewport[data-align='bl'] {
  align-items: flex-end;
  justify-content: flex-start;
}

.pop-countdown-viewport[data-align='tr'] {
  align-items: flex-start;
  justify-content: flex-end;
}

.pop-countdown-viewport[data-align='tl'] {
  align-items: flex-start;
  justify-content: flex-start;
}

.pop-countdown-viewport[data-align='center'] {
  align-items: center;
  justify-content: center;
}

/* 仅 preview=1 时生效的模拟预览背景，便于在管理页核查纯白模切贴纸边 */
.pop-countdown-viewport.preview-bg--checker {
  background: repeating-conic-gradient(#241d2e 0% 25%, #30263d 0% 50%) 50% / 24px 24px;
}

.pop-countdown-viewport.preview-bg--vibrant {
  background:
    radial-gradient(circle at 22% 28%, #ff9966 0%, transparent 45%),
    radial-gradient(circle at 78% 72%, #66ccff 0%, transparent 48%),
    linear-gradient(135deg, #5e448a 0%, #c96480 55%, #48a3b8 100%);
}

.pop-countdown-viewport.preview-bg--light {
  background: linear-gradient(135deg, #fff1d6 0%, #ffd9e2 52%, #d8f3dc 100%);
}

.pop-countdown-viewport[data-sticker-theme='berry'] {
  --ink: #3c203d;
  --stroke-ribbon: #2d1530;
  --primary-top: #ffa4ca;
  --primary-mid: #ff73ac;
  --primary-bot: #f25293;
  --accent-a: #6ce4d8;
  --accent-b: #ffe26a;
  --screen-bg: #2f1735;
  --screen-grid: rgba(255, 150, 204, 0.16);
  --window-body: #fff5fa;
  --window-grid: rgba(255, 115, 172, 0.16);
  --ticket-stub: #e4fbf8;
  --capsule-bg:
    radial-gradient(circle at 6px 6px, rgba(255, 240, 248, 0.32) 2.2px, transparent 2.5px) 0 0 /
      14px 14px,
    linear-gradient(180deg, #ffa4ca 0%, #ff73ac 54%, #f25293 100%);
  --capsule-inset-top: rgba(255, 240, 248, 0.78);
  --capsule-inset-bottom: rgba(188, 38, 102, 0.35);
  --offset-bg: linear-gradient(135deg, #a8f7ee 0%, #6ce4d8 65%, #42c9be 100%);
  --tab-bg: linear-gradient(180deg, #fff29c 0%, #ffde59 100%);
  --digit-sheen: rgba(255, 214, 236, 0.3);
  --colon-dot-1: #ffffff;
  --colon-dot-2: #72eae0;
  --ribbon-bg: linear-gradient(180deg, #5c3262 0%, #412147 100%);
  --ribbon-dash: rgba(255, 168, 209, 0.48);
  --ribbon-offset-bg: linear-gradient(135deg, #fff099 0%, #ffdf64 100%);
  --ribbon-done-bg: linear-gradient(135deg, #52d8cc 0%, #2fb8ad 100%);
  --ribbon-done-offset-bg: #ff89ba;
  --tail-left: #ff77b0;
  --tail-right: #6ce4d8;
  --slash-a: #ff85ba;
  --slash-b: #74ebe0;
  --gem-color: #ffe26a;
  --sparkle-1: #ffe26a;
  --sparkle-3: #ff92c2;
  --sparkle-4: #76ece0;
  --sparkle-5: #d6b6ff;
}

.pop-countdown-viewport[data-sticker-theme='soda'] {
  --ink: #1e3354;
  --stroke-ribbon: #152540;
  --primary-top: #74dcff;
  --primary-mid: #3fc0fa;
  --primary-bot: #259be8;
  --accent-a: #ffea59;
  --accent-b: #ff8e6b;
  --screen-bg: #172a47;
  --screen-grid: rgba(116, 220, 255, 0.16);
  --window-body: #f2fbff;
  --window-grid: rgba(63, 192, 250, 0.16);
  --ticket-stub: #fffbe0;
  --capsule-bg:
    radial-gradient(circle at 7px 7px, rgba(255, 255, 255, 0.3) 2.5px, transparent 2.8px) 0 0 /
      18px 18px,
    linear-gradient(180deg, #74dcff 0%, #3fc0fa 54%, #259be8 100%);
  --capsule-inset-top: rgba(232, 251, 255, 0.8);
  --capsule-inset-bottom: rgba(20, 102, 184, 0.36);
  --offset-bg: linear-gradient(135deg, #fff69e 0%, #ffea59 62%, #ffd43b 100%);
  --tab-bg: linear-gradient(180deg, #ffb48c 0%, #ff8566 100%);
  --digit-sheen: rgba(196, 242, 255, 0.32);
  --colon-dot-1: #ffffff;
  --colon-dot-2: #ffeb61;
  --ribbon-bg: linear-gradient(180deg, #2d4c7a 0%, #1e3557 100%);
  --ribbon-dash: rgba(132, 224, 255, 0.48);
  --ribbon-offset-bg: linear-gradient(135deg, #9af4e8 0%, #52decb 100%);
  --ribbon-done-bg: linear-gradient(135deg, #ff995c 0%, #f56f3d 100%);
  --ribbon-done-offset-bg: #ffea59;
  --tail-left: #46c4fa;
  --tail-right: #ffea59;
  --slash-a: #68daff;
  --slash-b: #ffea59;
  --gem-color: #ff9c75;
  --sparkle-1: #ffea59;
  --sparkle-3: #7ce0ff;
  --sparkle-4: #a4f5e9;
  --sparkle-5: #ff9b7a;
}

.pop-countdown-viewport[data-sticker-theme='matcha'] {
  --ink: #313b29;
  --stroke-ribbon: #242c1d;
  --primary-top: #a2e089;
  --primary-mid: #76c466;
  --primary-bot: #5aa950;
  --accent-a: #ffeec9;
  --accent-b: #ffa3c2;
  --screen-bg: #263121;
  --screen-grid: rgba(162, 224, 137, 0.16);
  --window-body: #fafdf4;
  --window-grid: rgba(118, 196, 102, 0.16);
  --ticket-stub: #fff2f6;
  --capsule-bg:
    repeating-linear-gradient(-45deg, rgba(255, 252, 240, 0.16) 0 6px, transparent 6px 14px),
    linear-gradient(180deg, #a2e089 0%, #76c466 55%, #5aa950 100%);
  --capsule-inset-top: rgba(246, 255, 234, 0.76);
  --capsule-inset-bottom: rgba(54, 114, 48, 0.36);
  --offset-bg: linear-gradient(135deg, #fffdf2 0%, #ffeec9 64%, #fbd9a5 100%);
  --tab-bg: linear-gradient(180deg, #ffd0df 0%, #ff9fc0 100%);
  --digit-sheen: rgba(235, 252, 212, 0.3);
  --colon-dot-1: #ffffff;
  --colon-dot-2: #ffb3cc;
  --ribbon-bg: linear-gradient(180deg, #52433a 0%, #3d312a 100%);
  --ribbon-dash: rgba(182, 232, 146, 0.48);
  --ribbon-offset-bg: linear-gradient(135deg, #ffd4e3 0%, #ffa3c2 100%);
  --ribbon-done-bg: linear-gradient(135deg, #ff99ba 0%, #ed6f9a 100%);
  --ribbon-done-offset-bg: #fff0c2;
  --tail-left: #8fd67c;
  --tail-right: #ffb0ca;
  --slash-a: #9de084;
  --slash-b: #ffb0ca;
  --gem-color: #ffe999;
  --sparkle-1: #ffe899;
  --sparkle-3: #ffb0ca;
  --sparkle-4: #b8eb9b;
  --sparkle-5: #fff3cc;
}

.pop-countdown-viewport[data-sticker-theme='starry'] {
  --ink: #22234b;
  --stroke-ribbon: #171838;
  --primary-top: #7e97ff;
  --primary-mid: #5b72eb;
  --primary-bot: #4550c8;
  --accent-a: #ffe375;
  --accent-b: #c49eff;
  --screen-bg: #1a1d42;
  --screen-grid: rgba(176, 198, 255, 0.16);
  --window-body: #f4f6ff;
  --window-grid: rgba(91, 114, 235, 0.16);
  --ticket-stub: #fff9db;
  --capsule-bg:
    radial-gradient(circle at 12px 10px, rgba(255, 245, 196, 0.34) 1.7px, transparent 2px) 0 0 /
      22px 18px,
    radial-gradient(circle at 4px 14px, rgba(220, 210, 255, 0.28) 1.4px, transparent 1.7px) 0 0 /
      17px 17px,
    linear-gradient(180deg, #7e97ff 0%, #5b72eb 54%, #4550c8 100%);
  --capsule-inset-top: rgba(222, 232, 255, 0.72);
  --capsule-inset-bottom: rgba(38, 42, 128, 0.46);
  --offset-bg: linear-gradient(135deg, #fff6b8 0%, #ffe375 62%, #ffc94d 100%);
  --tab-bg: linear-gradient(180deg, #e7d4ff 0%, #c49eff 100%);
  --digit-sheen: rgba(220, 232, 255, 0.3);
  --colon-dot-1: #ffffff;
  --colon-dot-2: #ffe478;
  --ribbon-bg: linear-gradient(180deg, #353875 0%, #242657 100%);
  --ribbon-dash: rgba(255, 230, 128, 0.5);
  --ribbon-offset-bg: linear-gradient(135deg, #e0cbff 0%, #b78eff 100%);
  --ribbon-done-bg: linear-gradient(135deg, #ffbe4f 0%, #f5952f 100%);
  --ribbon-done-offset-bg: #a8d8ff;
  --tail-left: #7c96ff;
  --tail-right: #ffe375;
  --slash-a: #ffe375;
  --slash-b: #caa8ff;
  --gem-color: #9ce6ff;
  --sparkle-1: #ffe680;
  --sparkle-3: #caa6ff;
  --sparkle-4: #9ee8ff;
  --sparkle-5: #fff3b8;
}

.pop-countdown-viewport[data-sticker-theme='cyber'] {
  --ink: #1b1236;
  --stroke-ribbon: #110b24;
  --primary-top: #6d52e3;
  --primary-mid: #4b31b8;
  --primary-bot: #351f8c;
  --accent-a: #32e8dc;
  --accent-b: #ff4fa3;
  --screen-bg: #150e30;
  --screen-grid: rgba(50, 232, 220, 0.16);
  --window-body: #f5f1ff;
  --window-grid: rgba(91, 61, 214, 0.16);
  --ticket-stub: #d6fffc;
  --capsule-bg:
    linear-gradient(rgba(82, 245, 235, 0.14) 1px, transparent 1px) 0 0 / 16px 16px,
    linear-gradient(90deg, rgba(82, 245, 235, 0.14) 1px, transparent 1px) 0 0 / 16px 16px,
    linear-gradient(180deg, #6d52e3 0%, #4b31b8 56%, #351f8c 100%);
  --capsule-inset-top: rgba(196, 186, 255, 0.56);
  --capsule-inset-bottom: rgba(24, 14, 72, 0.56);
  --offset-bg: linear-gradient(135deg, #7dfff4 0%, #32e8dc 62%, #19c2cc 100%);
  --tab-bg: linear-gradient(180deg, #ff85c0 0%, #ff479c 100%);
  --digit-sheen: rgba(132, 255, 247, 0.28);
  --colon-dot-1: #4bf2e8;
  --colon-dot-2: #ff62ae;
  --ribbon-bg: linear-gradient(180deg, #2d2057 0%, #1c133b 100%);
  --ribbon-dash: rgba(75, 242, 232, 0.52);
  --ribbon-offset-bg: linear-gradient(135deg, #ff85c0 0%, #ff479c 100%);
  --ribbon-done-bg: linear-gradient(135deg, #32e8dc 0%, #16b8c4 100%);
  --ribbon-done-offset-bg: #ffe94d;
  --tail-left: #ff5ca8;
  --tail-right: #3cece0;
  --slash-a: #3cece0;
  --slash-b: #ff5ca8;
  --gem-color: #ffe94d;
  --sparkle-1: #ffe94d;
  --sparkle-3: #ff5ca8;
  --sparkle-4: #3cece0;
  --sparkle-5: #b58cff;
}

/* 极简纯字样式 */
.minimal-stack {
  text-align: center;
  line-height: 1.1;
  padding: 24px 32px;
  font-family: 'PingFang SC', 'Microsoft YaHei', 'Noto Sans CJK SC', sans-serif;
}

.minimal-label {
  margin-bottom: 8px;
  opacity: 0.92;
}

.minimal-time {
  font-weight: 700;
  letter-spacing: 0.04em;
}

/* 滤镜 defs 容器不可用 display:none */
.svg-defs {
  position: absolute;
  width: 0;
  height: 0;
  overflow: hidden;
  pointer-events: none;
}

.sticker-scale-wrap {
  transform: scale(var(--widget-scale));
  transform-origin: bottom right;
}

.pop-countdown-viewport[data-align='bl'] .sticker-scale-wrap {
  transform-origin: bottom left;
}

.pop-countdown-viewport[data-align='tr'] .sticker-scale-wrap {
  transform-origin: top right;
}

.pop-countdown-viewport[data-align='tl'] .sticker-scale-wrap {
  transform-origin: top left;
}

.pop-countdown-viewport[data-align='center'] .sticker-scale-wrap {
  transform-origin: center center;
}

.sticker-stage {
  position: relative;
  padding: 52px 46px 32px 50px;
  will-change: transform;
  animation: sticker-float 4.8s ease-in-out infinite;
}

@keyframes sticker-float {
  0%,
  100% {
    transform: translateY(0) rotate(-0.9deg);
  }
  50% {
    transform: translateY(-7px) rotate(1.1deg);
  }
}

.sticker-diecut {
  position: relative;
  display: inline-flex;
  flex-direction: column;
  align-items: center;
}

/* 按外观样式显隐专属结构 */
.only-capsule,
.only-console,
.only-ticket,
.only-cloud,
.only-window {
  display: none;
}

.pop-countdown-viewport[data-sticker-style='capsule'] .only-capsule {
  display: block;
}

.pop-countdown-viewport[data-sticker-style='console'] .only-console {
  display: flex;
}

.pop-countdown-viewport[data-sticker-style='console'] .only-console.is-block {
  display: block;
}

.pop-countdown-viewport[data-sticker-style='ticket'] .only-ticket {
  display: flex;
}

.pop-countdown-viewport[data-sticker-style='ticket'] .only-ticket.is-block {
  display: block;
}

.pop-countdown-viewport[data-sticker-style='cloud'] .only-cloud {
  display: block;
}

.pop-countdown-viewport[data-sticker-style='window'] .only-window {
  display: flex;
}

/* 公共数字与装饰 */
.main-shell {
  position: relative;
  z-index: 5;
}

.time-display {
  position: relative;
  z-index: 6;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 3px;
  line-height: 1;
  padding: 2px 4px;
}

.digit-slot {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 0.64em;
  height: 1.06em;
  font-size: 76px;
  font-weight: 700;
  --tilt: 0deg;
  --dy: 0px;
}

.digit-slot[data-pos='0'] {
  --tilt: -4.5deg;
  --dy: -2px;
}
.digit-slot[data-pos='1'] {
  --tilt: 3.2deg;
  --dy: 3px;
}
.digit-slot[data-pos='2'] {
  --tilt: -3.2deg;
  --dy: 2px;
}
.digit-slot[data-pos='3'] {
  --tilt: 4.2deg;
  --dy: -2px;
}
.digit-slot[data-pos='4'] {
  --tilt: -3.8deg;
  --dy: 2px;
}
.digit-slot[data-pos='5'] {
  --tilt: 3.6deg;
  --dy: -2px;
}

.digit-char {
  position: relative;
  display: inline-block;
  color: var(--white);
  -webkit-text-stroke: 12.5px var(--ink);
  paint-order: stroke fill;
  text-shadow:
    0 3px 0 var(--ink),
    2px 4px 0 var(--ink);
  transform: translateY(var(--dy)) rotate(var(--tilt));
  transform-origin: 50% 62%;
  will-change: transform;
}

.digit-char::before {
  content: attr(data-char);
  position: absolute;
  inset: 0;
  z-index: -1;
  color: var(--ink);
  -webkit-text-stroke: 12.5px var(--ink);
  paint-order: stroke fill;
  transform: translate(2.5px, 6px);
}

.digit-char::after {
  content: attr(data-char);
  position: absolute;
  inset: 0;
  z-index: 2;
  color: var(--digit-sheen);
  -webkit-text-stroke: 0;
  text-shadow: none;
  clip-path: inset(68% 0 0 0);
  pointer-events: none;
}

.digit-char.is-pop {
  animation: digit-jelly 480ms cubic-bezier(0.34, 1.56, 0.64, 1);
}

@keyframes digit-jelly {
  0% {
    transform: translateY(var(--dy)) rotate(var(--tilt)) scale(1, 1);
  }
  20% {
    transform: translateY(calc(var(--dy) + 5px)) rotate(calc(var(--tilt) * 1.25)) scale(1.24, 0.76);
  }
  48% {
    transform: translateY(calc(var(--dy) - 9px)) rotate(calc(var(--tilt) * 0.75)) scale(0.86, 1.18);
  }
  74% {
    transform: translateY(calc(var(--dy) + 2px)) rotate(calc(var(--tilt) * 1.06)) scale(1.07, 0.94);
  }
  100% {
    transform: translateY(var(--dy)) rotate(var(--tilt)) scale(1, 1);
  }
}

.colon-slot {
  position: relative;
  display: inline-flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 11px;
  width: 24px;
  margin: 0 2px;
  transform: rotate(-2deg) translateY(-1px);
}

.colon-dot {
  width: 14px;
  height: 14px;
  border-radius: 50%;
  background: var(--colon-dot-1);
  border: 4.5px solid var(--ink);
  box-shadow:
    2px 3.5px 0 var(--ink),
    inset 0 2.5px 0 rgba(255, 255, 255, 0.85);
  animation: colon-beat 1s cubic-bezier(0.34, 1.56, 0.64, 1) infinite;
}

.colon-dot:last-child {
  background: var(--colon-dot-2);
  animation-delay: 0.14s;
}

@keyframes colon-beat {
  0%,
  100% {
    transform: scale(1);
  }
  25% {
    transform: scale(1.18, 0.88);
  }
  52% {
    transform: scale(0.92, 1.12);
  }
}

.maintenance-banner {
  font-size: 32px;
  font-weight: 700;
  letter-spacing: 0.06em;
  color: var(--white);
  -webkit-text-stroke: 8px var(--ink);
  paint-order: stroke fill;
  text-shadow: 2px 4px 0 var(--ink);
  padding: 12px 10px 14px 10px;
  white-space: nowrap;
}

.deco-tr {
  position: absolute;
  top: -35px;
  right: -20px;
  width: 80px;
  height: 80px;
  z-index: 22;
  pointer-events: none;
  transform-origin: 48% 68%;
  animation: deco-tr-bob 3.5s ease-in-out infinite;
}

.deco-tr :deep(svg),
.deco-bl :deep(svg),
.sparkle--2 :deep(svg) {
  display: block;
  width: 100%;
  height: 100%;
  overflow: visible;
}

@keyframes deco-tr-bob {
  0%,
  100% {
    transform: rotate(10deg) scale(1);
  }
  50% {
    transform: rotate(17deg) scale(1.05);
  }
}

.deco-bl {
  position: absolute;
  left: -26px;
  bottom: 12px;
  width: 52px;
  height: 52px;
  z-index: 22;
  pointer-events: none;
  transform-origin: center center;
  animation: deco-bl-wiggle 3.1s ease-in-out infinite;
}

@keyframes deco-bl-wiggle {
  0%,
  100% {
    transform: rotate(-16deg) scale(1);
  }
  50% {
    transform: rotate(-8deg) scale(1.08);
  }
}

.sparkle {
  position: absolute;
  pointer-events: none;
  z-index: 24;
  transform-origin: center center;
}

.sparkle--1 {
  top: -28px;
  left: -10px;
  width: 38px;
  height: 38px;
  animation: star-twinkle-a 2.7s ease-in-out infinite;
}

.sparkle--2 {
  right: -25px;
  bottom: 5px;
  width: 32px;
  height: 32px;
  animation: star-twinkle-b 3.1s ease-in-out 0.5s infinite;
}

.sparkle--3 {
  left: -26px;
  bottom: -8px;
  width: 24px;
  height: 24px;
  animation: star-twinkle-a 2.3s ease-in-out 1.1s infinite;
}

.sparkle--4 {
  right: -30px;
  top: 40px;
  width: 22px;
  height: 22px;
  animation: star-twinkle-b 2.1s ease-in-out 0.25s infinite;
}

.sparkle--5 {
  top: -32px;
  left: 122px;
  width: 20px;
  height: 20px;
  animation: star-twinkle-a 2.9s ease-in-out 1.5s infinite;
}

@keyframes star-twinkle-a {
  0%,
  100% {
    transform: scale(0.84) rotate(-8deg);
    opacity: 0.92;
  }
  45% {
    transform: scale(1.16) rotate(12deg);
    opacity: 1;
  }
  75% {
    transform: scale(0.95) rotate(2deg);
    opacity: 0.96;
  }
}

@keyframes star-twinkle-b {
  0%,
  100% {
    transform: scale(1.12) rotate(12deg);
    opacity: 1;
  }
  50% {
    transform: scale(0.78) rotate(-14deg);
    opacity: 0.88;
  }
}

.sticker-diecut.is-done .sparkle {
  animation-duration: 1.3s;
}

.mascot-slot {
  position: absolute;
  top: -44px;
  left: -28px;
  z-index: 30;
  pointer-events: none;
  transform-origin: bottom center;
  animation: mascot-bob 3.4s ease-in-out infinite;
}

.mascot-slot[data-pos='tr'] {
  left: auto;
  right: -26px;
  top: -44px;
}

.mascot-img {
  display: block;
  max-width: 98px;
  max-height: 98px;
  width: auto;
  height: auto;
  object-fit: contain;
}

@keyframes mascot-bob {
  0%,
  100% {
    transform: rotate(-7deg) translateY(0);
  }
  50% {
    transform: rotate(-2deg) translateY(-5px);
  }
}

.sticker-diecut.has-mascot-tl .sparkle--1 {
  top: -36px;
  left: 162px;
  width: 26px;
  height: 26px;
}

.sticker-diecut.has-mascot-tr .deco-tr {
  opacity: 0;
}

.ribbon-text {
  display: inline-flex;
  align-items: baseline;
  gap: 0.28em;
  font-size: 23px;
  font-weight: 700;
  letter-spacing: 0.08em;
  line-height: 1.15;
  white-space: nowrap;
}

.ribbon-word {
  position: relative;
  display: inline-block;
  color: var(--white);
  -webkit-text-stroke: 6.5px var(--stroke-ribbon);
  paint-order: stroke fill;
  text-shadow:
    0 3px 0 var(--stroke-ribbon),
    2px 3.5px 0 var(--stroke-ribbon);
}

.ribbon-slashes {
  display: inline-flex;
  gap: 3px;
  flex-shrink: 0;
}

.ribbon-slash {
  width: 5px;
  height: 16px;
  border-radius: 4px;
  transform: skewX(-18deg);
}

.ribbon-slash--a {
  background: var(--slash-a);
}

.ribbon-slash--b {
  background: var(--slash-b);
}

.ribbon-gem {
  width: 15px;
  height: 15px;
  flex-shrink: 0;
  animation: gem-twinkle 2.4s ease-in-out infinite;
}

@keyframes gem-twinkle {
  0%,
  100% {
    transform: scale(1) rotate(0deg);
  }
  50% {
    transform: scale(1.22) rotate(16deg);
  }
}

/* ========================================================
   样式 1：capsule（波普胶囊）
   ======================================================== */
.pop-countdown-viewport[data-sticker-style='capsule'] .main-shell {
  transform: rotate(-3.2deg);
}

.capsule-offset-layer {
  position: absolute;
  inset: 0;
  transform: translate(9px, 10px);
  border-radius: 999px;
  background: var(--offset-bg);
  border: 5.5px solid var(--ink);
  z-index: 0;
  pointer-events: none;
}

.capsule-accent-tab {
  position: absolute;
  top: -15px;
  left: 48px;
  width: 56px;
  height: 26px;
  border-radius: 999px;
  background: var(--tab-bg);
  border: 5px solid var(--ink);
  transform: rotate(-7deg);
  z-index: 1;
  pointer-events: none;
  box-shadow: inset 0 4px 0 rgba(255, 255, 255, 0.65);
}

.pop-countdown-viewport[data-sticker-style='capsule'] .body-frame {
  position: relative;
  z-index: 2;
  min-width: 298px;
  padding: 18px 36px 29px 36px;
  border-radius: 999px;
  border: 5.5px solid var(--ink);
  background: var(--capsule-bg);
  box-shadow:
    inset 0 6px 0 var(--capsule-inset-top),
    inset 0 -8px 0 var(--capsule-inset-bottom);
  display: flex;
  align-items: center;
  justify-content: center;
}

.capsule-gloss {
  position: absolute;
  top: 8px;
  left: 26px;
  width: 86px;
  height: 30px;
  pointer-events: none;
  z-index: 3;
}

.pop-countdown-viewport[data-sticker-style='capsule'] .ribbon-wrap {
  position: relative;
  z-index: 18;
  margin-top: -22px;
  transform: rotate(2.3deg);
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.ribbon-tail {
  position: absolute;
  top: 50%;
  width: 38px;
  height: 38px;
  pointer-events: none;
  z-index: 0;
}

.ribbon-tail--left {
  left: -25px;
  transform: translateY(-38%) rotate(-9deg);
}

.ribbon-tail--right {
  right: -25px;
  transform: translateY(-38%) rotate(9deg) scaleX(-1);
}

.ribbon-offset {
  position: absolute;
  inset: 0;
  transform: translate(5px, 6px);
  border-radius: 18px;
  background: var(--ribbon-offset-bg);
  border: 4.5px solid var(--ink);
  z-index: 1;
  pointer-events: none;
}

.pop-countdown-viewport[data-sticker-style='capsule'] .ribbon-plate {
  position: relative;
  z-index: 2;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 7px 23px 8px 23px;
  border-radius: 18px;
  background: var(--ribbon-bg);
  border: 4.5px solid var(--ink);
  box-shadow:
    inset 0 2.5px 0 rgba(255, 255, 255, 0.2),
    inset 0 -3px 0 rgba(0, 0, 0, 0.34);
  transition: background 0.35s ease;
}

.pop-countdown-viewport[data-sticker-style='capsule'] .ribbon-plate::before {
  content: '';
  position: absolute;
  inset: 3px;
  border-radius: 12px;
  border: 2px dashed var(--ribbon-dash);
  pointer-events: none;
}

/* ========================================================
   样式 2：console（复古小掌机）
   ======================================================== */
.pop-countdown-viewport[data-sticker-style='console'] .main-shell {
  transform: rotate(-2.2deg);
}

.console-antenna {
  position: absolute;
  top: -28px;
  left: 36px;
  width: 96px;
  height: 34px;
  z-index: 1;
  pointer-events: none;
}

.console-offset {
  position: absolute;
  inset: 0;
  transform: translate(8px, 10px);
  border-radius: 34px;
  background: var(--offset-bg);
  border: 5.5px solid var(--ink);
  z-index: 0;
  pointer-events: none;
}

.pop-countdown-viewport[data-sticker-style='console'] .body-frame {
  position: relative;
  z-index: 2;
  min-width: 344px;
  padding: 16px 20px;
  border-radius: 34px;
  border: 5.5px solid var(--ink);
  background: linear-gradient(
    180deg,
    var(--primary-top) 0%,
    var(--primary-mid) 60%,
    var(--primary-bot) 100%
  );
  box-shadow:
    inset 0 6px 0 var(--capsule-inset-top),
    inset 0 -9px 0 var(--capsule-inset-bottom);
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 11px;
}

.console-top-bar {
  align-items: center;
  justify-content: space-between;
  padding: 0 8px;
}

.console-led-group {
  display: inline-flex;
  align-items: center;
  gap: 7px;
}

.console-led {
  width: 11px;
  height: 11px;
  border-radius: 50%;
  background: #8dff6a;
  border: 3px solid var(--ink);
  box-shadow: 0 0 8px rgba(141, 255, 106, 0.75);
  animation: led-blink 1.6s ease-in-out infinite;
}

@keyframes led-blink {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.45;
  }
}

.console-badge-txt {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.14em;
  color: var(--white);
  -webkit-text-stroke: 3.5px var(--ink);
  paint-order: stroke fill;
}

.console-speaker {
  display: inline-flex;
  gap: 4px;
}

.console-speaker i {
  display: block;
  width: 4px;
  height: 12px;
  border-radius: 4px;
  background: var(--ink);
  opacity: 0.65;
  transform: skewX(-20deg);
}

.pop-countdown-viewport[data-sticker-style='console'] .screen-bezel {
  position: relative;
  padding: 12px 24px 14px 24px;
  border-radius: 22px;
  border: 5px solid var(--ink);
  background:
    repeating-linear-gradient(0deg, var(--screen-grid) 0 2px, transparent 2px 6px), var(--screen-bg);
  box-shadow:
    inset 0 6px 0 rgba(0, 0, 0, 0.35),
    0 4px 0 rgba(255, 255, 255, 0.25);
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
}

.pop-countdown-viewport[data-sticker-style='console'] .screen-bezel::before {
  content: '';
  position: absolute;
  top: -20%;
  left: -12%;
  width: 44%;
  height: 140%;
  background: linear-gradient(90deg, transparent, rgba(255, 255, 255, 0.12), transparent);
  transform: rotate(18deg);
  pointer-events: none;
}

.pop-countdown-viewport[data-sticker-style='console'] .digit-slot {
  font-size: 68px;
}

.console-controls {
  align-items: center;
  justify-content: space-between;
  padding: 2px 10px 0 10px;
  gap: 12px;
}

.console-dpad {
  width: 34px;
  height: 34px;
  flex-shrink: 0;
}

.console-ab {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  flex-shrink: 0;
  transform: rotate(-12deg);
}

.console-btn {
  width: 19px;
  height: 19px;
  border-radius: 50%;
  border: 3.8px solid var(--ink);
  box-shadow:
    1.5px 2.5px 0 var(--ink),
    inset 0 2.5px 0 rgba(255, 255, 255, 0.65);
}

.console-btn--a {
  background: var(--accent-a);
}

.console-btn--b {
  background: var(--accent-b);
  transform: translateY(-5px);
}

.pop-countdown-viewport[data-sticker-style='console'] .ribbon-wrap {
  position: relative;
  z-index: 18;
  margin-top: -16px;
  transform: rotate(1.6deg);
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.pop-countdown-viewport[data-sticker-style='console'] .ribbon-plate {
  position: relative;
  z-index: 2;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 5px 18px 6px 18px;
  border-radius: 999px;
  background: var(--ribbon-bg);
  border: 4.5px solid var(--ink);
  box-shadow: 3px 4px 0 var(--ink);
}

.pop-countdown-viewport[data-sticker-style='console'] .ribbon-text {
  font-size: 19px;
}

.pop-countdown-viewport[data-sticker-style='console'] .deco-tr {
  top: -38px;
  right: -28px;
}

.pop-countdown-viewport[data-sticker-style='console'] .deco-bl {
  left: -30px;
  bottom: 24px;
}

.pop-countdown-viewport[data-sticker-style='console'] .sparkle--1 {
  top: -36px;
  left: -26px;
}

.pop-countdown-viewport[data-sticker-style='console'] .sparkle--5 {
  top: -38px;
  left: 168px;
}

/* ========================================================
   样式 3：ticket（演出入场券）
   ======================================================== */
.pop-countdown-viewport[data-sticker-style='ticket'] .main-shell {
  transform: rotate(-2.8deg);
}

.ticket-svg-bg {
  position: absolute;
  inset: -6px;
  width: calc(100% + 12px);
  height: calc(100% + 12px);
  z-index: 0;
  pointer-events: none;
  overflow: visible;
}

.pop-countdown-viewport[data-sticker-style='ticket'] .body-frame {
  position: relative;
  z-index: 2;
  min-width: 392px;
  padding: 16px 26px 20px 28px;
  display: flex;
  flex-direction: row;
  align-items: stretch;
  gap: 16px;
}

.ticket-main-col {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  flex: 1;
  gap: 4px;
}

.ticket-kicker {
  align-items: center;
  justify-content: space-between;
  width: 100%;
  padding: 0 8px 3px 8px;
  border-bottom: 2.5px dashed rgba(255, 255, 255, 0.55);
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.14em;
  color: var(--white);
  -webkit-text-stroke: 3.5px var(--ink);
  paint-order: stroke fill;
}

.pop-countdown-viewport[data-sticker-style='ticket'] .digit-slot {
  font-size: 70px;
}

.ticket-stub {
  flex-direction: column;
  align-items: center;
  justify-content: space-between;
  width: 68px;
  padding: 8px 6px 8px 14px;
  border-left: 3.5px dashed var(--ink);
  flex-shrink: 0;
}

.ticket-stub-tag {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.1em;
  color: var(--ink);
  background: var(--accent-a);
  border: 3px solid var(--ink);
  border-radius: 8px;
  padding: 2px 5px;
}

.ticket-barcode {
  width: 36px;
  height: 54px;
}

.pop-countdown-viewport[data-sticker-style='ticket'] .ribbon-wrap {
  position: relative;
  z-index: 18;
  margin-top: -18px;
  margin-right: 42px;
  transform: rotate(1.8deg);
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.pop-countdown-viewport[data-sticker-style='ticket'] .ribbon-plate {
  position: relative;
  z-index: 2;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 9px;
  padding: 6px 20px 7px 20px;
  border-radius: 12px;
  background: var(--ribbon-bg);
  border: 4.5px solid var(--ink);
  box-shadow: 4px 5px 0 var(--ink);
}

.pop-countdown-viewport[data-sticker-style='ticket'] .ribbon-text {
  font-size: 20px;
}

.pop-countdown-viewport[data-sticker-style='ticket'] .deco-tr {
  top: -36px;
  right: -18px;
}

.pop-countdown-viewport[data-sticker-style='ticket'] .deco-bl {
  left: -26px;
  bottom: -6px;
}

.pop-countdown-viewport[data-sticker-style='ticket'] .sparkle--3 {
  left: -32px;
  bottom: -24px;
}

/* ========================================================
   样式 4：cloud（蓬松大云朵）
   ======================================================== */
.pop-countdown-viewport[data-sticker-style='cloud'] .main-shell {
  transform: rotate(-1.8deg);
}

.cloud-svg-bg {
  position: absolute;
  inset: -34px -38px -30px -38px;
  width: calc(100% + 76px);
  height: calc(100% + 64px);
  z-index: 0;
  pointer-events: none;
  overflow: visible;
}

.pop-countdown-viewport[data-sticker-style='cloud'] .body-frame {
  position: relative;
  z-index: 2;
  min-width: 296px;
  padding: 26px 34px 28px 34px;
  display: flex;
  align-items: center;
  justify-content: center;
}

.pop-countdown-viewport[data-sticker-style='cloud'] .digit-slot {
  font-size: 74px;
}

.pop-countdown-viewport[data-sticker-style='cloud'] .ribbon-wrap {
  position: relative;
  z-index: 18;
  margin-top: -12px;
  transform: rotate(2.6deg);
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.pop-countdown-viewport[data-sticker-style='cloud'] .ribbon-plate {
  position: relative;
  z-index: 2;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 9px;
  padding: 7px 24px 8px 24px;
  border-radius: 999px;
  background: var(--ribbon-bg);
  border: 4.5px solid var(--ink);
  box-shadow:
    0 5px 0 var(--ink),
    inset 0 2.5px 0 rgba(255, 255, 255, 0.22);
}

.pop-countdown-viewport[data-sticker-style='cloud'] .ribbon-text {
  font-size: 21px;
}

.pop-countdown-viewport[data-sticker-style='cloud'] .deco-tr {
  top: -44px;
  right: -30px;
}

.pop-countdown-viewport[data-sticker-style='cloud'] .deco-bl {
  left: -40px;
  bottom: 4px;
}

.pop-countdown-viewport[data-sticker-style='cloud'] .sparkle--1 {
  top: -40px;
  left: -28px;
}

.pop-countdown-viewport[data-sticker-style='cloud'] .sparkle--2 {
  right: -40px;
  bottom: 0;
}

.pop-countdown-viewport[data-sticker-style='cloud'] .sparkle--4 {
  right: -48px;
  top: 38px;
}

.pop-countdown-viewport[data-sticker-style='cloud'] .sparkle--5 {
  top: -48px;
  left: 132px;
}

/* ========================================================
   样式 5：window（千禧可爱弹窗）
   ======================================================== */
.pop-countdown-viewport[data-sticker-style='window'] .main-shell {
  transform: rotate(-2deg);
}

.pop-countdown-viewport[data-sticker-style='window'] .sticker-diecut {
  align-items: stretch;
}

.window-offset {
  position: absolute;
  inset: 0;
  transform: translate(10px, 10px);
  border-radius: 22px;
  background: var(--offset-bg);
  border: 5.5px solid var(--ink);
  z-index: 0;
  pointer-events: none;
}

.pop-countdown-viewport[data-sticker-style='window'] .body-frame {
  position: relative;
  z-index: 2;
  min-width: 348px;
  border-radius: 22px;
  border: 5.5px solid var(--ink);
  background:
    linear-gradient(var(--window-grid) 1.5px, transparent 1.5px) 0 0 / 18px 18px,
    linear-gradient(90deg, var(--window-grid) 1.5px, transparent 1.5px) 0 0 / 18px 18px,
    var(--window-body);
  overflow: hidden;
  display: flex;
  flex-direction: column;
  align-items: stretch;
}

.window-titlebar {
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 9px 14px;
  background: linear-gradient(180deg, var(--primary-top) 0%, var(--primary-mid) 100%);
  border-bottom: 5px solid var(--ink);
  box-shadow: inset 0 4px 0 rgba(255, 255, 255, 0.45);
}

.window-dots {
  display: inline-flex;
  gap: 6px;
  flex-shrink: 0;
}

.window-dot {
  width: 13px;
  height: 13px;
  border-radius: 50%;
  border: 3.2px solid var(--ink);
}

.window-dot--1 {
  background: #ff6e91;
}

.window-dot--2 {
  background: #ffe066;
}

.window-dot--3 {
  background: #78dc6e;
}

.window-title-text {
  flex: 1;
  text-align: center;
  font-size: 18px;
  font-weight: 700;
  letter-spacing: 0.08em;
  color: var(--white);
  -webkit-text-stroke: 5.5px var(--ink);
  paint-order: stroke fill;
  text-shadow: 0 2.5px 0 var(--ink);
  white-space: nowrap;
}

.window-close-btn {
  width: 22px;
  height: 22px;
  border-radius: 7px;
  background: var(--white);
  border: 3.2px solid var(--ink);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 13px;
  font-weight: 900;
  color: var(--ink);
  line-height: 1;
  flex-shrink: 0;
  box-shadow: 1.5px 2px 0 var(--ink);
}

.pop-countdown-viewport[data-sticker-style='window'] .screen-bezel {
  padding: 16px 28px 10px 28px;
  display: flex;
  align-items: center;
  justify-content: center;
}

.pop-countdown-viewport[data-sticker-style='window'] .digit-slot {
  font-size: 74px;
}

.window-progress-row {
  align-items: center;
  gap: 10px;
  padding: 4px 20px 15px 20px;
}

.window-progress-track {
  position: relative;
  flex: 1;
  height: 18px;
  border-radius: 999px;
  background: rgba(67, 36, 46, 0.12);
  border: 3.8px solid var(--ink);
  overflow: hidden;
}

.window-progress-fill {
  height: 100%;
  border-radius: 999px;
  background:
    repeating-linear-gradient(-45deg, rgba(255, 255, 255, 0.34) 0 7px, transparent 7px 14px),
    linear-gradient(90deg, var(--primary-top) 0%, var(--primary-mid) 55%, var(--accent-b) 100%);
  transition: width 0.35s ease;
}

.window-progress-pct {
  font-size: 13px;
  font-weight: 700;
  color: var(--ink);
  min-width: 38px;
  text-align: right;
}

.pop-countdown-viewport[data-sticker-style='window'] .ribbon-wrap {
  display: none;
}

.pop-countdown-viewport[data-sticker-style='window'] .deco-tr {
  top: -48px;
  right: -36px;
  width: 70px;
  height: 70px;
}

.pop-countdown-viewport[data-sticker-style='window'] .deco-bl {
  left: -30px;
  bottom: -16px;
}

/* 归零欢庆态 */
.sticker-diecut.is-done .ribbon-plate {
  background: var(--ribbon-done-bg);
}

.sticker-diecut.is-done .ribbon-plate::before {
  border-color: rgba(255, 255, 255, 0.56);
}

.sticker-diecut.is-done .ribbon-offset {
  background: var(--ribbon-done-offset-bg);
}

.sticker-diecut.is-done .window-titlebar {
  background: var(--ribbon-done-bg);
}

.sticker-diecut.is-done .ribbon-wrap {
  animation: done-cheer 1.3s ease-in-out infinite;
}

@keyframes done-cheer {
  0%,
  100% {
    transform: rotate(2.3deg) scale(1);
  }
  50% {
    transform: rotate(1.1deg) scale(1.06);
  }
}
</style>
