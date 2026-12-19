<template>
  <section class="rv-panel" aria-label="场内事件">
    <div class="rv-panel-title">场内事件 <span class="game-sub">类型筛选 + 文本搜索</span></div>
    <div class="game-chips">
      <button
        class="game-chip"
        :class="{ 'is-on': activeType === null }"
        type="button"
        @click="activeType = null"
      >
        全部 <span class="game-chip-n">{{ game.total }}</span>
      </button>
      <button
        v-for="(count, type) in game.by_type"
        :key="type"
        class="game-chip"
        :class="{ 'is-on': activeType === type }"
        type="button"
        @click="activeType = activeType === type ? null : type"
      >
        {{ type }} <span class="game-chip-n">{{ count }}</span>
      </button>
    </div>
    <el-input
      v-model="searchText"
      class="game-search"
      placeholder="搜索事件内容"
      clearable
      size="small"
    />
    <ul class="game-items">
      <li v-for="(item, i) in filteredItems" :key="i" class="game-item">
        <span class="rv-mono game-time">{{ formatTimeHMS(item.timestamp_ms) }}</span>
        <span class="game-type">{{ item.event_type }}</span>
        <span class="game-msg">{{ item.message }}</span>
        <router-link class="rv-link game-jump" :to="jumpLink(item.timestamp_ms)"
          >跳转 →</router-link
        >
      </li>
    </ul>
    <p v-if="!filteredItems.length" class="rv-note">无匹配事件</p>
    <p v-if="game.truncated" class="rv-note">
      明细仅显示最近 {{ game.items.length }} 条（本场共 {{ game.total }} 条）
    </p>
  </section>
</template>

<script setup lang="ts">
/**
 * 场内事件面板：类型 chips 即计数筛选（点选切换）+ 文本搜索 + 限高滚动列表，
 * 逐条锚定跳转回看（/live?session=&at=）。计数 chips 来自聚合的 by_type；
 * 后端明细有返回上限（truncated 标记时保留"最近 N 条"披露）。
 */
import { computed, ref } from 'vue';
import type { ReviewGameEventItem } from '@/types/review';
import { formatTimeHMS } from '@/utils/format';
import { consoleReplayLink } from '@/utils/sessionReview';

const props = defineProps<{
  /** 场内游戏事件聚合（读 by_type/items/truncated/total） */
  game: {
    total: number;
    by_type: Record<string, number>;
    items: ReviewGameEventItem[];
    truncated: boolean;
  };
  /** 明细归属的场次 id（逐条跳转的回看目标） */
  sessionId: number;
}>();

/** 当前选中的事件类型（null=全部） */
const activeType = ref<string | null>(null);
/** 事件内容文本搜索词 */
const searchText = ref('');

const filteredItems = computed<ReviewGameEventItem[]>(() => {
  let items = props.game.items;
  if (activeType.value !== null) {
    items = items.filter(item => item.event_type === activeType.value);
  }
  const keyword = searchText.value.trim();
  if (keyword) {
    items = items.filter(item => item.message.includes(keyword));
  }
  return items;
});

function jumpLink(atMs: number): string {
  return consoleReplayLink(props.sessionId, atMs);
}
</script>

<style scoped>
.game-sub {
  font-size: 12px;
  font-weight: 400;
  color: var(--text-secondary);
}

.game-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 8px;
}

.game-chip {
  font: inherit;
  font-size: 12px;
  padding: 2px 10px;
  border-radius: 99px;
  border: 1px solid var(--border-color-light);
  color: var(--text-secondary);
  background: transparent;
  cursor: pointer;
}

.game-chip.is-on {
  background: var(--color-primary-bg);
  border-color: var(--color-primary);
  color: var(--color-primary);
}

.game-chip-n {
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}

.game-search {
  margin-bottom: 8px;
}

.game-items {
  list-style: none;
  margin: 0;
  padding: 0;
  max-height: 330px;
  overflow-y: auto;
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
}

.game-item {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 6px 10px;
  border-bottom: 1px solid var(--border-color-light);
  font-size: 13px;
}

.game-item:last-child {
  border-bottom: none;
}

.game-time {
  color: var(--text-secondary);
  font-size: 12px;
  flex-shrink: 0;
}

.game-type {
  flex-shrink: 0;
  font-size: 11px;
  border: 1px solid var(--border-color-light);
  border-radius: 4px;
  padding: 0 5px;
  color: var(--text-secondary);
}

.game-msg {
  flex: 1;
  min-width: 0;
}

.game-jump {
  flex-shrink: 0;
  font-size: 12px;
}
</style>
