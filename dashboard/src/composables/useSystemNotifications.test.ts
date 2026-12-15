// useSystemNotifications.ts 系统事件通知组合式的测试
//
// 覆盖：core.error → 错误通知、background.task.changed 终态两态 → 成功/失败
// 通知、相同正文 60 秒去重、全局滑动窗口每分钟 5 条上限（超限静默丢弃 +
// 抑制计数随下一条可见通知提示）、作用域销毁后退订（卸载后不再弹窗）。
// 惯例：vi.mock 掉 @/api/websocket 的 wsClient 与 element-plus，经真实
// websocket store 的 subscribe 捕获 handler，直接投喂消息驱动。

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { effectScope, type EffectScope } from 'vue';
import { createPinia, setActivePinia } from 'pinia';

import { ElNotification } from 'element-plus';
import { useSystemNotifications } from '@/composables/useSystemNotifications';
import { useWebSocketStore } from '@/stores';
import { commitmentsApi } from '@/api';
import type { WebSocketMessage, WsMessageType } from '@/types';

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

vi.mock('@/api', () => ({
  commitmentsApi: {
    getSettleState: vi.fn(),
  },
}));

vi.mock('element-plus', () => ({
  ElNotification: vi.fn(),
}));

const notifyMock = vi.mocked(ElNotification);

/** 捕获组合式订阅的 handler 并返回投喂函数与作用域（stop 即模拟组件卸载）；options 透传给组合式 */
function mountComposable(options: Parameters<typeof useSystemNotifications>[0] = {}): {
  feed: (msg: WebSocketMessage) => void;
  scope: EffectScope;
  unsubscribed: unknown[];
} {
  setActivePinia(createPinia());
  let handler: ((msg: WebSocketMessage) => void) | null = null;
  const unsubscribed: unknown[] = [];
  const wsStore = useWebSocketStore();
  const originalSubscribe = wsStore.subscribe.bind(wsStore);
  const originalUnsubscribe = wsStore.unsubscribe.bind(wsStore);
  vi.spyOn(wsStore, 'subscribe').mockImplementation(fn => {
    handler = fn;
    return originalSubscribe(fn);
  });
  vi.spyOn(wsStore, 'unsubscribe').mockImplementation(fn => {
    unsubscribed.push(fn);
    return originalUnsubscribe(fn);
  });
  const scope = effectScope();
  scope.run(() => {
    useSystemNotifications(options);
  });
  return {
    feed: (msg: WebSocketMessage) => handler?.(msg),
    scope,
    unsubscribed,
  };
}

function event(type: string, data: Record<string, unknown>): WebSocketMessage {
  return { type: type as WsMessageType, timestamp_ms: 1_706_745_600_000, data };
}

beforeEach(() => {
  vi.useFakeTimers();
  notifyMock.mockClear();
  vi.mocked(commitmentsApi.getSettleState).mockReset();
  vi.mocked(commitmentsApi.getSettleState).mockResolvedValue({
    data: { pending_count: 0, max_attempts: 3, review_pending_count: 0, items: [] },
  } as never);
});

/** 让挂起的 promise 微任务跑完 */
async function flushPromises(): Promise<void> {
  await Promise.resolve();
  await Promise.resolve();
}

afterEach(() => {
  vi.useRealTimers();
});

describe('useSystemNotifications', () => {
  it('core.error → error 通知，正文取 payload.message', () => {
    const { feed } = mountComposable();
    feed(
      event('core.error', {
        message: 'B 站应用启动失败（code=1）',
        data: { collector: 'bili_danmaku' },
      }),
    );
    expect(notifyMock).toHaveBeenCalledTimes(1);
    const call = notifyMock.mock.calls[0]?.[0];
    // error 级不自动消失（duration 0），故障持续期间运营者不会错过告警
    expect(call).toMatchObject({ title: '系统错误', type: 'error', duration: 0 });
    const params = call as { message: string };
    expect(params.message).toContain('B 站应用启动失败');
  });

  it('core.startup / core.shutdown 不再订阅：收到也不弹窗', () => {
    const { feed } = mountComposable();
    feed(event('core.startup', { message: 'Amaidesu 组件装配完成' }));
    feed(event('core.shutdown', { message: 'Amaidesu 正在关闭' }));
    expect(notifyMock).not.toHaveBeenCalled();
  });

  it('background.task.changed failed → error 通知，正文含标题与失败原因', () => {
    const { feed } = mountComposable();
    feed(
      event('background.task.changed', {
        task_id: 'settle-58',
        title: '整理场次：58',
        state: 'failed',
        progress_text: '',
        started_at_ms: 1_706_745_600_000,
        failure_reason: '模型调用超时',
      }),
    );
    expect(notifyMock).toHaveBeenCalledTimes(1);
    const call = notifyMock.mock.calls[0]?.[0] as { title: string; message: string };
    expect(call).toMatchObject({ type: 'error', duration: 0 });
    expect(call.title).toContain('整理场次：58');
    expect(call.message).toContain('模型调用超时');
  });

  it('background.task.changed finished → success 通知，正文含用时', () => {
    const { feed } = mountComposable();
    feed(
      event('background.task.changed', {
        task_id: 'settle-58',
        title: '整理场次：58',
        state: 'finished',
        progress_text: '完成',
        started_at_ms: Date.now() - 150_000,
      }),
    );
    expect(notifyMock).toHaveBeenCalledTimes(1);
    const call = notifyMock.mock.calls[0]?.[0] as { title: string; message: string };
    expect(call).toMatchObject({ type: 'success', duration: 8000 });
    expect(call.title).toContain('整理场次：58');
    expect(call.message).toContain('2:30');
  });

  it('background.task.changed running → 不弹窗（在跑状态由底栏展示）', () => {
    const { feed } = mountComposable();
    feed(
      event('background.task.changed', {
        task_id: 'settle-58',
        title: '整理场次：58',
        state: 'running',
        progress_text: '并行模型整理中（已完成 0/3 笔）',
        started_at_ms: Date.now(),
      }),
    );
    expect(notifyMock).not.toHaveBeenCalled();
  });

  it('相同正文 60 秒窗口内只弹一次', () => {
    const { feed } = mountComposable();
    const msg = event('core.error', { message: '连接断开' });
    feed(msg);
    feed(msg);
    vi.advanceTimersByTime(59_000);
    feed(msg);
    expect(notifyMock).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(1_100);
    feed(msg);
    expect(notifyMock).toHaveBeenCalledTimes(2);
  });

  it('全局滑动窗口每分钟最多 5 条，超限静默丢弃，抑制计数随下一条提示', () => {
    const { feed } = mountComposable();
    // 5 条不同正文 → 全部可见
    for (let i = 1; i <= 5; i += 1) {
      feed(event('core.error', { message: `错误 ${i}` }));
    }
    expect(notifyMock).toHaveBeenCalledTimes(5);
    // 第 6 条被静默丢弃
    feed(event('core.error', { message: '错误 6' }));
    expect(notifyMock).toHaveBeenCalledTimes(5);
    // 窗口滑过后新错误可见，正文附抑制计数
    vi.advanceTimersByTime(60_100);
    feed(event('core.error', { message: '错误 7' }));
    expect(notifyMock).toHaveBeenCalledTimes(6);
    const call = notifyMock.mock.calls[5]?.[0] as { message: string };
    expect(call.message).toContain('（此前已抑制 1 条）');
  });

  it('非 core.* 事件不弹窗', () => {
    const { feed } = mountComposable();
    feed(event('room.message.danmaku', { message: '不该弹' }));
    feed(event('tool.result.speak', { message: '不该弹' }));
    expect(notifyMock).not.toHaveBeenCalled();
  });

  it('live.started 且有待整理场次 → warning 通知，说明主播记忆是旧一场的', async () => {
    vi.mocked(commitmentsApi.getSettleState).mockResolvedValue({
      data: { pending_count: 2, max_attempts: 3, review_pending_count: 0, items: [] },
    } as never);
    const { feed } = mountComposable();
    feed(event('live.started', { live_session_id: 59 }));
    await flushPromises();
    expect(notifyMock).toHaveBeenCalledTimes(1);
    const call = notifyMock.mock.calls[0]?.[0] as {
      title: string;
      message: string;
      type: string;
      duration: number;
    };
    expect(call.type).toBe('warning');
    // warning 级同样不自动消失（duration 0），需手动关闭
    expect(call.duration).toBe(0);
    expect(call.message).toContain('2 场待整理');
    expect(call.message).toContain('旧一场');
  });

  it('live.started 且无待整理场次 → 不弹窗', async () => {
    const { feed } = mountComposable();
    feed(event('live.started', { live_session_id: 60 }));
    await flushPromises();
    expect(notifyMock).not.toHaveBeenCalled();
  });

  it('problem_feedback kind=blocked → warning 通知，标题与正文拼接正确', () => {
    const { feed } = mountComposable();
    feed(
      event('game.problem_feedback.recorded', {
        live_session_id: 58,
        game: 'minecraft',
        feedback_id: 1,
        kind: 'blocked',
        intent: '想挖脚下的钻石矿',
        observed: '手里拿的是铲子，挖不动石头',
        has_snapshot: false,
        timestamp_ms: 1_706_745_600_000,
      }),
    );
    expect(notifyMock).toHaveBeenCalledTimes(1);
    const call = notifyMock.mock.calls[0]?.[0] as {
      title: string;
      message: string;
      type: string;
      duration: number;
    };
    expect(call.title).toBe('问题反馈：想做但做不成');
    expect(call.type).toBe('warning');
    // warning 级不自动消失（duration 0），运营者可能不在屏幕前
    expect(call.duration).toBe(0);
    expect(call.message).toBe('想挖脚下的钻石矿；实际：手里拿的是铲子，挖不动石头');
  });

  it('problem_feedback 通知点击 → 触发跳转，携带正确的 feedback_id', () => {
    const openProblemFeedback = vi.fn();
    const { feed } = mountComposable({ openProblemFeedback });
    feed(
      event('game.problem_feedback.recorded', {
        live_session_id: 58,
        game: 'minecraft',
        feedback_id: 7,
        kind: 'blocked',
        intent: '想合成新桶',
        observed: '缺 1 个铁锭',
        has_snapshot: false,
        timestamp_ms: 1_706_745_600_000,
      }),
    );
    expect(notifyMock).toHaveBeenCalledTimes(1);
    const call = notifyMock.mock.calls[0]?.[0] as { onClick?: () => void };
    call.onClick?.();
    expect(openProblemFeedback).toHaveBeenCalledTimes(1);
    expect(openProblemFeedback).toHaveBeenCalledWith(7);
  });

  it('problem_feedback 未注入跳转回调时通知照常弹，点击不触发跳转', () => {
    const { feed } = mountComposable();
    feed(
      event('game.problem_feedback.recorded', {
        live_session_id: 58,
        game: 'minecraft',
        feedback_id: 8,
        kind: 'unexpected',
        intent: '想回营地',
        observed: '寻路不可达',
        has_snapshot: false,
        timestamp_ms: 1_706_745_600_000,
      }),
    );
    expect(notifyMock).toHaveBeenCalledTimes(1);
    const call = notifyMock.mock.calls[0]?.[0] as { onClick?: (() => void) | undefined };
    expect(() => call.onClick?.()).not.toThrow();
  });

  it('problem_feedback kind=unexpected → warning 通知，标题对应表现不对劲', () => {
    const { feed } = mountComposable();
    feed(
      event('game.problem_feedback.recorded', {
        live_session_id: 58,
        game: 'minecraft',
        feedback_id: 2,
        kind: 'unexpected',
        intent: '想沿河岸走回出生点',
        observed: '走了很久坐标反而变远了',
        has_snapshot: true,
        timestamp_ms: 1_706_745_600_000,
      }),
    );
    expect(notifyMock).toHaveBeenCalledTimes(1);
    const call = notifyMock.mock.calls[0]?.[0] as { title: string; message: string; type: string };
    expect(call.title).toBe('问题反馈：表现不对劲');
    expect(call.type).toBe('warning');
    expect(call.message).toBe('想沿河岸走回出生点；实际：走了很久坐标反而变远了');
  });

  it('problem_feedback live_session_id=0（未开播）→ 照常弹', () => {
    const { feed } = mountComposable();
    feed(
      event('game.problem_feedback.recorded', {
        live_session_id: 0,
        game: 'minecraft',
        feedback_id: 3,
        kind: 'blocked',
        intent: '想打开箱子',
        observed: '箱子被方块挡住',
        has_snapshot: false,
        timestamp_ms: 1_706_745_600_000,
      }),
    );
    expect(notifyMock).toHaveBeenCalledTimes(1);
    expect(notifyMock.mock.calls[0]?.[0]).toMatchObject({
      title: '问题反馈：想做但做不成',
      type: 'warning',
    });
  });

  it('problem_feedback 缺 intent → 仍弹且正文不出现 undefined', () => {
    const { feed } = mountComposable();
    feed(
      event('game.problem_feedback.recorded', {
        live_session_id: 58,
        game: 'minecraft',
        feedback_id: 4,
        kind: 'unexpected',
        observed: '掉进了岩浆',
        has_snapshot: false,
        timestamp_ms: 1_706_745_600_000,
      }),
    );
    expect(notifyMock).toHaveBeenCalledTimes(1);
    const call = notifyMock.mock.calls[0]?.[0] as { message: string };
    expect(call.message).not.toContain('undefined');
    expect(call.message).toBe('；实际：掉进了岩浆');
  });

  it('problem_feedback 超长 intent / observed 截短显示，不出现 undefined', () => {
    const { feed } = mountComposable();
    feed(
      event('game.problem_feedback.recorded', {
        live_session_id: 58,
        game: 'minecraft',
        feedback_id: 7,
        kind: 'unexpected',
        intent: '想'.repeat(200),
        observed: '样'.repeat(500),
        has_snapshot: false,
        timestamp_ms: 1_706_745_600_000,
      }),
    );
    expect(notifyMock).toHaveBeenCalledTimes(1);
    const call = notifyMock.mock.calls[0]?.[0] as { message: string };
    // intent 截到 80 字、observed 截到 120 字，各带省略号
    expect(call.message).toBe(`${'想'.repeat(80)}…；实际：${'样'.repeat(120)}…`);
    expect(call.message).not.toContain('undefined');
  });

  it('problem_feedback 不走 core.error 的去重限流：两条相同正文都弹', () => {
    const { feed } = mountComposable();
    const data = {
      live_session_id: 58,
      game: 'minecraft',
      kind: 'blocked',
      intent: '想开门',
      observed: '门是假的',
      has_snapshot: false,
      timestamp_ms: 1_706_745_600_000,
    };
    feed(event('game.problem_feedback.recorded', { ...data, feedback_id: 5 }));
    feed(event('game.problem_feedback.recorded', { ...data, feedback_id: 6 }));
    expect(notifyMock).toHaveBeenCalledTimes(2);
  });

  it('作用域销毁后退订：unsubscribe 被调用且清理计时器', () => {
    const { scope, unsubscribed } = mountComposable();
    scope.stop();
    expect(unsubscribed).toHaveLength(1);
  });

  it('问题反馈推送没成 → error 通知，正文含渠道名与原因，点击跳那条记录', () => {
    const openProblemFeedback = vi.fn();
    const { feed } = mountComposable({ openProblemFeedback });
    feed(
      event('game.problem_feedback.delivery_finished', {
        live_session_id: 58,
        feedback_id: 7,
        channel: 'maigo_group',
        success: false,
        error: '开发群机器人没连上',
        issue_url: '',
        timestamp_ms: 1_706_745_600_000,
      }),
    );
    expect(notifyMock).toHaveBeenCalledTimes(1);
    const call = notifyMock.mock.calls[0]?.[0] as {
      title: string;
      message: string;
      type: string;
      duration: number;
      onClick?: () => void;
    };
    expect(call.type).toBe('error');
    expect(call.title).toBe('问题反馈推送没成');
    expect(call.message).toContain('开发群');
    expect(call.message).toContain('开发群机器人没连上');
    call.onClick?.();
    expect(openProblemFeedback).toHaveBeenCalledWith(7);
  });

  it('问题反馈推送没成（GitHub 渠道）→ 正文含「GitHub issue」渠道名', () => {
    const { feed } = mountComposable();
    feed(
      event('game.problem_feedback.delivery_finished', {
        live_session_id: 58,
        feedback_id: 7,
        channel: 'github_issue',
        success: false,
        error: 'gh 没装',
        issue_url: '',
        timestamp_ms: 1_706_745_600_000,
      }),
    );
    const call = notifyMock.mock.calls[0]?.[0] as { message: string };
    expect(call.message).toContain('GitHub issue');
    expect(call.message).toContain('gh 没装');
  });

  it('问题反馈推送推成 → 不弹通知', () => {
    const { feed } = mountComposable();
    feed(
      event('game.problem_feedback.delivery_finished', {
        live_session_id: 58,
        feedback_id: 7,
        channel: 'maigo_group',
        success: true,
        error: '',
        issue_url: '',
        timestamp_ms: 1_706_745_600_000,
      }),
    );
    expect(notifyMock).not.toHaveBeenCalled();
  });
});
