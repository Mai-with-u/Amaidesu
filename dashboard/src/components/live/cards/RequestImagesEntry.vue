<!-- 请求图片入口胶囊：批量统计里 image_count > 0 的请求才渲染，点击弹出
     弹层懒取该次请求实际挂载的图片（缩略图点击进全屏查看器，可左右切换） -->
<script setup lang="ts">
import { computed } from 'vue';
import { useRequestImages } from '@/composables/live/useRequestImages';

const props = defineProps<{
  /** LLM 请求指针（无指针不渲染） */
  requestId?: string;
  /** 该次请求挂载的图片数（无值或 0 不渲染） */
  imageCount?: number;
}>();

const hasImages = computed(() => Boolean(props.requestId) && (props.imageCount ?? 0) > 0);

const { loading, images, errorText, ensureImages } = useRequestImages();

function onShow(): void {
  if (props.requestId) void ensureImages(props.requestId);
}
</script>

<template>
  <el-popover v-if="hasImages" placement="top-start" :width="320" trigger="click" @show="onShow">
    <template #reference>
      <span class="d-pill d-pill--images" title="该次请求挂载的图片">图片 {{ imageCount }}</span>
    </template>
    <div v-if="loading" class="ri-state">图片加载中…</div>
    <div v-else-if="errorText" class="ri-state ri-state--error">{{ errorText }}</div>
    <div v-else class="ri-list">
      <el-image
        v-for="(src, index) in images"
        :key="index"
        class="ri-thumb"
        :src="src"
        fit="cover"
        :preview-src-list="images"
        :initial-index="index"
        preview-teleported
        hide-on-click-modal
      />
      <span v-if="images.length === 0" class="ri-state">该请求无图片</span>
    </div>
  </el-popover>
</template>

<style scoped>
/* 缩略图：fit 裁剪 + 限宽，多图横排可换行 */
.ri-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.ri-thumb {
  width: 88px;
  height: 66px;
  border-radius: var(--radius-sm);
  cursor: zoom-in;
}
.ri-state {
  font-size: 12px;
  color: var(--text-secondary);
}
.ri-state--error {
  color: var(--color-danger);
}
</style>
