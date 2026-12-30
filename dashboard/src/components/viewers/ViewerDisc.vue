<template>
  <span class="viewer-disc" :class="`disc-h${viewerId % 5}`" :style="discSize">
    <!-- referrerpolicy 去来源加载：B站图床对带来源 Referer 的外站请求返回 403，不带才放行 -->
    <img
      v-if="avatarUrl && !avatarFailed"
      class="disc-img"
      :src="avatarUrl"
      :alt="userName"
      referrerpolicy="no-referrer"
      @error="avatarFailed = true"
    />
    <template v-else>{{ discChar }}</template>
  </span>
</template>

<script setup lang="ts">
/**
 * 观众圆徽（实色语义底 + 首字/头像图）：名册人卡与档案页头共用的身份视觉。
 *
 * 底色按观众 ID 从语义色板五组轮转（同一位观众颜色稳定）；文字色取
 * --text-inverse（浅色主题为白、深色主题为近黑），实色底上两主题都可读。
 * 有头像图床链接时铺满圆徽，加载失败只记在本实例、回退首字不再重试。
 */
import { computed, ref } from 'vue';

const props = withDefaults(
  defineProps<{
    /** 内部观众 ID：决定底色轮转 */
    viewerId: number;
    userName: string;
    /** 头像图床 URL；空串表示未采集到，直接显示首字 */
    avatarUrl?: string;
    /** 圆徽直径（像素） */
    size?: number;
  }>(),
  { avatarUrl: '', size: 36 },
);

const avatarFailed = ref(false);

// 直径与字号随 size 缩放（36→14px、40→16px），首字始终居中
const discSize = computed(() => ({
  width: `${props.size}px`,
  height: `${props.size}px`,
  fontSize: `${Math.round(props.size * 0.4)}px`,
}));

// 圆徽取昵称首字（按码点切，兼容 emoji 昵称）；未留名用问号
const discChar = computed(() => {
  const first = Array.from((props.userName || '').trim())[0];
  return first ?? '？';
});
</script>

<style scoped>
.viewer-disc {
  display: grid;
  place-items: center;
  flex-shrink: 0;
  border-radius: 50%;
  overflow: hidden;
  font-weight: 700;
  color: var(--text-inverse);
}

/* 五组实色底：语义本色直接做底（取 --color-* token） */
.disc-h0 {
  background: var(--color-primary);
}
.disc-h1 {
  background: var(--color-success);
}
.disc-h2 {
  background: var(--color-warning);
}
.disc-h3 {
  background: var(--color-danger);
}
.disc-h4 {
  background: var(--color-critical);
}

/* 头像图铺满圆徽（object-fit 防拉伸变形）；加载失败时 img 不渲染，露出首字 */
.disc-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}
</style>
