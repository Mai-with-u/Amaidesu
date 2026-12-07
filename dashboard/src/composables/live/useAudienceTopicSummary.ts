/**
 * 直播控制台"观众在聊什么"话题行：当前场次最新一条观众话题摘要的组合式。
 *
 * 数据通道分两层：
 * - 首屏回填：挂载时拉一次 `GET /streamer/audience-topic-summary`（后端读
 *   timeline_summary 最新一行）；失败（后端未装配 503）属常态，静默保留旧值。
 * - 实时增量：从全局 events store 投影最新一条 `streamer.audience_topic_summary`
 *   事件（WS 直通广播）；事件 `text` 为空串表示摘要已清空，回到空态。
 *
 * 事件投影优先于 REST 快照（事件更新）；WS 断连期间错过的更新不做轮询兜底
 * ——摘要约一分钟一更，下一条事件即追平，重挂载/回看切回时重新走 REST 回填。
 *
 * 生命周期：无自有定时器与订阅（事件读取是 store 上的派生计算），REST 回填
 * 由消费方组件在挂载时触发一次，不需要 keep-alive 启停。
 */
import { computed, ref } from 'vue';
import { storeToRefs } from 'pinia';
import { useEventsStore } from '@/stores';
import { EVENT } from '@/types/events';
import { streamerApi } from '@/api';
import { isRecord, str } from '@/utils/guards';

/** 话题行展示状态：text 为空串表示无摘要（渲染空态文案） */
export interface AudienceTopicSummaryState {
  text: string;
  updatedMs: number | null;
}

/** 单条摘要事件的载荷 → 展示状态（纯函数，测试与派生共用） */
export function topicSummaryOf(data: unknown): AudienceTopicSummaryState {
  const record = isRecord(data) ? data : {};
  const updatedMs = record.updated_ms;
  return {
    text: str(record.text),
    updatedMs: typeof updatedMs === 'number' && Number.isFinite(updatedMs) ? updatedMs : null,
  };
}

export function useAudienceTopicSummary() {
  const { events } = storeToRefs(useEventsStore());

  /** REST 首屏回填值（事件投影缺失时的兜底） */
  const restSummary = ref<AudienceTopicSummaryState | null>(null);

  // 事件投影：取事件缓冲中最新一条（缓冲是有界窗口，非整场累计）
  const fromEvents = computed<AudienceTopicSummaryState | null>(() => {
    const list = events.value;
    for (let i = list.length - 1; i >= 0; i -= 1) {
      if (list[i].type !== EVENT.streamerAudienceTopicSummary) continue;
      return topicSummaryOf(list[i].data);
    }
    return null;
  });

  const summary = computed<AudienceTopicSummaryState | null>(
    () => fromEvents.value ?? restSummary.value,
  );

  /** 拉一次最新摘要回填首屏；失败静默保留旧值（后端未装配 503 属常态） */
  async function loadLatest(): Promise<void> {
    try {
      const res = await streamerApi.getAudienceTopicSummary();
      restSummary.value = res.data.has_summary
        ? { text: res.data.summary ?? '', updatedMs: res.data.updated_ms ?? null }
        : { text: '', updatedMs: null };
    } catch {
      // 端点不可用：保留旧值，不打扰
    }
  }

  return { summary, loadLatest };
}
