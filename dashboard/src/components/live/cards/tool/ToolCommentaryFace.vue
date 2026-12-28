<!-- framework_commentary 专用卡面（游戏 Agent 主控期向主播提交解说素材）：
     徽标按受理回执显示已播出/已记录·节流等同义，正文为解说摘要全文
     （2 行钳制 + 展开开关），行内前缀纠偏/急标记（次要色小字，与派活卡的
     排队说明同档）。解析守卫在注册表 match：失败卡与摘要/受理态解析不出的
     旧事件走通用卡面 -->
<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue';
import { frameworkCommentaryBadge, frameworkCommentarySummary } from '@/utils/liveTools';
import type { FrameworkCommentarySummary } from '@/utils/liveTools';
import { useTimelineCardHost } from '../context';
import type { CardProps } from '../registry';
import ToolCardShell from './ToolCardShell.vue';

const props = defineProps<CardProps>();

const host = useTimelineCardHost();

/** 卡面取值：能进本卡面即 match 已判定摘要非空且受理态可解析 */
const commentary = computed<FrameworkCommentarySummary>(() =>
  frameworkCommentarySummary(props.entry.detail?.args, props.entry.detail?.result),
);

/** 状态徽标：按受理回执语义显示已播出/已记录·节流等（映射集中在 liveFeed） */
const commentaryBadge = computed(() =>
  frameworkCommentaryBadge(props.entry.detail?.args, props.entry.detail?.result),
);

// 摘要行的钳制/量测/展开与 delegate 指令行同构，独立一套卡实例自持的展开状态
const commentaryExpanded = ref(false);
const commentaryOverflow = ref(false);
const commentaryLinesEl = ref<HTMLElement[]>([]);

function setCommentaryLineEl(el: unknown): void {
  if (el instanceof HTMLElement && !commentaryLinesEl.value.includes(el)) {
    commentaryLinesEl.value.push(el);
  }
}

function measureCommentaryOverflow(): void {
  commentaryOverflow.value = commentaryLinesEl.value.some(
    el => el != null && el.scrollHeight > el.clientHeight + 1,
  );
}

function toggleCommentaryExpand(): void {
  commentaryExpanded.value = !commentaryExpanded.value;
}

// 溢出量测依赖钳制样式已生效：挂载后与摘要变化后各测一次
onMounted(() => nextTick(measureCommentaryOverflow));
watch(commentary, () => {
  commentaryExpanded.value = false;
  commentaryLinesEl.value = [];
  nextTick(measureCommentaryOverflow);
});
</script>

<template>
  <ToolCardShell :entry="entry" :now-ms="nowMs" :default-badge="false">
    <!-- 状态徽标：按受理回执显示已播出/已记录·节流等语义（绿色成功样式） -->
    <template #head-extra>
      <span v-if="!host.compact && commentaryBadge" class="act-badge is-success-badge">
        {{ commentaryBadge }}
      </span>
    </template>
    <!-- 正文：解说摘要全文默认展示（2 行钳制 + 展开开关），
         行内前缀纠偏/急标记（次要色小字，与排队说明同档） -->
    <div class="commentary-body">
      <p
        :ref="el => setCommentaryLineEl(el)"
        class="commentary-line"
        :class="{ 'is-clamped': !commentaryExpanded }"
      >
        <span v-if="commentary.correction" class="commentary-mark">纠偏</span>
        <span v-if="commentary.urgencyHigh" class="commentary-mark">急</span>
        <span class="commentary-text">{{ commentary.summary }}</span>
      </p>
      <!-- 推测段：随要点提交的还没查证的方向性猜想，次级色与摘要正文区分；
           未填或旧事件缺键时整块不渲染，不留空壳 -->
      <p v-if="commentary.speculation" class="commentary-speculation">
        <span class="commentary-mark">推测</span>
        <span>{{ commentary.speculation }}</span>
      </p>
      <button
        v-if="commentaryOverflow"
        type="button"
        class="commentary-toggle"
        :title="commentaryExpanded ? '收起' : '展开全文'"
        @click.stop="toggleCommentaryExpand"
      >
        {{ commentaryExpanded ? '收起 ▴' : '展开 ▾' }}
      </button>
    </div>
  </ToolCardShell>
</template>

<style scoped>
/* 摘要行自动换行，收起时 2 行钳制，展开开关放开；
   纠偏/急标记为行内次要色小字（视觉档次与派活卡的排队说明一致） */
.commentary-body {
  margin-top: 4px;
  min-width: 0;
}
.commentary-line {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-primary);
  word-break: break-word;
}
.commentary-line.is-clamped {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
/* 推测段：与摘要正文同字号但次级色，前缀"推测"标记复用纠偏/急标记样式 */
.commentary-speculation {
  margin: 2px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-secondary);
  word-break: break-word;
}
.commentary-mark {
  margin-right: 6px;
  font-size: 11px;
  color: var(--text-secondary);
}
.commentary-toggle {
  display: block;
  padding: 0;
  border: none;
  background: none;
  font: inherit;
  font-size: 11px;
  color: var(--text-secondary);
  text-align: left;
  cursor: pointer;
  user-select: none;
}
.commentary-toggle:hover {
  color: var(--text-primary);
}
</style>
