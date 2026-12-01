// 游戏 Agent 工作文档面板的数据流纯逻辑：哪些工具结果会改动文档、事件流里累计
// 出现过几次、工作笔记的展示层解析（括号小节/新增行标记/坐标提取/关键词筛行）。
// 面板按计数增量触发定向刷新（漏接的事件由面板轮询兜底），规则收在这里以便行为测试。

/** 会改动 minecraft 工作文档的工具（tool.result 事件 payload 的 tool_name） */
export const MEMO_TOOL_NAMES: ReadonlySet<string> = new Set([
  'minecraft_notebook',
  'minecraft_todo',
  'minecraft_report',
]);

/** WebSocket 事件条目的最小形状（只关心 type 与 data.tool_name） */
export interface MemoStoreEvent {
  type: string;
  data?: { tool_name?: string } | null;
}

/** 事件流里这些工具结果出现了几次（与上次计数比对，变化即重拉快照） */
export function countMemoToolResults(events: ReadonlyArray<MemoStoreEvent>): number {
  return events.reduce(
    (count, event) =>
      event.type.startsWith('tool.result.') && MEMO_TOOL_NAMES.has(event.data?.tool_name ?? '')
        ? count + 1
        : count,
    0,
  );
}

/** 工作笔记一行的展示视图：行首括号头拆成小节标题（模型自己形成的分段写法），其余原样 */
export interface NotebookLineView {
  /** 原始行文本（筛选与新增标记都按它比较） */
  raw: string;
  /** 行首括号头里的标题（如【星顶计划】→ 星顶计划）；非头行为 null */
  sectionTitle: string | null;
  /** 头行括号后的剩余文字；非头行即整行原文 */
  rest: string;
}

const SECTION_HEADER_RE = /^(?:【(.+?)】|\[(.+?)\])\s*/;

/** 工作笔记全文 → 逐行展示视图；没有括号头的行按原样展示，解析不出小节也不丢内容 */
export function parseNotebookLines(notebook: string): NotebookLineView[] {
  return notebook.split('\n').map(raw => {
    const match = SECTION_HEADER_RE.exec(raw);
    if (!match) return { raw, sectionTitle: null, rest: raw };
    const title = (match[1] ?? match[2] ?? '').trim();
    return { raw, sectionTitle: title, rest: raw.slice(match[0].length) };
  });
}

/** 相对上一份快照，下一份里哪些行是新出现的（笔记是全量覆盖写，按行内容比对标出"这次新增"） */
export function markNewLines(prevLines: string[], nextLines: string[]): boolean[] {
  const prevSet = new Set(prevLines);
  return nextLines.map(line => !prevSet.has(line));
}

export interface CoordinateMatch {
  /** 展示与复制用的紧凑形式（源文本里的空白被去掉，如 `351,65,46`） */
  text: string;
  /** 在源文本中的字符区间 [start, end)，供渲染时切块 */
  start: number;
  end: number;
}

const COORDINATE_RE = /-?\d+,\s*-?\d+,\s*-?\d+/g;

/** 找出文本里的坐标三元组（游戏位置，如 `-339,65,42`；允许逗号后带空白） */
export function findCoordinates(text: string): CoordinateMatch[] {
  return [...text.matchAll(COORDINATE_RE)].map(match => {
    const start = match.index ?? 0;
    return {
      text: match[0].replace(/\s+/g, ''),
      start,
      end: start + match[0].length,
    };
  });
}

export interface NotebookTextSegment {
  kind: 'text' | 'coord';
  text: string;
  /** 在行内的字符偏移（渲染时的列表键用；同段内唯一） */
  start: number;
}

/** 一行文本按坐标三元组切段：坐标段渲染成可点复制的块，其余原样 */
export function splitCoordinateSegments(text: string): NotebookTextSegment[] {
  const segments: NotebookTextSegment[] = [];
  let cursor = 0;
  for (const match of findCoordinates(text)) {
    if (match.start > cursor)
      segments.push({ kind: 'text', text: text.slice(cursor, match.start), start: cursor });
    segments.push({ kind: 'coord', text: text.slice(match.start, match.end), start: match.start });
    cursor = match.end;
  }
  if (cursor < text.length)
    segments.push({ kind: 'text', text: text.slice(cursor), start: cursor });
  return segments;
}

/** 行内容是否命中筛选词（大小写不敏感的子串匹配；空词全命中） */
export function lineMatchesFilter(raw: string, query: string): boolean {
  if (!query) return true;
  return raw.toLowerCase().includes(query.trim().toLowerCase());
}
