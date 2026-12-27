// @vitest-environment happy-dom
/* eslint-disable vue/one-component-per-file -- 测试需要 KeepAlive 宿主与消费两个内联组件 */
// useAgentMemo.ts 游戏 Agent 工作文档快照组合式的挂载直测（KeepAlive 内消费，
// 激活态语义与生产一致）。
//
// 覆盖：启用门的拉取（挂载即拉 / 未启用不拉 / 翻转启用即拉）、拉取失败静默
// 保留旧值、轮询随激活态启停与失能空转、事件流里备忘录三工具计数增量触发
// 定向刷新（其余事件不触发）、新增行标记的基准流转（首屏无标记、相对变化前
// 快照打标、标记保留到下一次真实改写）。

import { defineComponent, h, KeepAlive, ref, type Ref } from 'vue';
import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AxiosResponse } from 'axios';

import { agentsApi } from '@/api';
import { useEventsStore } from '@/stores';
import { useAgentMemo } from '@/composables/useAgentMemo';
import type { AgentMemoResponse, WebSocketMessage, WsMessageType } from '@/types';

vi.mock('@/api', async importOriginal => ({
  ...(await importOriginal<object>()),
  agentsApi: {
    getAgentMemo: vi.fn(),
  },
}));

// 事件 store 的依赖链上有模块级 wsClient 单例：整体替身。事件计数不经过 WS
// 消息通道——测试直接改写 events store 的 events 数组，驱动组合式里的 watch
vi.mock('@/api/websocket', () => ({
  wsClient: {
    onConnect: vi.fn(),
    onDisconnect: vi.fn(),
    onMessage: vi.fn(),
    subscribe: vi.fn(),
    unsubscribe: vi.fn(),
    connect: vi.fn().mockResolvedValue(undefined),
    disconnect: vi.fn(),
    isConnected: vi.fn(() => false),
  },
}));

const getMemoMock = vi.mocked(agentsApi.getAgentMemo);

/** axios 风格响应假体（组合式只读 data 字段） */
function resp(notebook: string): AxiosResponse<AgentMemoResponse> {
  return { data: { name: 'minecraft', notebook } } as unknown as AxiosResponse<AgentMemoResponse>;
}

/** 工具结果事件：type=tool.result.<工具全名>，payload 带 tool_name */
function toolResultEvent(id: string, toolName: string): WebSocketMessage & { id: string } {
  return {
    id,
    type: `tool.result.${toolName}` as WsMessageType,
    timestamp_ms: 1,
    data: { tool_name: toolName },
  };
}

/** 普通总线事件（弹幕）：不计入备忘录工具计数 */
function danmakuEvent(id: string): WebSocketMessage & { id: string } {
  return {
    id,
    type: 'room.message' as WsMessageType,
    timestamp_ms: 2,
    data: { message_type: 'danmaku', content: 'hello' },
  };
}

describe('useAgentMemo（KeepAlive 内消费）', () => {
  let wrapper: VueWrapper | null = null;
  let enabled: Ref<boolean>;

  beforeEach(() => {
    setActivePinia(createPinia());
    vi.useFakeTimers();
    getMemoMock.mockReset();
    enabled = ref(true);
  });

  afterEach(() => {
    wrapper?.unmount();
    wrapper = null;
    vi.useRealTimers();
  });

  /** 在 KeepAlive 内挂载消费组件（激活态语义与生产一致），取组合式实例 */
  function mountMemo(liveEnabled = true): ReturnType<typeof useAgentMemo> {
    enabled = ref(liveEnabled);
    let api!: ReturnType<typeof useAgentMemo>;
    const Consumer = defineComponent({
      setup() {
        api = useAgentMemo(enabled);
        return () => h('div');
      },
    });
    const Host = defineComponent({
      props: { show: { type: Boolean, default: true } },
      setup(props) {
        return () => h(KeepAlive, () => (props.show ? h(Consumer) : null));
      },
    });
    wrapper = mount(Host);
    return api;
  }

  /** 往事件流追加一条事件并等 watch 链与定向刷新落地 */
  async function pushEvent(event: WebSocketMessage & { id: string }): Promise<void> {
    const store = useEventsStore();
    store.events = [...store.events, event];
    await vi.advanceTimersByTimeAsync(0);
  }

  it('启用时挂载即拉一次快照，成功后写入 memo，首屏无新增行标记', async () => {
    getMemoMock.mockResolvedValue(resp('第一条笔记'));
    const api = mountMemo(true);
    expect(getMemoMock).toHaveBeenCalledTimes(1); // watch immediate：setup 阶段同步首发
    expect(getMemoMock).toHaveBeenCalledWith('minecraft');
    await vi.advanceTimersByTimeAsync(0);
    expect(api.memo.value).toEqual({ name: 'minecraft', notebook: '第一条笔记' });
    expect(api.newNotebookLineNumbers.value.size).toBe(0); // 刷新后无前份可比，首屏无标记
  });

  it('未启用时不拉取，enabled 翻转 true 后立即拉取', async () => {
    getMemoMock.mockResolvedValue(resp(''));
    const api = mountMemo(false);
    await vi.advanceTimersByTimeAsync(0);
    expect(getMemoMock).not.toHaveBeenCalled();
    expect(api.memo.value).toBeNull();

    enabled.value = true;
    await vi.advanceTimersByTimeAsync(0);
    expect(getMemoMock).toHaveBeenCalledTimes(1);
    expect(api.memo.value).toEqual({ name: 'minecraft', notebook: '' });
  });

  it('快照拉取失败时静默保留旧值（后端未装配/Agent 未运行属常态，不向上抛）', async () => {
    getMemoMock.mockResolvedValueOnce(resp('旧笔记'));
    getMemoMock.mockRejectedValueOnce(new Error('503'));
    const api = mountMemo(true);
    await vi.advanceTimersByTimeAsync(0);
    expect(api.memo.value?.notebook).toBe('旧笔记');

    await expect(api.refresh()).resolves.toBeUndefined();
    expect(api.memo.value?.notebook).toBe('旧笔记');
  });

  it('轮询按周期兜底拉取：失活停止、再激活恢复', async () => {
    getMemoMock.mockResolvedValue(resp('n'));
    mountMemo(true);
    await vi.advanceTimersByTimeAsync(0);
    expect(getMemoMock).toHaveBeenCalledTimes(1); // 挂载首启

    await vi.advanceTimersByTimeAsync(30000);
    expect(getMemoMock).toHaveBeenCalledTimes(2); // 一个轮询周期

    await wrapper!.setProps({ show: false });
    await vi.advanceTimersByTimeAsync(60000);
    expect(getMemoMock).toHaveBeenCalledTimes(2); // 失活期间不轮询

    await wrapper!.setProps({ show: true });
    await vi.advanceTimersByTimeAsync(30000);
    expect(getMemoMock).toHaveBeenCalledTimes(3); // 再激活恢复轮询
  });

  it('失能期间轮询空转：不拉取、保留旧值', async () => {
    getMemoMock.mockResolvedValue(resp('v1'));
    const api = mountMemo(true);
    await vi.advanceTimersByTimeAsync(0);
    enabled.value = false;
    await vi.advanceTimersByTimeAsync(60000);
    expect(getMemoMock).toHaveBeenCalledTimes(1);
    expect(api.memo.value?.notebook).toBe('v1');
  });

  it('备忘录三工具的计数增量触发定向刷新，其余事件不触发', async () => {
    getMemoMock.mockResolvedValue(resp('笔记 v1'));
    mountMemo(true);
    await vi.advanceTimersByTimeAsync(0);
    expect(getMemoMock).toHaveBeenCalledTimes(1);

    await pushEvent(toolResultEvent('e1', 'minecraft_notebook'));
    expect(getMemoMock).toHaveBeenCalledTimes(2); // 计数 0→1 定向刷新

    await pushEvent(danmakuEvent('e2'));
    expect(getMemoMock).toHaveBeenCalledTimes(2); // 非工具事件不触发

    await pushEvent(toolResultEvent('e3', 'minecraft_tell'));
    expect(getMemoMock).toHaveBeenCalledTimes(2); // tool.result 但不在三工具内

    await pushEvent(toolResultEvent('e4', 'minecraft_todo'));
    expect(getMemoMock).toHaveBeenCalledTimes(3); // 计数 1→2
  });

  it('备忘录更新流转：新增行相对变化前快照打标，标记保留到下一次真实改写', async () => {
    getMemoMock.mockResolvedValue(resp('行一\n行二'));
    const api = mountMemo(true);
    await vi.advanceTimersByTimeAsync(0);
    expect(api.newNotebookLineNumbers.value.size).toBe(0);

    getMemoMock.mockResolvedValue(resp('行一\n行三\n行二'));
    await pushEvent(toolResultEvent('e1', 'minecraft_report'));
    expect(api.memo.value?.notebook).toBe('行一\n行三\n行二');
    expect([...api.newNotebookLineNumbers.value]).toEqual([1]); // 行三相对「行一/行二」是新增

    // 内容无变化的下一次快照：标记不丢（保留到下一次真实改写）
    await api.refresh();
    expect([...api.newNotebookLineNumbers.value]).toEqual([1]);
  });
});
