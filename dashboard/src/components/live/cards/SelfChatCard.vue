<!-- 游戏公屏自发言卡：她自己发到游戏公屏的一句话（公屏 chat 的 execute
     工具结果在 liveFeed 转换而来，不渲染工具卡）。
     版式是 ChatBubbleCard 的镜像形态：头像在右、气泡靠右，与玩家公屏消息
     的左头像气泡分侧，一眼区分"她说的"与"别人说的"；配色用绿色语义族
     （--color-tool，与发言卡"绿=说出来了"同语义），区别于玩家公屏消息的粉。
     根类沿用 chat 家族名：FeedTimeline 的紧凑档/窄屏覆盖按 .chat 命中，
     自发言气泡照常收窄，不额外开例外。 -->
<script setup lang="ts">
import { formatTimeHMS } from '@/utils/format';
import type { CardProps } from './registry';

defineProps<CardProps>();
</script>

<template>
  <div class="chat chat--self_chat">
    <div class="bubble">
      <div class="bubble-head">
        <span class="who" :title="entry.actor">{{ entry.actor }}</span>
        <span v-if="entry.badge" class="chip">{{ entry.badge }}</span>
        <span class="grow" />
        <time class="stamp mono">{{ formatTimeHMS(entry.tsMs) }}</time>
      </div>
      <p class="say">{{ entry.text }}</p>
    </div>
    <span class="avatar" aria-hidden="true">{{ entry.initial }}</span>
  </div>
</template>

<style scoped>
/* 镜像：DOM 顺序仍是气泡在前、头像在后，靠 row-reverse 把头像排到右侧；
   align-self 让整行贴时间线右缘（父级 feed-row 是纵向 flex）。
   display:flex 必须自带——ChatBubbleCard 的 .chat 是 scoped 样式，不会作用到本卡 */
.chat--self_chat {
  display: flex;
  flex-direction: row-reverse;
  align-self: flex-end;
  align-items: flex-start;
  gap: 10px;
  max-width: 82%;
}

.chat--self_chat .avatar {
  width: 28px;
  height: 28px;
  flex-shrink: 0;
  border-radius: 50%;
  display: grid;
  place-items: center;
  font-size: 11px;
  font-weight: 700;
  background: var(--color-tool-bg);
  border: 1px solid var(--color-tool);
  color: var(--color-tool);
  box-shadow: 0 0 0 3px var(--bg-card);
  z-index: 1;
}

/* 圆角与玩家泡镜像对称：头像在右，小角落在右上 */
.chat--self_chat .bubble {
  flex: 1;
  min-width: 0;
  padding: 7px 12px;
  border-radius: 12px 4px 12px 12px;
  background: var(--color-tool-bg);
  border-right: 2px solid var(--color-tool);
}

.chat--self_chat .bubble-head {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 2px;
}

.chat--self_chat .who {
  font-size: 11px;
  font-weight: 600;
  color: var(--color-tool);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 220px;
}

.chat--self_chat .say {
  margin: 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-regular);
  white-space: pre-wrap;
  word-break: break-word;
}
</style>
