/**
 * 展示格式化工具（多页面共享的单一事实源）
 *
 * 从 llm-history 两组件、观众页与 Agents/Collectors 的本地复刻收敛而来。
 */

// ==================== 时间与时长 ====================

/**
 * 时长差（秒）→ 短标签（"刚刚 / 12s 前 / 3m 前 / 2h 前 / 1d 前"）。
 * 事件轨迹时间戳与心跳年龄共用的单一事实源。
 */
export function formatDurationShort(diffSec: number): string {
  if (diffSec < 5) return '刚刚';
  if (diffSec < 60) return `${diffSec}s 前`;
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m 前`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h 前`;
  return `${Math.floor(diffSec / 86400)}d 前`;
}

/**
 * 时刻 → 相对时间戳（如"刚刚/12s 前/3m 前/2h 前/1d 前"）。
 * 调用方传入当前 Unix 毫秒时刻（FeedTimeline 内部 1s tick 维护）即可。
 */
export function relativeTime(nowMs: number, tsMs: number): string {
  return formatDurationShort(Math.max(0, Math.floor((nowMs - tsMs) / 1000)));
}

/**
 * 日期时间（本地时区，含秒）。
 */
export function formatDateTime(timestamp: number): string {
  const date = new Date(timestamp);
  return date.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

/**
 * 日期时间（本地时区，精确到分；选场器等定长对齐场景，秒位不需要）。
 */
export function formatDateTimeMinute(timestamp: number): string {
  const date = new Date(timestamp);
  return date.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}

/**
 * 时刻 → 本地 HH:MM（24 小时制）。
 */
export function formatTimeHM(ms: number): string {
  return new Date(ms).toLocaleTimeString('zh-CN', {
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}

/**
 * 时刻 → 本地 HH:MM:SS（24 小时制）。
 */
export function formatTimeHMS(ms: number): string {
  return new Date(ms).toLocaleTimeString('zh-CN', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  });
}

/**
 * 时刻 → 本地 MM-DD（场次列表等短日期场景）。
 */
export function formatDateMD(ms: number): string {
  const date = new Date(ms);
  const pad = (n: number): string => String(n).padStart(2, '0');
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

/**
 * 时刻 → 本地完整日期（yyyy-MM-DD）。
 * 跨月跨年的分组键用（场次按日分布等），MM-DD 在跨年时看不出是哪年。
 */
export function formatDateYMD(ms: number): string {
  const date = new Date(ms);
  const pad = (n: number): string => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

/**
 * 时刻 → 本地完整日期时间（zh-CN，24 小时制；不含显式字段选择）。
 */
export function formatDateTimeCn(ms: number): string {
  return new Date(ms).toLocaleString('zh-CN', { hour12: false });
}

/**
 * 区间结束时刻：与开始同一自然日只给 HH:MM（列表紧凑），跨日给完整日期时间
 * ——跨零点场次的结束时间只给时分会被误读成当天。
 */
export function formatRangeEnd(startMs: number, endMs: number): string {
  const start = new Date(startMs);
  const end = new Date(endMs);
  const sameDay =
    start.getFullYear() === end.getFullYear() &&
    start.getMonth() === end.getMonth() &&
    start.getDate() === end.getDate();
  return sameDay ? formatTimeHM(endMs) : formatDateTimeCn(endMs);
}

// ==================== 数字 ====================

/**
 * 数字 → 千分位字符串（token 计数等展示共用的单一事实源）。
 */
export function formatNumber(n: number): string {
  return n.toLocaleString();
}

/**
 * 大数 → 紧凑计数标签（"3.6B / 2.4M / 12.5K / 953"）：B（≥1e9）、M（≥1e6）、
 * K（≥1e3）各取一位小数，其余保持千分位。计分板 tokens 等胶囊窄空间展示用。
 */
export function formatCountCompact(n: number): string {
  if (n >= 1e9) return `${(n / 1e9).toFixed(1)}B`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}K`;
  return n.toLocaleString();
}

/**
 * 延迟毫秒 → "850ms" / "1.25s"。
 */
export function formatLatency(ms: number): string {
  if (ms < 1000) {
    return `${ms}ms`;
  }
  return `${(ms / 1000).toFixed(2)}s`;
}

/**
 * 思考行接收中的已用时长：< 60 秒显示 `Ns`（如 `5s`），≥ 60 秒显示 `NmNs`（如 `1m23s`）。
 * 仅供接收中的思考行时间位使用（小时级时长不在此处理）。
 */
export function formatThinkingElapsed(ms: number): string {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return minutes > 0 ? `${minutes}m${seconds}s` : `${seconds}s`;
}

// ==================== LLM 历史页 ====================

/**
 * 费用 → "¥0.001234"（缺省 6 位小数；图表轴等短格式场景可收窄位数）。
 */
export function formatCost(cost: number, fractionDigits = 6): string {
  return `¥${cost.toFixed(fractionDigits)}`;
}

/** 延迟档位样式类（fast / normal / slow） */
export function getLatencyClass(ms: number): string {
  if (ms < 1000) return 'fast';
  if (ms < 5000) return 'normal';
  return 'slow';
}

/** LLM 用途 profile 名 → el-tag 类型色。映射之外的 profile 原样回退 info */
/** el-tag type 属性接受的字面量联合（官方 TagProps['type'] 的取值集合） */
export type ElTagType = 'primary' | 'success' | 'warning' | 'info' | 'danger';

export function getProfileNameTag(profileName: string): ElTagType {
  const tagMap: Record<string, ElTagType> = {
    planner: 'primary',
    replier: 'success',
    summary: 'warning',
    vision: 'danger',
    minecraft: 'info',
    simulator: 'info',
  };
  return tagMap[profileName] ?? 'info';
}

/**
 * 截断文本；空值返回 "-"。
 */
export function truncateText(text: string, maxLength: number): string {
  if (!text) return '-';
  if (text.length <= maxLength) return text;
  return `${text.substring(0, maxLength)}…`;
}

// ==================== 观众档案 ====================

/**
 * 毫秒时刻距今的长文案（"刚刚 / 5 分钟前 / 3 小时前 / 2 天前"，超出当月
 * 回落为日期）。空值（0/null 语义）显示 "—"。
 */
export function relativeAge(ms: number, now: number = Date.now()): string {
  if (!ms) return '—';
  const diffSec = Math.floor((now - ms) / 1000);
  if (diffSec < 60) return '刚刚';
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`;
  if (diffSec < 86_400) return `${Math.floor(diffSec / 3600)} 小时前`;
  if (diffSec < 30 * 86_400) return `${Math.floor(diffSec / 86_400)} 天前`;
  return new Date(ms).toLocaleDateString('zh-CN');
}

/**
 * 已持续时长（毫秒）→ 秒表式标签（"0:40 / 23:45 / 1:23:45"）。
 * 进行中场次的"已播"标签用；消费方配共享时钟逐秒刷新。
 *
 * alwaysHours：固定带小时位（"0:04:00" / "3:01:00"）。短时长与长时长形状一致，
 * 不会把 "5:00"（5 分钟）误读成 5 小时。
 */
export function formatElapsedMs(ms: number, options?: { alwaysHours?: boolean }): string {
  const totalSec = Math.max(0, Math.floor(ms / 1000));
  const sec = totalSec % 60;
  const totalMin = Math.floor(totalSec / 60);
  const min = totalMin % 60;
  const hours = Math.floor(totalMin / 60);
  if (hours === 0 && !options?.alwaysHours) return `${totalMin}:${String(sec).padStart(2, '0')}`;
  return `${hours}:${String(min).padStart(2, '0')}:${String(sec).padStart(2, '0')}`;
}

/**
 * 时长（毫秒）→ 定点秒（"0.85 s"）：TTS 测速等需要秒级数值对比的场景。
 * 内部口径仍是毫秒，本助手只做显示换算；负值按 0 处理。
 */
export function formatSeconds(ms: number, fractionDigits = 2): string {
  return `${(Math.max(0, ms) / 1000).toFixed(fractionDigits)} s`;
}

// ==================== 注入截图 ====================

/**
 * base64 估算字节数 → 人读大小（不满 1KB 显示字节，否则取整 KB）。
 * 占位符标注口径，无需精确到小数。
 */
export function formatImageSize(sizeBytes: number): string {
  if (sizeBytes < 1024) return `${sizeBytes} B`;
  return `${(sizeBytes / 1024).toFixed(0)} KB`;
}
