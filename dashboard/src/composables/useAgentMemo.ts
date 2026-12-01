/**
 * 游戏 Agent 工作文档快照的组合式（直播控制台备忘录状态条与浮层的单一数据源）。
 *
 * 数据通道：启用时拉一次 REST 快照；此后监听事件流里 minecraft 工作文档三工具
 * 的 tool.result 计数增量触发定向刷新。事件可能漏接（页面开在写入前、WS 断连），
 * 另有 30 秒级轮询兜底追平。快照端点是纯内存读取，失败（后端未装配 503 /
 * Agent 未运行 404）属常态，静默保留旧值不打扰。
 *
 * keep-alive 生命周期：消费方在全局 keep-alive 内——轮询 setup 即启动、按激活
 * 态启停、销毁兜底（原语在 useKeepAlivePolling）。
 *
 * 新增行标记：保留上一份"内容有变化"的笔记逐行快照，当前快照相对它的新增行打
 * 标记，标记保留到下一次真实改写；页面刷新后没有前一份可比，首屏无标记。
 */
import { ref, watch, type Ref } from 'vue';

import { useEventsStore } from '@/stores';
import { agentsApi } from '@/api';
import { useKeepAlivePolling } from '@/composables/useKeepAlivePolling';
import { countMemoToolResults, markNewLines, type MemoStoreEvent } from '@/utils/agentMemo';
import type { AgentMemoResponse } from '@/types';

/** 静默轮询周期：备忘录写入频率低，30 秒级兜底足够 */
const MEMO_POLL_INTERVAL_MS = 30000;

export function useAgentMemo(enabled: Ref<boolean>) {
  const memo = ref<AgentMemoResponse | null>(null);
  /** 新增行标记（笔记行序号集合）：相对上一份有变化的快照算出 */
  const newNotebookLineNumbers = ref<ReadonlySet<number>>(new Set());
  /** 新增标记的比对基准：上一份内容有变化前的笔记逐行快照（null = 无前份可比） */
  let baselineNotebookLines: string[] | null = null;

  async function refresh(): Promise<void> {
    if (!enabled.value) return;
    try {
      const res = await agentsApi.getAgentMemo('minecraft');
      const next = res.data;
      const prevNotebook = memo.value?.notebook ?? null;
      if (prevNotebook !== null && next.notebook !== prevNotebook) {
        // 快照间笔记内容有变化：改以变化前的快照为新增标记的比对基准
        baselineNotebookLines = prevNotebook.split('\n');
      }
      const nextLines = next.notebook.split('\n');
      newNotebookLineNumbers.value = new Set(
        baselineNotebookLines === null
          ? []
          : markNewLines(baselineNotebookLines, nextLines)
              .map((isNew, index) => (isNew ? index : -1))
              .filter(index => index >= 0),
      );
      memo.value = next;
    } catch {
      // 后端未装配（503）/ Agent 未运行（404）属常态：保留旧值，静默不打扰
    }
  }

  // 启用即拉一次快照：immediate 覆盖"页面开着就已在实际时档"的首启（挂载即见当前
  // 文档，不等 30 秒轮询）；关闭后不再拉取、保留旧值
  watch(
    enabled,
    value => {
      if (value) void refresh();
    },
    { immediate: true },
  );

  // 事件触发定向刷新（WS 全量订阅已入 events store；这里按计数增量触发）
  const eventsStore = useEventsStore();
  let lastToolResultCount = 0;
  watch(
    () => eventsStore.events,
    events => {
      // 计数变化即说明文档被改过：只重拉一次快照（规则与可测实现见 utils/agentMemo）
      const toolCount = countMemoToolResults(events as unknown as MemoStoreEvent[]);
      if (toolCount !== lastToolResultCount) {
        lastToolResultCount = toolCount;
        void refresh();
      }
    },
  );

  // 轮询兜底：事件只在写入时刻发射，漏接一次快照就停在旧数据。
  // 消费方在全局 keep-alive 内——setup 即启动 + 激活态启停 + 销毁兜底
  useKeepAlivePolling(() => refresh(), MEMO_POLL_INTERVAL_MS, {
    startOnSetup: true,
    stopOnDispose: true,
  });

  return { memo, newNotebookLineNumbers, refresh };
}
