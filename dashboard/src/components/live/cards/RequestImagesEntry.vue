<!-- 请求图片入口胶囊：批量统计里 image_count > 0 的请求才渲染。胶囊内内嵌首图
     缩略（缩略端点字节流，lazy 懒加载；加载失败退化纯文本），点击弹出弹层懒取
     该次请求实际挂载的图片（缩略图点击进全屏查看器，可左右切换） -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { requestImageThumbnailUrl } from '@/api';
import { useRequestImages } from '@/composables/live/useRequestImages';

const props = withDefaults(
  defineProps<{
    /** LLM 请求指针（无指针不渲染） */
    requestId?: string;
    /** 该次请求挂载的图片数（无值或 0 不渲染） */
    imageCount?: number;
    /** 胶囊文案主体：决策语境传「决策时视角」，与"响应里带了图"区分开 */
    label?: string;
  }>(),
  { requestId: undefined, imageCount: 0, label: '图片' },
);

const hasImages = computed(() => Boolean(props.requestId) && (props.imageCount ?? 0) > 0);

const { loading, images, errorText, ensureImages } = useRequestImages();

/** 内联缩略图加载失败（含 404 过保留期）只隐藏图，胶囊退化为纯文本不破图 */
const thumbFailed = ref(false);
const thumbnailUrl = computed(() =>
  props.requestId ? requestImageThumbnailUrl(props.requestId) : '',
);

// 卡片实例被复用换指针时重置降级态，让新指针的缩略图重新尝试加载
watch(
  () => props.requestId,
  () => {
    thumbFailed.value = false;
  },
);

/** 悬停提示：默认文案讲图片来源；决策语境点明"这是做决定时看到的画面"，防误读 */
const pillTitle = computed(() =>
  props.label === '图片' ? '该次请求挂载的图片' : '做该决定时模型看到的画面',
);

function onShow(): void {
  if (props.requestId) void ensureImages(props.requestId);
}
</script>

<template>
  <el-popover v-if="hasImages" placement="top-start" :width="320" trigger="click" @show="onShow">
    <template #reference>
      <span class="d-pill d-pill--images" :title="pillTitle">
        <el-image
          v-if="!thumbFailed"
          :key="requestId"
          class="d-pill-thumb"
          :src="thumbnailUrl"
          fit="cover"
          lazy
          @error="thumbFailed = true"
        />
        {{ label }} {{ imageCount }}
      </span>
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
/* 胶囊内首图缩略：比同级统计胶囊高，扫时间线时不用点开就能看到每步视角 */
.d-pill--images {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.d-pill-thumb {
  width: 48px;
  height: 32px;
  border-radius: var(--radius-sm);
  flex-shrink: 0;
}
/* 弹层缩略图：fit 裁剪 + 限宽，多图横排可换行 */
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
