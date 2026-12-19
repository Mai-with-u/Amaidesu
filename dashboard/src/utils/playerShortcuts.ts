/**
 * 切片预览播放器的快捷键判定与 K/L 播放控制状态机（纯函数，供组件消费）。
 *
 * 按键对齐剪辑软件通行约定：空格播放/暂停，←/→ 逐帧步进（Shift 五帧），
 * K 暂停、L 正向播放（连按加速），[/] 倍速降升档，I/O 设入出点。
 * J 在剪辑软件里是倒向播放——浏览器不支持视频倒放且当前没有倒放需求，
 * 不绑定任何动作；逗号/句号（剪辑软件的插入/覆盖）同样不绑定。
 */

/** L 连按加速的倍数序列（封顶 8 倍；倍数乘在常规倍速上） */
export const SHUTTLE_SPEED_STEPS = [1, 2, 4, 8] as const;
export type ShuttleSpeed = (typeof SHUTTLE_SPEED_STEPS)[number];

/** K/L 的播放控制状态：正向播放或停住 */
export type ShuttleMode = 'stopped' | 'forward';

export interface ShuttleState {
  mode: ShuttleMode;
  speed: ShuttleSpeed;
}

export function initialShuttleState(): ShuttleState {
  return { mode: 'stopped', speed: 1 };
}

export type PlayerShortcut =
  | 'play-pause'
  | 'frame-back'
  | 'frame-forward'
  | 'rate-down'
  | 'rate-up'
  | 'shuttle-stop'
  | 'shuttle-forward'
  | 'mark-in'
  | 'mark-out';

/**
 * 按键 → 动作判定；不认识的键返回 null。
 * 带 Ctrl / Meta / Alt 的组合键返回 null（Ctrl+K 拆分段、Ctrl+L 地址栏、
 * Ctrl+空格 输入法切换等都要让给浏览器与页面，播放快捷键都是单键）。
 * 方向键的 Shift 组合仍是同一动作（逐帧步进），步进帧数由组件按 shiftKey 取 1 或 5。
 */
export function resolvePlayerShortcut(event: {
  code: string;
  key: string;
  shiftKey: boolean;
  ctrlKey?: boolean;
  metaKey?: boolean;
  altKey?: boolean;
}): PlayerShortcut | null {
  if (event.ctrlKey || event.metaKey || event.altKey) return null;
  if (event.code === 'Space' || event.key === ' ') return 'play-pause';
  switch (event.key.toLowerCase()) {
    case 'arrowleft':
      return 'frame-back';
    case 'arrowright':
      return 'frame-forward';
    case '[':
      return 'rate-down';
    case ']':
      return 'rate-up';
    case 'k':
      return 'shuttle-stop';
    case 'l':
      return 'shuttle-forward';
    case 'i':
      return 'mark-in';
    case 'o':
      return 'mark-out';
    default:
      return null;
  }
}

/** K/L 状态机推进：L 连按升一档速度（封顶 8 倍），K 停住并回到常规倍速 */
export function advanceShuttle(state: ShuttleState, key: 'k' | 'l'): ShuttleState {
  if (key === 'k') return initialShuttleState();
  if (state.mode !== 'forward') return { mode: 'forward', speed: 1 };
  const index = SHUTTLE_SPEED_STEPS.indexOf(state.speed);
  const nextIndex = Math.min(SHUTTLE_SPEED_STEPS.length - 1, index + 1);
  return { mode: 'forward', speed: SHUTTLE_SPEED_STEPS[nextIndex] };
}
