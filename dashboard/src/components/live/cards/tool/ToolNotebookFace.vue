<!-- minecraft_notebook 专用卡面（工作笔记 write）：头行跟变更摘要（+N −N 行计数），
     正文默认展开——IDE / Code Agent 形态的行 diff，修改行成对显示（先旧行后新行，
     行内字符级片段标出真正变化的部分），增删语义由整行浅底承载、文字保持主色，
     未变行次要色无底；约 10 行以上钳制 + 展开开关。片段 span 相邻拼接（不引入
     空白），拼起来就是原行文本。compact（观众视角）不渲染正文。
     解析守卫在注册表 match：失败卡与缺 prev 快照的历史事件走通用卡面 -->
<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue';
import { notebookChangeSummary, notebookWriteSummary } from '@/utils/liveTools';
import type { DiffRow, NotebookWriteSummary } from '@/utils/liveTools';
import { useTimelineCardHost } from '../context';
import type { CardProps } from '../registry';
import ToolCardShell from './ToolCardShell.vue';

const props = defineProps<CardProps>();

const host = useTimelineCardHost();

/** 卡面取值：能进本卡面即 match 已判定 write 入参与 prev 快照齐备 */
const notebook = computed<NotebookWriteSummary>(
  () => notebookWriteSummary(props.entry.detail?.args, props.entry.detail?.result)!,
);

/** notebook diff 行的渲染类：行类型打底；相邻的底色行贴合成一整块，圆角只落在
 *  块的首尾行（is-rounded-top / is-rounded-bottom，中间行方角保证块内无缝）；
 *  配对行额外标 is-paired，供行内变化片段的第二档深底样式作用域 */
function diffRowClasses(rows: DiffRow[], index: number): Record<string, boolean> {
  const row = rows[index];
  const colored = row.kind !== 'same';
  const prev = index > 0 ? rows[index - 1] : undefined;
  const next = index < rows.length - 1 ? rows[index + 1] : undefined;
  const prevColored = prev != null && prev.kind !== 'same';
  const nextColored = next != null && next.kind !== 'same';
  return {
    [`is-${row.kind}`]: true,
    'is-paired': row.paired,
    'is-rounded-top': colored && !prevColored,
    'is-rounded-bottom': colored && !nextColored,
  };
}

// diff 正文的钳制/量测/展开：与 delegate 指令行同构（收起约 10 行，展开开关放开）
const notebookExpanded = ref(false);
const notebookOverflow = ref(false);
const notebookDiffEl = ref<HTMLElement | null>(null);

function measureNotebookOverflow(): void {
  const el = notebookDiffEl.value;
  notebookOverflow.value = el != null && el.scrollHeight > el.clientHeight + 1;
}

function toggleNotebookExpand(): void {
  notebookExpanded.value = !notebookExpanded.value;
}

// 溢出量测依赖钳制样式已生效：挂载后与覆盖内容变化后各测一次
onMounted(() => nextTick(measureNotebookOverflow));
watch(notebook, () => {
  notebookExpanded.value = false;
  nextTick(measureNotebookOverflow);
});
</script>

<template>
  <ToolCardShell :entry="entry" :now-ms="nowMs">
    <!-- 头行变更摘要小段（+N −N 行计数），与徽标同一 compact 口径（观众视角不渲染） -->
    <template #head-extra>
      <span v-if="!host.compact" class="workdoc-summary">
        {{ notebookChangeSummary(notebook) }}
      </span>
    </template>
    <div v-if="!host.compact" class="workdoc-body">
      <div ref="notebookDiffEl" class="notebook-diff" :class="{ 'is-clamped': !notebookExpanded }">
        <p
          v-for="(row, i) in notebook.rows"
          :key="i"
          class="diff-line"
          :class="diffRowClasses(notebook.rows, i)"
        >
          <span class="diff-mark">{{
            row.kind === 'added' ? '+' : row.kind === 'removed' ? '−' : ' '
          }}</span>
          <span class="diff-text"
            ><span v-for="(seg, k) in row.segments" :key="k" :class="`diff-seg-${seg.type}`">{{
              seg.text
            }}</span></span
          >
        </p>
      </div>
      <button
        v-if="notebookOverflow"
        type="button"
        class="workdoc-toggle"
        :title="notebookExpanded ? '收起' : '展开全文'"
        @click.stop="toggleNotebookExpand"
      >
        {{ notebookExpanded ? '收起 ▴' : '展开 ▾' }}
      </button>
    </div>
  </ToolCardShell>
</template>

<style scoped src="./toolWorkdoc.css"></style>
