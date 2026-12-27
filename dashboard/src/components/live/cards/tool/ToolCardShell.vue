<!-- 工具卡公共骨架：所有工具卡面（专用与通用）共用的外壳。
     中性底——状态由左边线色 + 徽标承载，避免高频工具行刷成警报墙；
     头行骨架 = 工具名 + 默认状态/来源徽标（专用卡面自带徽标时经 props 关闭）
     + 卡面增量（#head-extra 插槽）+ 载荷入口 + 轮次跳转 + 时间戳；
     正文插槽（默认插槽）由各卡面填充，尾部载荷折叠区（参数/结果 JSON 树）
     对所有卡面一致。props 沿用外层注册表的 CardProps（entry + nowMs），
     卡面组件透传即可 -->
<script setup lang="ts">
import { ref } from 'vue';
import { CopyDocument } from '@element-plus/icons-vue';
import VueJsonPretty from 'vue-json-pretty';
import 'vue-json-pretty/lib/styles.css';
import { formatTimeHMS } from '@/utils/format';
import { agentGroupOf } from '@/utils/liveFeed';
import { useTimelineCardHost } from '../context';
import type { CardProps } from '../registry';

withDefaults(
  defineProps<
    CardProps & {
      /** 头行默认状态徽标（成功/失败）：专用卡面自带状态徽标时关闭 */
      defaultBadge?: boolean;
      /** 头行默认来源徽标：专用卡面自带来源（如派活卡的目标 Agent）时关闭 */
      defaultSource?: boolean;
    }
  >(),
  { defaultBadge: true, defaultSource: true },
);

const host = useTimelineCardHost();

/** 载荷懒渲染：首次展开才挂载 JSON 树。声明在卡实例内——条目卸载即随实例回收，
 *  外壳无需再做展开集合的随列修剪 */
const payloadOpen = ref(false);

function togglePayload(): void {
  payloadOpen.value = !payloadOpen.value;
}

/** 工具卡的 detail 字段读取守卫——liveFeed.fromToolResult 总是写入 detail，但回看路径或老事件可能为 null */
function toolDetail(entry: CardProps['entry']): {
  args: unknown;
  result: unknown;
  error_message: string;
} {
  const detail = entry.detail;
  if (!detail) return { args: null, result: null, error_message: '' };
  return {
    args: detail.args ?? null,
    result: detail.result ?? null,
    error_message: typeof detail.error_message === 'string' ? detail.error_message : '',
  };
}

/** 折叠区可见性：args / result / error_message 任一非空即视为有可展示载荷 */
function hasToolDetail(entry: CardProps['entry']): boolean {
  const d = toolDetail(entry);
  return hasToolArgs(entry) || hasToolResult(entry) || (entry.failed && d.error_message.length > 0);
}
function hasPayloadValue(value: unknown): boolean {
  if (value === null || value === undefined) return false;
  if (typeof value === 'string') return value.length > 0;
  if (typeof value === 'object' && !Array.isArray(value)) return Object.keys(value).length > 0;
  return true;
}
function hasToolArgs(entry: CardProps['entry']): boolean {
  return hasPayloadValue(toolDetail(entry).args);
}
function hasToolResult(entry: CardProps['entry']): boolean {
  return hasPayloadValue(toolDetail(entry).result);
}
function toolErrorOf(entry: CardProps['entry']): string {
  return toolDetail(entry).error_message;
}

/** vue-json-pretty 的 data 仅接受 JSON 结构；事件 payload 来自线上数据用 JSON 往返归一化
 * （剥掉 undefined / 函数等非 JSON 值），避免直接强转掩盖真实脏数据。
 * 序列化结果按载荷对象引用缓存（WeakMap）：同一事件的 args/result 在缓冲区里引用稳定，
 * 列表每次重渲染不必对全量载荷重复 JSON 往返——高频流式更新下的主要 CPU 开销来源 */
type JsonData = string | number | boolean | null | JsonData[] | { [key: string]: JsonData };
const jsonDataCache = new WeakMap<object, JsonData>();
function toJsonData(value: unknown): JsonData {
  if (value === null || value === undefined) return null;
  if (typeof value !== 'object') return JSON.parse(JSON.stringify(value)) as JsonData;
  const cached = jsonDataCache.get(value);
  if (cached !== undefined) return cached;
  const parsed = JSON.parse(JSON.stringify(value)) as JsonData;
  jsonDataCache.set(value, parsed);
  return parsed;
}

/** 复制交互与 LLM 历史页一致：剪贴板写入格式化 JSON；循环引用等异常落兜底文本 */
async function copyJson(data: unknown): Promise<void> {
  let text = '';
  try {
    text = JSON.stringify(data, null, 2);
  } catch {
    text = '[不可序列化]';
  }
  await navigator.clipboard.writeText(text);
}
async function copyText(text: string): Promise<void> {
  await navigator.clipboard.writeText(text);
}
</script>

<template>
  <div
    class="act is-tool-neutral"
    :class="{
      'is-failed': entry.failed,
      'is-speak': entry.speak,
      'is-agent-streamer': agentGroupOf(entry) === 'streamer',
      'is-agent-game': agentGroupOf(entry) === 'game',
    }"
  >
    <div class="act-head">
      <span class="act-kind">工具调用</span>
      <code class="act-tool mono">{{ entry.actor }}</code>
      <!-- 默认状态徽标：成功/失败；失败照常显示，compact 下成功徽标隐藏。
           专用卡面自带状态徽标（如派活卡的已受理/已排队）时经 props 关闭 -->
      <span
        v-if="defaultBadge && entry.badge && (!host.compact || entry.failed)"
        class="act-badge"
        :class="{ 'is-success-badge': entry.badge === '成功' }"
      >
        {{ entry.badge }}
      </span>
      <!-- 默认来源徽标（中性色，与状态徽标区分不抢视觉）；派活卡换目标 Agent 时关闭 -->
      <span v-if="defaultSource && entry.source" class="act-source">{{ entry.source }}</span>
      <!-- 卡面头行增量：专用卡面的状态徽标 / 变更摘要 / 参数药丸等 -->
      <slot name="head-extra" />
      <span class="grow" />
      <!-- 载荷入口：头行右侧小字，失败卡点名"错误"并用错误色 -->
      <button
        v-if="!host.compact && hasToolDetail(entry)"
        type="button"
        class="payload-toggle"
        :class="{ 'is-error': entry.failed }"
        @click.stop="togglePayload"
      >
        {{ entry.failed ? '错误 ▸' : '载荷 ▸' }}
      </button>
      <a
        v-if="host.isRoundClickable(entry)"
        class="d-link"
        title="在 Agent 页查看这轮决策"
        @click.stop="host.onRowClick(entry)"
      >
        这轮决策 ↗
      </a>
      <time class="stamp mono">{{ formatTimeHMS(entry.tsMs) }}</time>
    </div>
    <!-- 卡面正文 -->
    <slot />
    <!-- 参数/结果载荷区：compact 下不渲染（首页保持紧凑）；detail 为空时整段不渲染。
         JSON 树与复制交互对齐 LLM 历史页（vue-json-pretty + 剪贴板）。
         载荷懒渲染：展开才挂载——大 JSON 树在高频重渲染的时间线里是主要渲染成本 -->
    <div v-if="!host.compact && payloadOpen" class="t-payload">
      <!-- 失败时错误文本优先展示（开发者定位异常最直接的线索） -->
      <div v-if="entry.failed && toolErrorOf(entry)" class="t-payload-block">
        <div class="t-payload-head">
          <span class="t-payload-tag t-payload-tag--error">错误</span>
          <el-icon
            class="copy-icon"
            role="button"
            tabindex="0"
            aria-label="复制错误信息"
            title="复制错误信息"
            @click.stop="copyText(toolErrorOf(entry))"
            @keydown.enter.prevent="copyText(toolErrorOf(entry))"
            @keydown.space.prevent="copyText(toolErrorOf(entry))"
          >
            <CopyDocument />
          </el-icon>
        </div>
        <pre class="t-payload-text mono">{{ toolErrorOf(entry) }}</pre>
      </div>
      <div v-if="hasToolArgs(entry)" class="t-payload-block">
        <div class="t-payload-head">
          <span class="t-payload-tag">参数</span>
          <el-icon
            class="copy-icon"
            role="button"
            tabindex="0"
            aria-label="复制参数 JSON"
            title="复制 JSON"
            @click.stop="copyJson(toolDetail(entry).args)"
            @keydown.enter.prevent="copyJson(toolDetail(entry).args)"
            @keydown.space.prevent="copyJson(toolDetail(entry).args)"
          >
            <CopyDocument />
          </el-icon>
        </div>
        <div class="t-payload-json">
          <VueJsonPretty :data="toJsonData(toolDetail(entry).args)" theme="dark" show-line />
        </div>
      </div>
      <div v-if="hasToolResult(entry)" class="t-payload-block">
        <div class="t-payload-head">
          <span class="t-payload-tag">结果</span>
          <el-icon
            class="copy-icon"
            role="button"
            tabindex="0"
            aria-label="复制结果 JSON"
            title="复制 JSON"
            @click.stop="copyJson(toolDetail(entry).result)"
            @keydown.enter.prevent="copyJson(toolDetail(entry).result)"
            @keydown.space.prevent="copyJson(toolDetail(entry).result)"
          >
            <CopyDocument />
          </el-icon>
        </div>
        <div class="t-payload-json">
          <VueJsonPretty :data="toJsonData(toolDetail(entry).result)" theme="dark" show-line />
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 工具卡卡特例：失败/成功不再刷整行底色——工具调用是高频行，红底视觉噪音过大。
 * 状态由左边线色 + 徽标承载；卡体统一中性面板底（继承 .act 默认的 --color-tool-bg） */
.act.is-tool-neutral {
  background: var(--bg-card);
}
.act.is-tool-neutral.is-failed {
  background: var(--bg-card);
  border-left-color: var(--color-danger);
  border-left-width: 2px;
}
.act.is-tool-neutral.is-agent-streamer,
.act.is-tool-neutral.is-agent-game {
  background: var(--bg-card);
}
.act.is-tool-neutral.is-agent-game.is-failed {
  background: var(--bg-card);
  border-left-color: var(--color-danger);
}
/* 成功无显式 is-success 类——沿用 .act 默认的 --color-tool 边线（绿色系）即可 */
.act.is-tool-neutral.is-speak {
  background: var(--bg-card);
}

.act-tool {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
  /* 工具名是头行里的不可让出部分：不许被药丸挤窄（工具名很短，截断即丢关键信息） */
  flex-shrink: 0;
  max-width: 30ch;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 参数/结果载荷区：形态对齐 LLM 历史页（暗底 JSON 树 + 悬浮复制），
   入口是头行右侧的 11px 小字按钮，避免与卡片主文案争夺层级 */
.payload-toggle {
  flex-shrink: 0;
  padding: 0;
  border: none;
  background: none;
  font: inherit;
  font-size: 11px;
  color: var(--text-secondary);
  cursor: pointer;
  user-select: none;
}
.payload-toggle:hover {
  color: var(--text-primary);
}
.payload-toggle.is-error {
  color: var(--color-danger);
}
.t-payload {
  margin-top: 6px;
}
.t-payload-block {
  margin-top: 6px;
}
.t-payload-head {
  display: flex;
  align-items: center;
  gap: 6px;
}
.t-payload-tag {
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.05em;
  color: var(--text-secondary);
}
.t-payload-tag--error {
  color: var(--color-danger);
}
.t-payload-head .copy-icon {
  font-size: 12px;
  color: var(--text-placeholder);
  cursor: pointer;
}
.t-payload-head .copy-icon:hover {
  color: var(--text-primary);
}
.t-payload-json {
  margin-top: 4px;
  background: #1e1e1e;
  border-radius: var(--radius-md);
  padding: 8px 10px;
  max-height: 260px;
  overflow: auto;
  font-size: 12px;
}
/* vue-json-pretty 的 key 不自带颜色（继承容器文字色，浅色主题下是深灰），
   深底上必须显式给高对比配色；字符串/数字用比库默认更亮的变体 */
.t-payload-json :deep(.vjs-tree) {
  color: #d4d4d4;
}
.t-payload-json :deep(.vjs-value-string) {
  color: #7ee787;
}
.t-payload-json :deep(.vjs-value-number),
.t-payload-json :deep(.vjs-value-boolean) {
  color: #79c0ff;
}
.t-payload-json :deep(.vjs-value-null) {
  color: #79c0ff;
}
.t-payload-text {
  margin: 4px 0 0;
  background: #1e1e1e;
  border-radius: var(--radius-md);
  padding: 8px 10px;
  max-height: 260px;
  overflow: auto;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--color-danger);
}
</style>
