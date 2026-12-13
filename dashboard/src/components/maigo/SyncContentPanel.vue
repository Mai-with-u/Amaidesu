<template>
  <div class="maigo-content">
    <!-- 左列：内容源导航（场次为主轴，存档级内容与留档另列） -->
    <aside class="content-nav" aria-label="同步内容来源">
      <div class="nav-search">
        <el-input
          v-model="query"
          size="small"
          clearable
          placeholder="搜索场次标题"
          aria-label="搜索场次标题"
        />
      </div>
      <div class="nav-list">
        <template v-if="sessionSources.length">
          <p class="nav-group">直播场次（{{ sessionSources.length }} 场 · 数字为该场条目数）</p>
          <button
            v-for="source in filteredSessions"
            :key="source.key"
            type="button"
            class="nav-row"
            :class="{ 'is-selected': source.key === selectedSourceKey }"
            @click="onSelect(source.key)"
          >
            <span class="nav-label">{{ source.label }}</span>
            <span class="nav-count">{{ source.count }}</span>
          </button>
          <p v-if="!filteredSessions.length" class="nav-empty">没有匹配的场次</p>
        </template>
        <template v-if="bucketSources.length">
          <p class="nav-group">跨场次内容</p>
          <button
            v-for="source in bucketSources"
            :key="source.key"
            type="button"
            class="nav-row"
            :class="{ 'is-selected': source.key === selectedSourceKey }"
            @click="onSelect(source.key)"
          >
            <span class="nav-label">{{ source.label }}</span>
            <span class="nav-count">{{ source.count }}</span>
          </button>
        </template>
        <template v-if="journalSources.length">
          <p class="nav-group">留档</p>
          <button
            v-for="source in journalSources"
            :key="source.key"
            type="button"
            class="nav-row"
            :class="{ 'is-selected': source.key === selectedSourceKey }"
            @click="onSelect(source.key)"
          >
            <span class="nav-label">{{ source.label }}</span>
            <span class="nav-count">{{ source.count }}</span>
          </button>
        </template>
        <p v-if="!sources.length" class="nav-empty">还没有已回填的内容</p>
      </div>
    </aside>

    <!-- 右栏：选中源的条目流 -->
    <main class="content-main" aria-label="同步内容明细">
      <header v-if="selectedSource" class="main-head">
        <div class="main-title-block">
          <h3 class="main-title">{{ selectedSource.label }}</h3>
          <span class="count-hint">{{ selectedSource.hint || '' }}</span>
        </div>
        <span v-if="cutoff" class="count-hint cutoff-hint">
          已截断：显示 {{ cutoff.shown }} / 共 {{ cutoff.total }} 条
        </span>
        <span v-else class="count-hint">{{ allEntries.length }} 条</span>
      </header>
      <!-- 明细读取失败按场提示：条目流（承诺/互动）仍有效，只补一条警告与重试入口 -->
      <el-alert
        v-if="detailError"
        type="warning"
        :closable="false"
        :title="detailError"
        class="detail-error-alert"
      >
        <el-button size="small" @click="onRetryDetail">重试</el-button>
      </el-alert>
      <div v-if="kindTabs.length > 1" class="kind-tabs" role="tablist" aria-label="按内容类别筛选">
        <button
          v-for="tab in kindTabs"
          :key="tab.kind"
          type="button"
          role="tab"
          class="kind-tab"
          :class="{ 'is-active': (activeKind || kindTabs[0].kind) === tab.kind }"
          :aria-selected="(activeKind || kindTabs[0].kind) === tab.kind"
          @click="onSelectKind(tab.kind)"
        >
          {{ tab.label }}
          <span class="kind-tab-count">{{ tab.count }}</span>
        </button>
      </div>
      <SyncEntryList
        :entries="entries"
        :loading="loading"
        :error="loadError"
        :expanded="expanded"
        :empty-text="emptyText"
        @retry="onRetry"
        @expand="expanded = true"
      />
    </main>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import SyncEntryList from '@/components/maigo/SyncEntryList.vue';
import type { MaigoContentState } from '@/composables/useMaigoContent';
import type { SyncEntryKind } from '@/types/maigoSync';

const props = defineProps<{ content: MaigoContentState }>();

const {
  loading,
  loadError,
  sources,
  selectedSourceKey,
  selectedSource,
  entries,
  allEntries,
  selectedSourceCutoff,
  kindTabs,
  activeKind,
  detailError,
  retryDetail,
  selectSource,
  selectKind,
  refresh,
} = props.content;

const cutoff = selectedSourceCutoff;

const query = ref('');
const expanded = ref(false);

/** 切源时回到未展开状态（否则新源只显示残留的前 120 条） */
watch(selectedSourceKey, () => {
  expanded.value = false;
});

const sessionSources = computed(() => sources.value.filter(s => s.group === 'session'));
const bucketSources = computed(() => sources.value.filter(s => s.group === 'bucket'));
const journalSources = computed(() => sources.value.filter(s => s.group === 'journal'));

const filteredSessions = computed(() => {
  const keyword = query.value.trim().toLowerCase();
  if (!keyword) return sessionSources.value;
  return sessionSources.value.filter(s => s.label.toLowerCase().includes(keyword));
});

const emptyText = computed(() => {
  if (selectedSource.value?.group === 'journal')
    return '这里还没有留档（只覆盖留档上线之后的同步）';
  return '这个源下没有内容';
});

function onSelect(key: string): void {
  selectSource(key);
}

function onSelectKind(kind: SyncEntryKind): void {
  selectKind(kind);
}

function onRetry(): void {
  void refresh();
}

function onRetryDetail(): void {
  retryDetail();
}
</script>

<style scoped>
.maigo-content {
  display: grid;
  grid-template-columns: 260px minmax(0, 1fr);
  gap: var(--spacing-md);
  min-height: 520px;
}

.content-nav {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
  background: var(--bg-card);
  padding: var(--spacing-sm);
  min-width: 0;
}

.nav-search {
  flex: none;
}

.nav-list {
  overflow-y: auto;
  max-height: 560px;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.nav-group {
  margin: var(--spacing-sm) 0 2px;
  font-size: var(--text-2xs);
  color: var(--text-placeholder);
}

.nav-group:first-child {
  margin-top: 0;
}

.nav-row {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-sm);
  width: 100%;
  padding: 4px 6px;
  border: none;
  border-radius: var(--radius-sm);
  background: transparent;
  cursor: pointer;
  text-align: left;
  font-size: var(--text-sm);
  color: var(--text-regular);
}

.nav-row:hover {
  background: var(--bg-hover);
}

.nav-row.is-selected {
  background: var(--color-primary-bg);
  color: var(--color-primary);
  font-weight: 600;
}

.nav-label {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.nav-count {
  flex: none;
  font-family: var(--font-mono);
  font-size: var(--text-2xs);
  color: var(--text-placeholder);
}

.nav-row.is-selected .nav-count {
  color: var(--color-primary);
}

.nav-empty {
  margin: var(--spacing-xs) 0;
  font-size: var(--text-xs);
  color: var(--text-placeholder);
}

.content-main {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-sm);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg);
  background: var(--bg-card);
  padding: var(--spacing-md);
  min-width: 0;
}

.main-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--spacing-sm);
  padding-bottom: var(--spacing-sm);
  border-bottom: 1px solid var(--border-color-light);
}

.cutoff-hint {
  color: var(--text-placeholder);
}

.detail-error-alert {
  flex: none;
}

.kind-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: var(--spacing-xs);
  padding-bottom: var(--spacing-sm);
  border-bottom: 1px solid var(--border-color-light);
}

.kind-tab {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 8px;
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--text-regular);
  font-size: var(--text-xs);
  cursor: pointer;
}

.kind-tab:hover {
  background: var(--bg-hover);
}

.kind-tab.is-active {
  background: var(--color-primary-bg);
  border-color: var(--color-primary);
  color: var(--color-primary);
  font-weight: 600;
}

.kind-tab-count {
  font-family: var(--font-mono);
  font-size: var(--text-2xs);
  color: var(--text-placeholder);
}

.kind-tab.is-active .kind-tab-count {
  color: var(--color-primary);
}

.main-title-block {
  display: flex;
  align-items: baseline;
  gap: var(--spacing-sm);
  min-width: 0;
}

.main-title {
  margin: 0;
  font-size: var(--text-lg);
  font-weight: 600;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

@media (max-width: 900px) {
  .maigo-content {
    grid-template-columns: 1fr;
  }

  .nav-list {
    max-height: 220px;
  }
}
</style>
