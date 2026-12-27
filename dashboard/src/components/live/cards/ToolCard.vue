<!-- 工具调用卡（tool.result.*）：tool 家族的分发器。
     外层时间线注册表（./registry.ts）的 tool 槽位指向本组件；本组件按 tool 家族
     第二层注册表（./tool/registry.ts）的 match 谓词解析出专用卡面并渲染，全部
     谓词不中（含失败卡与旧事件）时显式落到注册表的通用回退卡面
     TOOL_FACE_FALLBACK。卡面公共骨架（中性底、头行、载荷折叠区）在
     tool/ToolCardShell.vue；新增专用卡面写卡面组件 + 在 tool/registry.ts 注册
     一行即可，本文件不用动 -->
<script setup lang="ts">
import { computed } from 'vue';
import type { CardProps } from './registry';
import { TOOL_FACE_FALLBACK, TOOL_FACE_REGISTRY, resolveToolFaceKind } from './tool/registry';

const props = defineProps<CardProps>();

/** 分发结果：专用卡面组件，或注册表显式回退的通用卡面组件 */
const face = computed(() => {
  const kind = resolveToolFaceKind(props.entry);
  return kind ? TOOL_FACE_REGISTRY[kind].component : TOOL_FACE_FALLBACK.component;
});
</script>

<template>
  <component :is="face" :entry="entry" :now-ms="nowMs" />
</template>
