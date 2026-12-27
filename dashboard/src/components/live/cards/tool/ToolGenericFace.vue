<!-- 工具卡的通用卡面（注册表显式回退项）：头行默认徽标 + 参数药丸（超宽截断，
     完整参数在载荷区）或纯文本正文；正文行兜底展示条目 note（失败卡的错误文本
     走这里）。所有专用卡面的判定全不中时落到本卡面 -->
<script setup lang="ts">
import type { CardProps } from '../registry';
import ToolCardShell from './ToolCardShell.vue';

defineProps<CardProps>();
</script>

<template>
  <ToolCardShell :entry="entry" :now-ms="nowMs">
    <template #head-extra>
      <!-- 参数药丸并入头行：超宽整体截断，完整参数在载荷区；入参为空时回退纯文本正文 -->
      <div v-if="entry.argPills.length > 0" class="act-args">
        <span v-for="pill in entry.argPills" :key="pill.key" class="arg-pill">
          <span class="arg-key">{{ pill.key }}</span>
          <span class="arg-value">{{ pill.value }}</span>
        </span>
      </div>
      <p v-else-if="entry.text" class="act-text">{{ entry.text }}</p>
    </template>
    <p v-if="entry.note" class="act-note">{{ entry.note }}</p>
  </ToolCardShell>
</template>

<style scoped>
/* 工具卡正文（无药丸时的回退文本）并入头行：超宽截断，全文在载荷区 */
.act.is-tool-neutral .act-text {
  flex: 0 1 auto;
  min-width: 0;
  margin: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
/* 参数药丸并入头行：单行不换行，容器截断超宽部分——入参轮廓一眼可扫，全文在载荷区 */
.act-args {
  display: flex;
  flex-wrap: nowrap;
  gap: 4px;
  /* 药丸区是头行里的可让出部分：先压缩药丸，工具名与时间戳不被挤占 */
  flex: 1 1 0;
  min-width: 0;
  overflow: hidden;
}
.arg-pill {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  flex: none;
  max-width: 100%;
  padding: 1px 8px;
  border-radius: var(--radius-sm);
  background: var(--bg-active);
  border: 1px solid var(--border-color-light);
  font-size: 11px;
  line-height: 1.7;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.arg-key {
  flex-shrink: 0;
  font-size: 11px;
  color: var(--text-secondary);
}
.arg-key::after {
  content: '·';
  margin-left: 6px;
  color: var(--text-secondary);
}
.arg-value {
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 36ch;
}
</style>
