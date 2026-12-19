<script setup lang="ts">
/**
 * 直播切片页：左列场次（有录播匹配的），右侧单场的录播文件、本场记录合并视图
 * （记录流为底稿、切片段锚在其上）、预览播放器与时间轴、发起 ffmpeg 切割。
 *
 * 工作流排布：合并视图 + 预览播放器同屏（主工作区），时间轴在其下（微调/建段），
 * 录播素材收成底部聚合条。段的时间在界面上统一用"自开播起"的相对时刻。
 */
import { computed, onMounted, ref, watch } from 'vue';
import { ElMessage, ElMessageBox } from 'element-plus';
import { ArrowDown, Expand, Film, Fold } from '@element-plus/icons-vue';
import { useRoute } from 'vue-router';
import { confirmAction } from '@/utils/confirmAction';
import { formatDateTimeCn, formatDateMD, formatTimeHM } from '@/utils/format';
import { parseSessionDeepLink } from '@/utils/sessionDeepLink';
import { WEEKDAY_NAMES_CN, sessionSummary } from '@/utils/sessionManager';
import { formatLocalDateTime, formatRelClock, parseLocalDateTime } from '@/utils/clipsTime';
import { isEditableTarget } from '@/utils/keyboardTarget';
import {
  matchCatalogEntryName,
  matchSessionFilter,
  sessionSubTitle,
  type SessionMatchFilter,
} from '@/utils/clipsFilters';
import { useClips } from '@/composables/useClips';
import { useClipReview, MIN_SPAN_MS } from '@/composables/useClipReview';
import { useKeepAliveKeydown } from '@/composables/useKeepAliveKeydown';
import { useSessionRecords } from '@/composables/useSessionRecords';
import { CLIP_RECORD_TYPE_LABELS, type ClipRecord } from '@/utils/clipRecords';
import ClipPreviewPlayer from '@/components/clips/ClipPreviewPlayer.vue';
import SegmentTimeline from '@/components/clips/SegmentTimeline.vue';
import RecordStream from '@/components/clips/RecordStream.vue';
import type {
  CatalogEntryInfo,
  ClipConfig,
  ClippedSessionItem,
  ClipSegment,
  ClipSegmentStatus,
  RecordingFileInfo,
} from '@/types/clips';

const {
  sessions,
  sessionsLoading,
  configState,
  configSaving,
  recordings,
  detachedFiles,
  segments,
  sessionDensity,
  detailLoading,
  selecting,
  cutting,
  preview,
  previewConverting,
  previewReadiness,
  refreshPreviewReadiness,
  openPreview,
  closePreview,
  preparePreviews,
  assignRecording,
  detachRecording,
  restoreRecording,
  readCreationTime,
  renameRecording,
  loadRecordingCatalog,
  loadSessions,
  loadConfig,
  saveConfig,
  openSession,
  runSelection,
  createSegment,
  updateSegment,
  deleteSegment,
  mergeSegment,
  cutSegments,
  revealOutput,
} = useClips();

const selectedSessionId = ref<number | null>(null);

// 左侧场次列表折叠：折叠后收成窄把手，把宽度让给播放器
const listCollapsed = ref(false);

// ---- 页内配置卡：草稿独立于读面，保存后端免重启生效 ----
const settingsVisible = ref(false);
const configDraft = ref<ClipConfig | null>(null);

/** 未装配 / 未启用 / 未配录播目录 → 引导配置（自动展开设置卡） */
const needsSetup = computed(() => {
  const state = configState.value;
  if (!state) return false;
  return !state.assembled || !state.config.enabled || !state.config.recording_dir.trim();
});

/**
 * 目录不存在警告只针对"已保存的值"：草稿与已保存的录播目录一致且后端确认
 * 该目录不存在时才提示。输入中拿旧保存值告警会冤枉正在输入的正确路径。
 */
const savedDirMissing = computed(() => {
  const state = configState.value;
  const draft = configDraft.value;
  if (!state || !draft) return false;
  return (
    !state.recording_dir_exists &&
    draft.recording_dir.trim() !== '' &&
    draft.recording_dir.trim() === state.config.recording_dir.trim()
  );
});

watch(configState, state => {
  if (state && configDraft.value === null) {
    configDraft.value = { ...state.config };
  }
  if (state && (!state.assembled || !state.config.enabled || !state.config.recording_dir.trim())) {
    settingsVisible.value = true;
  }
});

async function onSaveSettings(): Promise<void> {
  if (!configDraft.value) return;
  if (configDraft.value.enabled && !configDraft.value.recording_dir.trim()) {
    ElMessage.warning('要先填录播目录才能启用');
    return;
  }
  const ok = await saveConfig(configDraft.value);
  if (ok) {
    settingsVisible.value = false;
    await loadSessions(); // 重装配后场次列表立即可用
  }
}

const selectedSession = computed(
  () => sessions.value.find(item => item.live_session_id === selectedSessionId.value) ?? null,
);

/** 场次终点：进行中场次用当前时刻兜底（时间轴照常可划） */
const sessionEndMs = computed(() => {
  if (!selectedSession.value) return 0;
  return selectedSession.value.ended_at_ms ?? Date.now();
});

// ---- 本场记录（合并视图数据来源）：记录流 + 整场搜索 ----
const {
  records,
  loading: recordsLoading,
  loadingOlder,
  hasMoreOlder,
  eventsPruned,
  searchResults,
  searching,
  openSession: openRecords,
  loadOlder,
  ensureRecordsBefore,
  runSearch,
  exitSearch,
  materialMarkers,
} = useSessionRecords();

/** I/O 与"从这句建段"新段的默认时长（毫秒）= 配置最短片段秒数，未配置兜底 30 秒 */
const defaultSpanMs = computed(() =>
  Math.max(MIN_SPAN_MS, (configState.value?.config.min_segment_seconds ?? 30) * 1000),
);

// ---- 核对工作流（选中/草稿/单行替换/自动前进/入出点标记）收拢在 useClipReview ----
const {
  selectedSegmentId,
  selectedSegment,
  isReviewable,
  draftOf,
  isDirty,
  saveRow,
  onResize,
  onCreate,
  onConfirmSegment,
  onDismissSegment,
  onDeleteSegment,
  mergeTargetOf,
  onMergeNext,
  markSegmentStart,
  markSegmentEnd,
  splitSegmentAt,
  selectSegment,
  resetForSession,
} = useClipReview({
  segments,
  session: computed(() => selectedSession.value),
  sessionEndMs,
  // I/O 无选中段新建段的默认时长 = 配置的最短片段秒数（配置未取到兜底 30 秒）
  defaultSpanMs,
  createSegment,
  updateSegment,
  deleteSegment,
  mergeSegment,
  previewSegment: segment => onPreviewSegment(segment),
});

// 选中段（含核对自动前进）时自动补窗：段起点早于已加载窗口就向前翻页拉取，
// 固定素材面板不用手动"加载更早"（翻满补窗上限仍不够时面板空态给手动出路）
watch(selectedSegmentId, segmentId => {
  if (segmentId === null) return;
  const segment = segments.value.find(s => s.id === segmentId);
  if (segment) void ensureRecordsBefore(segment.start_ms);
});

// ---- 预览播放器：视频交互收拢在 ClipPreviewPlayer，页面只接播放头与就绪 ----
const playerRef = ref<InstanceType<typeof ClipPreviewPlayer> | null>(null);
/** 播放头位置（墙钟毫秒；整场/段级现转/产物都有映射） */
const playheadMs = ref<number | null>(null);

/** 循环区间 = 选中段的墙钟起止（微调切点时反复看这两点之间；无选中段不可用） */
const playerLoopWallRange = computed(() => {
  const segment = selectedSegment.value;
  if (!segment) return null;
  return { startMs: segment.start_ms, endMs: segment.end_ms };
});

function onPlayhead(wallMs: number): void {
  playheadMs.value = wallMs;
}

/** 元数据可读 = 片段/整场已可播（段级现转在此收尾） */
function onPreviewReady(): void {
  previewConverting.value = false;
}

// 预览关闭后时间轴上的播放头一并撤掉
watch(preview, p => {
  if (!p) playheadMs.value = null;
});

// ---- 时间轴吸附开关：状态归页面，经 prop 传给 SegmentTimeline；S 键切换 ----
const snapEnabled = ref(true);

/** Ctrl+Shift+K 按播放头拆分：播放头没定位到时刻时先提示（拆分逻辑在 useClipReview） */
async function onSplitSegmentAtPlayhead(): Promise<void> {
  if (playheadMs.value === null) {
    ElMessage.info('还没有播放位置；先在播放器里把画面放到要拆开的段中间再拆分');
    return;
  }
  await splitSegmentAt(playheadMs.value);
}

/** 核对键盘：Enter 确认当前段、X 弃用（播放键与入出点在播放器组件内监听）；
 *  Ctrl+Shift+K 拆分与 S 吸附开关不依赖选中段，先于核对判定处理。
 *  比共享判定多放行 BUTTON：按钮聚焦时空格/回车仍是按钮自己的语义 */
function interactiveTarget(event: KeyboardEvent): boolean {
  const target = event.target as HTMLElement | null;
  return isEditableTarget(event) || (target !== null && ['BUTTON'].includes(target.tagName));
}

function onReviewKeydown(event: KeyboardEvent): void {
  if (interactiveTarget(event)) return;
  // 拆分键判定只有这一处：Ctrl/Cmd+Shift+K（Premiere 的「所有轨道添加编辑」，
  // 单轨时间轴上即拆分）；不带 Shift 的 Ctrl/Cmd+K 是全局命令面板的呼出键
  if ((event.ctrlKey || event.metaKey) && event.shiftKey && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    void onSplitSegmentAtPlayhead();
    return;
  }
  // 其余带修饰键的组合键（Ctrl+S 另存为、Ctrl+X 剪切等）留给浏览器/系统，
  // 页面快捷键都是单键，不 preventDefault
  if (event.ctrlKey || event.metaKey || event.altKey) return;
  if (event.key === 's' || event.key === 'S') {
    event.preventDefault();
    snapEnabled.value = !snapEnabled.value;
    return;
  }
  const seg = selectedSegment.value;
  if (!seg || !isReviewable(seg)) return;
  if (event.key === 'Enter') {
    event.preventDefault();
    void onConfirmSegment(seg);
  } else if (event.key === 'x' || event.key === 'X') {
    event.preventDefault();
    void onDismissSegment(seg);
  }
}

// 页面在 keep-alive 内：键盘监听随激活态启停，切到别的页面后不得继续响应
useKeepAliveKeydown(onReviewKeydown);

const STATUS_LABELS: Record<ClipSegmentStatus, string> = {
  suggested: 'AI 建议',
  confirmed: '待切',
  cutting: '切割中',
  done: '已出片',
  failed: '失败',
  dismissed: '已弃用',
};

const STATUS_TAG_TYPES: Record<
  ClipSegmentStatus,
  'primary' | 'warning' | 'info' | 'success' | 'danger'
> = {
  suggested: 'primary',
  confirmed: 'warning',
  cutting: 'info',
  done: 'success',
  failed: 'danger',
  dismissed: 'info',
};

/** 待切段 = 非 dismissed 且未在切/已出的段（"生成切片"的默认对象） */
const cuttableSegments = computed(() =>
  segments.value.filter(s => s.status === 'suggested' || s.status === 'confirmed'),
);

const doneCount = computed(() => segments.value.filter(s => s.status === 'done').length);
const failedCount = computed(() => segments.value.filter(s => s.status === 'failed').length);
const dismissedCount = computed(() => segments.value.filter(s => s.status === 'dismissed').length);

// ---- 段状态过滤移入 RecordStream（合并视图组件内）；这里只留全局面需要的计数 ----

// ---- 记录行动作：建段（该时刻为起点铺默认时长）/ 设为选中段起止（无选中段则等同建段）----
async function onCreateFromRecord(record: ClipRecord): Promise<void> {
  await onCreate(record.tsMs, record.tsMs + defaultSpanMs.value);
}

async function onRecordSetStart(record: ClipRecord): Promise<void> {
  if (!selectedSegment.value) {
    await onCreateFromRecord(record);
    return;
  }
  await markSegmentStart(record.tsMs);
}

async function onRecordSetEnd(record: ClipRecord): Promise<void> {
  if (!selectedSegment.value) {
    await onCreateFromRecord(record);
    return;
  }
  await markSegmentEnd(record.tsMs);
}

/** 时间轴素材轨标记：从记录流投影（礼物/醒目留言/上舰/游戏事件），随已加载记录补全 */
const timelineMaterialMarkers = computed(() =>
  materialMarkers.value.map(record => ({
    tsMs: record.tsMs,
    label: CLIP_RECORD_TYPE_LABELS[record.type],
    kind: record.type === 'game_event' ? ('game' as const) : ('paid' as const),
  })),
);

/** 字节数的人类可读形态（选择器行内大小展示用） */
function formatSize(bytes: number): string {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(0)} MB`;
  return `${(bytes / 1024).toFixed(0)} KB`;
}

async function onSelectSession(sessionId: number): Promise<void> {
  selectedSessionId.value = sessionId;
  // 换场先关预览：旧场文件的播放头墙钟不能带进新场（I/O 标点会把旧墙钟写进新场段）
  closePreview();
  resetForSession();
  await Promise.all([openSession(sessionId), openRecords(sessionId)]);
}

async function openSessionSegments(): Promise<void> {
  if (selectedSessionId.value !== null) {
    resetForSession();
    await Promise.all([openSession(selectedSessionId.value), openRecords(selectedSessionId.value)]);
  }
}

// -------------------- 地址栏 ?session= 深链 --------------------

const route = useRoute();

/** 最近一次已应用的 ?session= 原文；同一条深链只应用一次，不抢用户之后的手动换场 */
let appliedSessionDeepLink = '';

/**
 * 场次管理页"去切片"带着 ?session= 跳来时选中那一场。清单里要有这一场才应用
 * （切片页的清单来自录播匹配，不等于全部场次）；清单取回或地址变了都会再看一次。
 */
function applySessionDeepLink(): void {
  const raw = String(route.query.session ?? '').trim();
  if (!raw || raw === appliedSessionDeepLink) return;
  const target = parseSessionDeepLink(raw)[0];
  if (target === undefined || !sessions.value.some(item => item.live_session_id === target)) return;
  appliedSessionDeepLink = raw;
  void onSelectSession(target);
}

watch([() => route.query.session, sessions], applySessionDeepLink, { immediate: true });

async function onRunSelection(): Promise<void> {
  if (!selectedSession.value) return;
  // 弹窗收集本次的重点方向：留空 = 按默认标准；取消则不发起
  let hint = '';
  try {
    const { value } = await ElMessageBox.prompt(
      '这一场想重点找什么内容？AI 会优先挑符合方向的完整事件（留空按默认标准）',
      'AI 选段',
      {
        inputType: 'textarea',
        inputPlaceholder: '本场想重点切的内容方向，可留空',
        confirmButtonText: '开始选段',
        cancelButtonText: '取消',
      },
    );
    hint = (value ?? '').trim();
  } catch {
    return; // 用户取消
  }
  const accepted = await runSelection(selectedSession.value.live_session_id, hint);
  if (accepted) ElMessage.success('AI 选段已受理，完成后段列表自动刷新');
}

async function onCut(segmentIds: number[]): Promise<void> {
  if (!selectedSession.value || segmentIds.length === 0) return;
  const ok = await cutSegments(selectedSession.value.live_session_id, segmentIds);
  if (ok) {
    // 切割是后台任务；状态由下次进入页面/手动刷新/任务终态回读看到
    await openSessionSegments();
  }
}

async function onCutAll(): Promise<void> {
  if (!selectedSession.value) return;
  const targets = cuttableSegments.value;
  if (targets.length === 0) {
    ElMessage.info('没有待切的段');
    return;
  }
  const confirmed = await confirmAction(
    `把 ${targets.length} 段交给 ffmpeg 切割？流复制模式下每段几秒内完成`,
    '发起切割',
  );
  if (confirmed) await onCut(targets.map(s => s.id));
}

async function onCutOne(segment: ClipSegment): Promise<void> {
  await onCut([segment.id]);
}

/** 段卡片"更多"菜单：看产物 / 与下一段合并 / 删除（合并与删除走 confirmAction 二次确认） */
function onSegmentMoreCommand(segment: ClipSegment, command: string): void {
  if (command === 'output') onPreviewOutput(segment);
  else if (command === 'merge-next') void onMergeNext(segment);
  else if (command === 'delete') void onDeleteSegment(segment);
}

/** 列表主行：`11-07 周五 20:30` 形态（同自然年内不带年份，安静） */
function sessionListDate(ms: number): string {
  const date = new Date(ms);
  const pad = (n: number): string => String(n).padStart(2, '0');
  const week = WEEKDAY_NAMES_CN[date.getDay()];
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${week} ${formatTimeHM(ms)}`;
}

/** 场次的 `YYYY-MM-DD` 完整日期（搜索关键字与标题去重用） */
function sessionYearDate(ms: number): string {
  const date = new Date(ms);
  const pad = (n: number): string => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

/** 副行标题段：标题非默认时间名才显示（判定收在 clipsFilters 的共享纯函数里） */
const sessionTitleText = sessionSubTitle;

/** 副行计数段：待切/已出/文件数 */
function sessionCountsText(item: ClippedSessionItem): string {
  return [
    item.pending_count > 0 ? `${item.pending_count} 待切` : '',
    item.done_count > 0 ? `${item.done_count} 已出` : '',
    item.file_count > 1 ? `${item.file_count} 个文件` : '',
  ]
    .filter(Boolean)
    .join(' · ');
}

// ---- 场次列表搜索与状态筛选（纯前端过滤，作用于已加载的场次）----
const sessionQuery = ref('');
const sessionMatchFilter = ref<SessionMatchFilter>('all');

/** 搜索文本：主行日期 + 完整年月日（标题/概览由 matchSessionFilter 直接取字段） */
function sessionSearchText(item: ClippedSessionItem): string {
  return `${sessionListDate(item.started_at_ms)} ${sessionYearDate(item.started_at_ms)}`;
}

const filteredSessions = computed<ClippedSessionItem[]>(() =>
  sessions.value.filter(item =>
    matchSessionFilter(item, sessionQuery.value, sessionMatchFilter.value, sessionSearchText(item)),
  ),
);

/** 筛选是否生效（生效时头部计数显示 X / N 形态） */
const sessionsFilterActive = computed(
  () => sessionQuery.value.trim() !== '' || sessionMatchFilter.value !== 'all',
);

function outputsOf(segment: ClipSegment): string[] {
  return segment.output_path ? segment.output_path.split('\n').filter(Boolean) : [];
}

// ---- 视频预览入口与联动（视频交互本体在 ClipPreviewPlayer）----

/** 打开一场后：预热整场预览缓存 + 刷新各文件的就绪态 */
watch(recordings, list => {
  const paths = list.map(f => f.path);
  void preparePreviews(
    list.filter(f => !f.file_name.toLowerCase().endsWith('.mp4')).map(f => f.path),
  );
  void refreshPreviewReadiness(paths);
});

function fileExtOf(file: RecordingFileInfo): string {
  const match = /\.([a-z0-9]+)$/i.exec(file.file_name);
  return (match?.[1] ?? '').toUpperCase();
}

function onPreviewFile(file: RecordingFileInfo): void {
  holdPauseOnLoad.value = false; // 其他预览入口不受拖动浏览的暂停标记影响
  void openPreview({
    sourcePath: file.path,
    title: `整段素材：${file.file_name}`,
    seekWallMs: file.started_at_ms,
    durationMs: null,
  });
}

/** 覆盖某墙钟时刻的录播文件（多文件场按起点选对文件；取不到回落第一份） */
function pickFileForWallMs(wallMs: number): RecordingFileInfo | undefined {
  const covering = recordings.value
    .filter(f => f.started_at_ms <= wallMs)
    .sort((a, b) => b.started_at_ms - a.started_at_ms);
  return covering[0] ?? recordings.value[0];
}

/** 核对预览：整场就绪自由浏览全场；未就绪现转段窗口（前后各留 5 秒上下文） */
const REVIEW_CONTEXT_MS = 5000;

function onPreviewSegment(segment: ClipSegment): void {
  holdPauseOnLoad.value = false; // 其他预览入口不受拖动浏览的暂停标记影响
  const file = pickFileForWallMs(segment.start_ms);
  if (!file) {
    ElMessage.info('该场没有匹配到录播文件，无法预览');
    return;
  }
  void openPreview({
    sourcePath: file.path,
    title: `源片段：${segment.title || '未命名段'}`,
    seekWallMs: segment.start_ms,
    durationMs: segment.end_ms - segment.start_ms,
    contextMs: REVIEW_CONTEXT_MS,
  });
}

function onPreviewOutput(segment: ClipSegment): void {
  holdPauseOnLoad.value = false; // 其他预览入口不受拖动浏览的暂停标记影响
  const output = outputsOf(segment)[0];
  if (!output) return;
  void openPreview({
    sourcePath: output,
    title: `产物：${segment.title || '未命名段'}`,
    seekWallMs: segment.start_ms,
    durationMs: segment.end_ms - segment.start_ms,
    wallStartMs: segment.start_ms,
  });
}

/** 时间轴跳转：整场直服中直接改播放位置；否则秒开跳转点附近 ±30 秒的现转窗口。
 *  holdPause=true（拖动浏览结束）时这次加载不自动开播，停在所指时刻。 */
const SEEK_WINDOW_MS = 30000;

function seekPreviewTo(ms: number, holdPause = false): void {
  // 每次跳转都重设标记：拖动浏览置 true，其余入口显式回 false，标记不会残留
  holdPauseOnLoad.value = holdPause;
  const file = pickFileForWallMs(ms);
  const current = preview.value;
  if (file && current?.wholeFile && current.sourcePath === file.path && playerRef.value) {
    // 同一整场已在播：不重建播放器，直接改播放位置
    playerRef.value.seekToWall(ms);
    return;
  }
  if (!file) {
    ElMessage.info('该场没有匹配到录播文件，无法跳转');
    return;
  }
  void openPreview({
    sourcePath: file.path,
    title: `跳转定位：${file.file_name}`,
    seekWallMs: ms,
    durationMs: 0,
    contextMs: SEEK_WINDOW_MS,
  });
}

// ---- 时间轴拖动浏览：拖动中只有整场直服才逐次定位，其余情况松手才开窗口 ----
// 非整场预览（段级现转/产物）每次跳转都要后端现转一段视频，拖动中逐次定位
// 会打出转码风暴；scrub-end 时才用现有 seekPreviewTo 一次定位。

/**
 * 拖动浏览结束的开窗不自动播放（松手保持暂停，剪辑软件通行行为）。
 * 标记在 scrub-end 置位、加载完成（ready）时清除，只对紧随其后那一次加载
 * 生效；期间其他入口（点段块/预览按钮等）打开的预览仍自动开播。
 */
const holdPauseOnLoad = ref(false);

function onScrubStart(): void {
  // 拖动浏览期间视频暂停，松手后保持暂停（剪辑软件的通行行为）
  playerRef.value?.pause();
}

function onScrubSeek(ms: number): void {
  const file = pickFileForWallMs(ms);
  const current = preview.value;
  if (file && current?.wholeFile && current.sourcePath === file.path) {
    playerRef.value?.seekToWall(ms);
  }
}

function onScrubEnd(ms: number): void {
  seekPreviewTo(ms, true);
}

// ---- 归属人工修正：移出 / 恢复 / 匹配（选文件 + 确认开始时刻）----
async function onDetachFile(file: RecordingFileInfo): Promise<void> {
  if (!selectedSession.value) return;
  const ok = await confirmAction(
    `把「${file.file_name}」移出本场？之后可以在录播目录里另选文件匹配。`,
    '移出',
  );
  if (!ok) return;
  await detachRecording(selectedSession.value.live_session_id, file.path);
}

async function onRestoreFile(file: RecordingFileInfo): Promise<void> {
  if (!selectedSession.value) return;
  await restoreRecording(selectedSession.value.live_session_id, file.path);
}

// ---- 匹配录播文件：从录播目录挑一个视频对应到本场 ----
const matcherVisible = ref(false);
const catalogEntries = ref<CatalogEntryInfo[]>([]);
const catalogLoading = ref(false);
const catalogSelected = ref<CatalogEntryInfo | null>(null);
const matchStartText = ref('');
const matchReading = ref(false);
/** 替换模式：匹配成功后把原文件移出本场 */
const replaceTarget = ref<RecordingFileInfo | null>(null);

/** 推算/识别出的开始时刻落在本场时间窗内（±10 分钟余量），或文件名日期与
 *  本场开播同一天 → 选择器置顶推荐。日期线索定位不到时刻，不做窗口判断。 */
function isSuggestedCatalogEntry(entry: CatalogEntryInfo): boolean {
  if (!selectedSession.value) return false;
  const startMs = entry.started_at_ms ?? entry.inferred_start_ms;
  if (startMs !== null) {
    const upper = sessionEndMs.value;
    return selectedSession.value.started_at_ms - 10 * 60 * 1000 <= startMs && startMs <= upper;
  }
  // 只有日期线索的文件：与本场开播日（含提前量跨零点的日子）同一天才推荐
  if (entry.filename_date_ms === null) return false;
  const sessionStart = selectedSession.value.started_at_ms;
  return (
    sameLocalDay(entry.filename_date_ms, sessionStart) ||
    sameLocalDay(entry.filename_date_ms, sessionStart - 10 * 60 * 1000)
  );
}

/** 两个时刻是否同一个本地日历日 */
function sameLocalDay(a: number, b: number): boolean {
  const da = new Date(a);
  const db = new Date(b);
  return (
    da.getFullYear() === db.getFullYear() &&
    da.getMonth() === db.getMonth() &&
    da.getDate() === db.getDate()
  );
}

const sortedCatalogEntries = computed(() => {
  const suggested = catalogEntries.value.filter(isSuggestedCatalogEntry);
  const rest = catalogEntries.value.filter(entry => !isSuggestedCatalogEntry(entry));
  return [...suggested, ...rest];
});

// 弹窗列表文件名筛选（在推荐置顶排序之上再过滤）
const matcherQuery = ref('');
const filteredCatalogEntries = computed(() =>
  sortedCatalogEntries.value.filter(entry => matchCatalogEntryName(entry, matcherQuery.value)),
);

async function openMatcher(replace?: RecordingFileInfo): Promise<void> {
  replaceTarget.value = replace ?? null;
  catalogSelected.value = null;
  matcherQuery.value = '';
  matcherVisible.value = true;
  catalogLoading.value = true;
  try {
    catalogEntries.value = await loadRecordingCatalog();
  } finally {
    catalogLoading.value = false;
  }
  if (catalogEntries.value.length === 0) {
    ElMessage.info('录播目录里没有找到视频文件；确认录播目录配置正确');
  }
}

function selectCatalogEntry(entry: CatalogEntryInfo): void {
  catalogSelected.value = entry;
  // 时刻预填优先级：识别出的开始时刻 > 推算窗起点 > 本场开播时刻
  const startMs =
    entry.started_at_ms ?? entry.inferred_start_ms ?? selectedSession.value?.started_at_ms;
  matchStartText.value =
    startMs === null || startMs === undefined ? '' : formatLocalDateTime(startMs);
}

/** 从视频容器元数据（ffprobe creation_time）读录制时刻填入输入框 */
async function onReadMatchMetadata(): Promise<void> {
  if (!catalogSelected.value) return;
  matchReading.value = true;
  try {
    const moment = await readCreationTime(catalogSelected.value.path);
    if (moment === null) {
      ElMessage.info('视频元数据里没有录制时刻（该容器未写入 creation_time）');
      return;
    }
    matchStartText.value = formatLocalDateTime(moment);
  } finally {
    matchReading.value = false;
  }
}

async function onConfirmMatch(): Promise<void> {
  const session = selectedSession.value;
  const target = catalogSelected.value;
  if (!session || !target) return;
  const startMs = parseLocalDateTime(matchStartText.value);
  if (startMs === null) {
    ElMessage.warning('开始时刻格式不认识；用 YYYY-MM-DD HH:mm:ss');
    return;
  }
  const assigned = await assignRecording(session.live_session_id, target.path, startMs);
  if (!assigned) return;
  if (replaceTarget.value && replaceTarget.value.path !== target.path) {
    await detachRecording(session.live_session_id, replaceTarget.value.path);
    replaceTarget.value = null;
  }
  matcherVisible.value = false;
}

// ---- WebUI 改名（同目录、扩展名不可改；归属覆盖随新路径迁移）----
const renameDialogVisible = ref(false);
const renameTarget = ref<{ path: string; file_name: string } | null>(null);
const renameNewName = ref('');

function onRenameFile(file: { path: string; file_name: string }): void {
  if (!selectedSession.value) return;
  renameTarget.value = file;
  renameNewName.value = file.file_name;
  renameDialogVisible.value = true;
}

/** 已匹配文件行"更多"菜单：改名 / 移出 */
function onFileMoreCommand(file: RecordingFileInfo, command: string): void {
  if (command === 'rename') onRenameFile(file);
  else if (command === 'detach') void onDetachFile(file);
}

async function onConfirmRename(): Promise<void> {
  if (!selectedSession.value || !renameTarget.value) return;
  const newName = renameNewName.value.trim();
  if (!newName || newName === renameTarget.value.file_name) {
    renameDialogVisible.value = false;
    return;
  }
  const ok = await renameRecording(renameTarget.value.path, newName);
  if (ok) renameDialogVisible.value = false;
}

/** 场次列表刷新：未装配时接口是 503，静默清空不打扰（配置卡才是主入口） */
async function refreshSessions(): Promise<void> {
  if (!configState.value?.assembled) {
    sessions.value = [];
    return;
  }
  await loadSessions();
}

onMounted(async () => {
  const state = await loadConfig();
  // 服务未装配时场次列表接口是 503，先看配置再决定拉不拉列表
  if (state?.assembled) await loadSessions();
});
</script>

<template>
  <div class="clips-shell">
    <div class="clips-page" :class="{ 'is-list-collapsed': listCollapsed }">
      <aside class="md-list-panel" :class="{ 'is-collapsed': listCollapsed }" aria-label="场次列表">
        <button
          v-if="listCollapsed"
          class="clip-list-expand-handle"
          type="button"
          aria-label="展开场次列表"
          @click="listCollapsed = false"
        >
          <el-icon><Expand /></el-icon>
          <span class="clip-list-expand-label">场 次</span>
        </button>
        <template v-else>
          <header class="md-list-header">
            <div class="md-list-header-main">
              <h2 class="md-list-title">直播切片</h2>
              <span class="md-list-count">
                <span v-if="sessionsFilterActive" class="md-list-count-total">
                  {{ filteredSessions.length }} / {{ sessions.length }} 场
                </span>
                <span v-else class="md-list-count-total">共 {{ sessions.length }} 场</span>
              </span>
            </div>
            <div class="md-batch-actions">
              <el-button
                size="small"
                :loading="sessionsLoading"
                :disabled="!configState?.assembled"
                @click="refreshSessions"
                >刷新</el-button
              >
              <el-button size="small" text aria-label="折叠场次列表" @click="listCollapsed = true">
                <el-icon><Fold /></el-icon>
              </el-button>
            </div>
          </header>
          <div class="clip-list-filters">
            <el-input
              v-model="sessionQuery"
              size="small"
              class="clip-list-search"
              placeholder="搜索标题/概要"
              clearable
              aria-label="搜索场次标题或概要"
            />
            <el-select
              v-model="sessionMatchFilter"
              size="small"
              class="clip-list-match"
              aria-label="按录播匹配状态筛选场次"
            >
              <template #prefix><span class="clip-filter-cap">匹配</span></template>
              <el-option label="全部" value="all" />
              <el-option label="未匹配录播" value="unmatched" />
              <el-option label="已匹配" value="matched" />
            </el-select>
          </div>
          <div v-loading="sessionsLoading" class="md-list">
            <button
              v-for="item in filteredSessions"
              :key="item.live_session_id"
              class="md-row clip-session-row"
              :class="{
                'is-selected': item.live_session_id === selectedSessionId,
                'is-unmatched': item.file_count === 0,
              }"
              type="button"
              @click="onSelectSession(item.live_session_id)"
            >
              <span class="clip-session-main">
                <span class="clip-session-date">{{ sessionListDate(item.started_at_ms) }}</span>
                <span class="clip-session-sub">
                  <span v-if="sessionTitleText(item)" class="clip-sub-seg">{{
                    sessionTitleText(item)
                  }}</span>
                  <span v-if="item.file_count === 0" class="clip-sub-seg is-warning"
                    >无匹配录播文件</span
                  >
                  <span v-if="sessionCountsText(item)" class="clip-sub-seg">{{
                    sessionCountsText(item)
                  }}</span>
                </span>
                <span
                  v-if="sessionSummary(item).text"
                  class="clip-session-overview"
                  :title="sessionSummary(item).text"
                  ><span v-if="sessionSummary(item).fromNotes" class="meta-chip">备注</span
                  >{{ sessionSummary(item).text }}</span
                >
              </span>
            </button>
            <div v-if="!sessionsLoading && sessions.length === 0" class="md-list-empty">
              还没有任何直播场次记录。文件名识别不了的录制文件（如自定义命名的 OBS
              录像）会自动读视频元数据里的录制时刻归场；读不到的选中场次后在顶部 「N
              个录播文件」里人工指派。
            </div>
            <div
              v-else-if="!sessionsLoading && sessions.length > 0 && filteredSessions.length === 0"
              class="md-list-empty"
            >
              没有符合筛选条件的场次；换个关键字或清空状态筛选。
            </div>
          </div>
        </template>
      </aside>

      <section class="md-detail-panel">
        <header class="md-detail-header clip-detail-header">
          <div class="md-detail-title-row">
            <h2 class="md-detail-name">{{ selectedSession?.title || '直播切片' }}</h2>
            <span v-if="selectedSession" class="md-type-chip"
              >#{{ selectedSession.live_session_id }}</span
            >
            <span v-if="selectedSession" class="clip-head-stat">
              {{ formatDateTimeCn(selectedSession.started_at_ms) }} 起播 ·
              <el-popover trigger="click" placement="bottom-start" :width="480">
                <template #reference>
                  <button
                    type="button"
                    class="clip-files-trigger"
                    :class="{ 'is-unmatched': recordings.length === 0 }"
                    title="自动识别失败时，从这里手动把录播目录里的视频对应到本场"
                  >
                    <el-icon class="clip-files-trigger-icon"><Film /></el-icon>
                    <span>
                      {{ recordings.length }} 个录播文件<template v-if="detachedFiles.length">
                        · {{ detachedFiles.length }} 个已移出</template
                      >
                    </span>
                    <el-icon class="clip-files-trigger-caret"><ArrowDown /></el-icon>
                  </button>
                </template>
                <div class="clip-files-pop-head">
                  <span class="clip-files-title">本场的录像文件</span>
                  <span class="clip-files-count">
                    {{ recordings.length }} 个在场<template v-if="detachedFiles.length"
                      >· {{ detachedFiles.length }} 个已移出</template
                    >
                  </span>
                  <el-button size="small" type="primary" plain @click="openMatcher()"
                    >+ 匹配录播文件</el-button
                  >
                </div>
                <ul v-if="recordings.length || detachedFiles.length" class="clip-file-list">
                  <li v-for="file in recordings" :key="file.path" class="clip-file-row">
                    <div class="clip-file-info">
                      <span class="clip-file-name" :title="file.file_name">{{
                        file.file_name
                      }}</span>
                      <span class="clip-file-time">
                        自
                        {{ formatRelClock(file.started_at_ms - selectedSession.started_at_ms) }} 起
                        <template v-if="file.started_at_source !== 'filename'"
                          >· 按时间自动识别</template
                        >
                        · {{ fileExtOf(file) }} ·
                        {{ previewReadiness[file.path] ? '预览就绪' : '首次预览现转' }}
                      </span>
                    </div>
                    <div class="clip-file-actions">
                      <el-button size="small" text type="primary" @click="onPreviewFile(file)"
                        >预览</el-button
                      >
                      <el-button size="small" text @click="openMatcher(file)">替换</el-button>
                      <el-dropdown
                        trigger="click"
                        @command="(command: string) => onFileMoreCommand(file, command)"
                      >
                        <el-button size="small" text aria-label="更多操作">⋯</el-button>
                        <template #dropdown>
                          <el-dropdown-menu>
                            <el-dropdown-item command="rename">改名</el-dropdown-item>
                            <el-dropdown-item command="detach" class="clip-more-danger"
                              >移出本场</el-dropdown-item
                            >
                          </el-dropdown-menu>
                        </template>
                      </el-dropdown>
                    </div>
                  </li>
                  <li
                    v-for="file in detachedFiles"
                    :key="`detached-${file.path}`"
                    class="clip-file-row is-detached"
                  >
                    <div class="clip-file-info">
                      <span class="clip-file-name" :title="file.file_name">{{
                        file.file_name
                      }}</span>
                      <span class="clip-file-time">已被移出本场（人工）</span>
                    </div>
                    <div class="clip-file-actions">
                      <el-button size="small" text @click="onRenameFile(file)">改名</el-button>
                      <el-button size="small" text @click="onRestoreFile(file)">恢复</el-button>
                    </div>
                  </li>
                </ul>
                <div v-else class="clip-files-empty">
                  这场还没有对应到录像文件。点上方「+
                  匹配录播文件」，从录播目录里选一个视频对应过来。
                </div>
              </el-popover>
              · {{ segments.length }} 个切片段
              <span class="clip-meta-chip is-cut">{{ cuttableSegments.length }} 待切</span>
              <span v-if="doneCount" class="clip-meta-chip is-done">{{ doneCount }} 已出片</span>
              <span v-if="failedCount" class="clip-meta-chip is-failed"
                >{{ failedCount }} 失败</span
              >
              <span v-if="dismissedCount" class="clip-meta-chip">{{ dismissedCount }} 已弃用</span>
            </span>
            <span v-else class="clip-head-hint"
              >从左侧选一场开始；录播目录与 ffmpeg 在「设置」里配置，保存即生效</span
            >
          </div>
          <div class="md-detail-actions">
            <el-button
              :type="needsSetup ? 'warning' : 'default'"
              :plain="!needsSetup"
              @click="settingsVisible = !settingsVisible"
            >
              {{ needsSetup ? '先完成配置' : '设置' }}
            </el-button>
            <template v-if="configState?.assembled">
              <el-button type="primary" :loading="selecting" @click="onRunSelection">
                {{ segments.some(s => s.origin === 'ai') ? '重新 AI 选段' : 'AI 选段' }}
              </el-button>
              <el-button text :loading="detailLoading" @click="openSessionSegments">刷新</el-button>
              <el-button
                type="success"
                :loading="cutting"
                :disabled="cuttableSegments.length === 0"
                @click="onCutAll"
              >
                生成切片（{{ cuttableSegments.length }} 段）
              </el-button>
            </template>
          </div>
        </header>

        <div v-if="settingsVisible && configDraft" class="clip-section clip-settings-card">
          <h3 class="clip-section-title">
            切片设置<span class="clip-settings-hint">保存即生效，不用重启</span>
          </h3>
          <el-form label-width="110px" class="clip-settings-form" @submit.prevent>
            <el-form-item label="启用切片">
              <el-switch v-model="configDraft.enabled" />
            </el-form-item>
            <el-form-item label="录播目录">
              <el-input
                v-model="configDraft.recording_dir"
                placeholder="录播文件所在目录（录播姬、OBS 或其他录制软件均可）"
              />
              <div v-if="savedDirMissing" class="clip-dir-warning">
                该目录当前不存在，检查盘符与路径拼写
              </div>
            </el-form-item>
            <el-form-item label="ffmpeg 路径">
              <el-input
                v-model="configDraft.ffmpeg_path"
                placeholder="留空 = 使用 PATH 上的 ffmpeg"
              />
            </el-form-item>
            <el-form-item label="输出目录">
              <el-input
                v-model="configDraft.output_dir"
                placeholder="留空 = 录播目录下的 切片 子目录"
              />
            </el-form-item>
            <el-collapse class="clip-advanced">
              <el-collapse-item title="高级" name="advanced">
                <el-form-item label="LLM 档位">
                  <el-input
                    v-model="configDraft.llm_profile"
                    placeholder="AI 选段用的 model.toml 档位引用名"
                  />
                </el-form-item>
                <el-form-item label="重编码切片">
                  <el-switch v-model="configDraft.reencode" />
                  <span class="clip-settings-hint"
                    >开 = 边界精确到帧但接近实时速度；关 = 流复制秒级出片（边界可能差几秒）</span
                  >
                </el-form-item>
                <el-form-item label="片段时长(秒)">
                  <el-input-number
                    v-model="configDraft.min_segment_seconds"
                    :min="5"
                    :max="3600"
                    controls-position="right"
                  />
                  <span class="clip-time-sep">~</span>
                  <el-input-number
                    v-model="configDraft.max_segment_seconds"
                    :min="10"
                    :max="7200"
                    controls-position="right"
                  />
                </el-form-item>
              </el-collapse-item>
            </el-collapse>
            <el-form-item>
              <el-button type="primary" :loading="configSaving" @click="onSaveSettings"
                >保存并生效</el-button
              >
              <el-button @click="settingsVisible = false">收起</el-button>
            </el-form-item>
          </el-form>
        </div>

        <template v-if="selectedSession && configState?.assembled">
          <div class="clip-workspace">
            <section class="clip-card clip-player-col">
              <ClipPreviewPlayer
                ref="playerRef"
                :preview="preview"
                :preview-converting="previewConverting"
                :pause-on-load="holdPauseOnLoad"
                :can-mark="!!preview"
                :session-start-ms="selectedSession?.started_at_ms ?? 0"
                :loop-wall-range="playerLoopWallRange"
                @playhead="onPlayhead"
                @ready="onPreviewReady"
                @close="closePreview"
                @mark-start="wall => markSegmentStart(wall)"
                @mark-end="wall => markSegmentEnd(wall)"
              >
                <template #empty>
                  <template v-if="segments.length > 0">
                    <p class="clip-player-empty-stat">
                      本场 {{ formatRelClock(sessionEndMs - selectedSession.started_at_ms) }} · 待切
                      {{ cuttableSegments.length }} · 已出 {{ doneCount
                      }}<template v-if="failedCount"> · 失败 {{ failedCount }}</template>
                    </p>
                    <el-button
                      type="primary"
                      plain
                      size="small"
                      @click="onPreviewSegment(segments[0])"
                      >预览第一段</el-button
                    >
                  </template>
                  <p v-else class="clip-player-empty-stat">
                    还没有切片段，先点「AI 选段」或拖时间轴建段
                  </p>
                  <p class="clip-player-empty-hint">播放器固定在这里，调段不用来回滚</p>
                </template>
              </ClipPreviewPlayer>
            </section>

            <section class="clip-card clip-stream-col">
              <RecordStream
                :records="records"
                :segments="segments"
                :selected-segment-id="selectedSegmentId"
                :session-start-ms="selectedSession.started_at_ms"
                :playhead-ms="playheadMs"
                :loading="recordsLoading"
                :loading-older="loadingOlder"
                :has-more-older="hasMoreOlder"
                :events-pruned="eventsPruned"
                :search-results="searchResults"
                :searching="searching"
                @seek="seekPreviewTo"
                @create-from-record="onCreateFromRecord"
                @set-start="onRecordSetStart"
                @set-end="onRecordSetEnd"
                @select-segment="selectSegment($event)"
                @search="runSearch"
                @exit-search="exitSearch"
                @load-older="loadOlder"
              >
                <template #segment-head="{ segment, selected }">
                  <div
                    class="clip-segment-row"
                    :class="{
                      'is-selected': selected,
                      'is-dismissed': segment.status === 'dismissed',
                    }"
                    @click="selectSegment(segment.id)"
                  >
                    <div class="clip-segment-main">
                      <div class="clip-segment-top">
                        <el-tag
                          size="small"
                          :type="STATUS_TAG_TYPES[segment.status]"
                          :class="{ 'is-cutting-tag': segment.status === 'cutting' }"
                        >
                          {{ STATUS_LABELS[segment.status] }}
                        </el-tag>
                        <el-tag v-if="segment.origin === 'ai'" size="small" effect="plain"
                          >AI</el-tag
                        >
                        <el-input
                          v-model="draftOf(segment).title"
                          class="clip-title-input"
                          placeholder="片段标题"
                          size="small"
                          @click.stop
                        />
                      </div>
                      <div class="clip-segment-time" @click.stop>
                        <el-input
                          v-model="draftOf(segment).startText"
                          size="small"
                          class="clip-time-input"
                        />
                        <span class="clip-time-sep">~</span>
                        <el-input
                          v-model="draftOf(segment).endText"
                          size="small"
                          class="clip-time-input"
                        />
                        <el-button
                          v-if="isDirty(segment)"
                          size="small"
                          type="primary"
                          @click.stop="saveRow(segment)"
                        >
                          保存
                        </el-button>
                      </div>
                      <p v-if="segment.reason" class="clip-segment-reason">{{ segment.reason }}</p>
                      <p
                        v-if="segment.status === 'failed' && segment.error_message"
                        class="clip-segment-error"
                      >
                        {{ segment.error_message }}
                      </p>
                      <ul v-if="outputsOf(segment).length" class="clip-output-list">
                        <li v-for="path in outputsOf(segment)" :key="path" class="clip-output-item">
                          <span class="clip-output-path" :title="path">{{ path }}</span>
                          <el-button size="small" text type="primary" @click="revealOutput(path)"
                            >打开文件夹</el-button
                          >
                        </li>
                      </ul>
                    </div>
                    <div class="clip-segment-actions" @click.stop>
                      <el-button
                        size="small"
                        type="primary"
                        plain
                        @click="onPreviewSegment(segment)"
                        >预览</el-button
                      >
                      <el-button
                        v-if="segment.status === 'suggested'"
                        size="small"
                        @click="onConfirmSegment(segment)"
                      >
                        确认
                      </el-button>
                      <el-button
                        v-if="segment.status !== 'done' && segment.status !== 'cutting'"
                        size="small"
                        type="success"
                        plain
                        @click="onCutOne(segment)"
                      >
                        切这段
                      </el-button>
                      <el-button
                        v-if="segment.status !== 'dismissed'"
                        size="small"
                        text
                        @click="onDismissSegment(segment)"
                      >
                        弃用
                      </el-button>
                      <el-dropdown
                        class="clip-segment-more"
                        trigger="click"
                        @command="(command: string) => onSegmentMoreCommand(segment, command)"
                      >
                        <el-button size="small" text aria-label="更多操作">⋯</el-button>
                        <template #dropdown>
                          <el-dropdown-menu>
                            <el-dropdown-item v-if="outputsOf(segment).length" command="output"
                              >看产物</el-dropdown-item
                            >
                            <el-dropdown-item
                              v-if="mergeTargetOf(segment) !== null"
                              command="merge-next"
                              >与下一段合并</el-dropdown-item
                            >
                            <el-dropdown-item command="delete" class="clip-more-danger"
                              >删除</el-dropdown-item
                            >
                          </el-dropdown-menu>
                        </template>
                      </el-dropdown>
                    </div>
                  </div>
                </template>
              </RecordStream>
            </section>

            <!-- 时间轴也放在工作区网格里：右列记录流跨全部行撑满整高 -->
            <section v-loading="detailLoading" class="clip-card clip-timeline-card">
              <h3 class="clip-section-title">
                切段时间轴<span class="clip-settings-hint"
                  >按住拖动查看画面 · Ctrl+按住拖动建段 · 滚轮/Ctrl+滚轮缩放 ·
                  拖段边微调（自动吸附，S 开关）· Ctrl+Shift+K 按播放头拆分</span
                >
                <button
                  class="clip-snap-toggle"
                  :class="{ 'is-on': snapEnabled }"
                  type="button"
                  :title="`吸附开关（快捷键 S）：拖段边与建段端点自动对齐播放头、其他段边缘和整秒；当前${snapEnabled ? '开' : '关'}`"
                  @click="snapEnabled = !snapEnabled"
                >
                  吸附
                </button>
              </h3>
              <SegmentTimeline
                :segments="segments"
                :session-start-ms="selectedSession.started_at_ms"
                :session-end-ms="sessionEndMs"
                :selected-id="selectedSegmentId"
                :playhead-ms="playheadMs"
                :density="sessionDensity"
                :material-markers="timelineMaterialMarkers"
                :snap-enabled="snapEnabled"
                @select="selectSegment($event)"
                @select-only="selectSegment($event, false)"
                @resize="onResize"
                @create="onCreate"
                @seek="seekPreviewTo"
                @scrub-start="onScrubStart"
                @scrub-seek="onScrubSeek"
                @scrub-end="onScrubEnd"
              />
            </section>
          </div>
        </template>
        <div v-else class="md-list-empty clip-empty-detail">
          <template v-if="needsSetup"
            >先把上面的切片设置填好保存（不用重启），场次列表就会出现。</template
          >
          <template v-else
            >从左侧选一场直播开始切。没匹配到录像文件的场次也能选，进场后手动匹配。</template
          >
        </div>
      </section>
    </div>

    <el-dialog
      v-model="matcherVisible"
      :title="replaceTarget ? `替换「${replaceTarget.file_name}」` : '匹配录播文件'"
      width="720px"
      top="6vh"
    >
      <p class="clip-matcher-hint">
        从录播目录里选一个视频对应到本场。按时间自动识别失败的文件都在这里，
        标了推算的录制时间或文件名日期供判断；可能属于本场
        <template v-if="sortedCatalogEntries.some(isSuggestedCatalogEntry)">的排在最前面</template
        >。
      </p>
      <el-input
        v-model="matcherQuery"
        size="small"
        class="clip-matcher-filter"
        placeholder="筛选文件名"
        clearable
        aria-label="按文件名筛选录播文件"
      />
      <div v-loading="catalogLoading" class="clip-matcher-list">
        <div
          v-for="entry in filteredCatalogEntries"
          :key="entry.path"
          class="clip-matcher-row"
          :class="{
            'is-suggested': isSuggestedCatalogEntry(entry),
            'is-selected': catalogSelected?.path === entry.path,
          }"
          @click="selectCatalogEntry(entry)"
        >
          <div class="clip-matcher-main">
            <span class="clip-matcher-name" :title="entry.file_name">{{ entry.file_name }}</span>
            <span class="clip-matcher-meta">
              <template v-if="entry.started_at_ms !== null">
                识别为 {{ formatDateTimeCn(entry.started_at_ms) }} 开始
              </template>
              <template v-else-if="entry.inferred_start_ms !== null">
                推算 {{ formatDateTimeCn(entry.inferred_start_ms) }} →
                {{ formatTimeHM(entry.inferred_end_ms ?? 0) }}
              </template>
              <template v-else-if="entry.filename_date_ms !== null">
                文件名日期 {{ formatDateMD(entry.filename_date_ms) }}
              </template>
              <template v-else>读不出录制时间</template>
              · {{ formatSize(entry.size_bytes) }}
              <template v-if="entry.matched_session_ids.length">
                · 已属于 #{{ entry.matched_session_ids.join('、#') }} 场</template
              >
            </span>
          </div>
          <span v-if="isSuggestedCatalogEntry(entry)" class="clip-matcher-badge">可能属于本场</span>
        </div>
        <div v-if="!catalogLoading && catalogEntries.length === 0" class="clip-matcher-empty">
          录播目录里没有找到视频文件；确认录播目录配置正确后重试。
        </div>
        <div
          v-else-if="
            !catalogLoading && catalogEntries.length > 0 && filteredCatalogEntries.length === 0
          "
          class="clip-matcher-empty"
        >
          没有文件名命中「{{ matcherQuery }}」的文件；换个关键字或清空筛选。
        </div>
      </div>
      <el-form label-width="110px" class="clip-matcher-form" @submit.prevent>
        <el-form-item label="录制开始">
          <el-input
            v-model="matchStartText"
            placeholder="YYYY-MM-DD HH:mm:ss"
            :disabled="!catalogSelected"
          >
            <template #append>
              <el-button
                :loading="matchReading"
                :disabled="!catalogSelected"
                @click="onReadMatchMetadata"
                >读元数据</el-button
              >
            </template>
          </el-input>
          <div class="clip-dir-warning">
            切片偏移按这个时刻换算；已按推算/识别结果预填，不对就改。
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="matcherVisible = false">取消</el-button>
        <el-button type="primary" :disabled="!catalogSelected" @click="onConfirmMatch"
          >归入本场</el-button
        >
      </template>
    </el-dialog>

    <el-dialog v-model="renameDialogVisible" title="改名" width="480px">
      <el-form label-width="90px" @submit.prevent>
        <el-form-item label="新文件名">
          <el-input v-model="renameNewName" placeholder="含扩展名；扩展名不可改" />
          <div class="clip-dir-warning">
            改成 录制-房间号-日期-时刻-毫秒-标题.扩展名
            形态即可恢复自动匹配；改名后该文件的人工归属记录跟着迁移
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="renameDialogVisible = false">取消</el-button>
        <el-button type="primary" @click="onConfirmRename">改名</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
@import '@/styles/component-master-detail.css';

/* 与 Agents 页同构：定高 shell + 左定宽列表 + 右自适应详情。
   选中态强调色在页根注入（md- 系列样式依赖这两个变量，Agents 页同法） */
.clips-shell {
  --md-accent: var(--el-color-primary);
  --md-accent-bg: var(--el-color-primary-light-9);

  height: calc(100vh - var(--header-height, 56px) - 2 * var(--spacing-lg, 16px));
  min-height: 640px;
}

.clips-page {
  display: grid;
  grid-template-columns: 264px minmax(0, 1fr);
  gap: 12px;
  height: 100%;
  padding: 12px;
}

/* 场次列表折叠成窄把手后，宽度全数让给详情区 */
.clips-page.is-list-collapsed {
  grid-template-columns: 44px minmax(0, 1fr);
}

/* 详情区网格：左主列（播放器吃剩余高度）+ 右记录流列贯穿全部行（上下滚动的列表
   吃满整高）。时间轴收在左主列下部，高度内容驱动；录像清单收进页头弹层不占网格 */
.clip-workspace {
  display: grid;
  grid-template-columns: minmax(360px, 2fr) minmax(300px, 1fr);
  grid-template-rows: minmax(0, 1fr) auto;
  grid-template-areas:
    'player stream'
    'timeline stream';
  gap: 12px;
  flex: 1;
  min-height: 0;
}

.clip-player-col {
  grid-area: player;
  display: flex;
  flex-direction: column;
  min-height: 0;
}

/* 空态文案是父组件插槽内容，样式留在父作用域；容器在 ClipPreviewPlayer（底色已换主题变量） */
.clip-player-empty-stat {
  margin: 0;
  color: var(--el-text-color-primary);
  font-variant-numeric: tabular-nums;
}

.clip-player-empty-hint {
  margin: 0;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.clip-stream-col {
  grid-area: stream;
  display: flex;
  flex-direction: column;
  min-height: 0;
}

/* 时间轴行：高度内容驱动，不参与伸缩 */
.clip-timeline-card {
  grid-area: timeline;
  padding: 10px 14px;
}

.clip-timeline-card .clip-section-title {
  font-size: 13px;
}

/* 录像清单弹层的头部行：标题+计数在左，匹配按钮右对齐 */
.clip-files-pop-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}

.clip-files-pop-head .el-button {
  margin-left: auto;
}

.clip-files-title {
  font-size: 13px;
  font-weight: 600;
}

.clip-files-count {
  font-size: 12px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}

/* 页头统计里的录播文件入口：胶片图标+链接色+下拉箭头，在一排灰色统计里一眼可辨是开关，
   零匹配时改染警示色提示这场还没配上文件 */
.clip-files-trigger {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  border: none;
  background: transparent;
  padding: 0;
  font: inherit;
  color: var(--el-color-primary);
  cursor: pointer;
  font-variant-numeric: tabular-nums;
}

.clip-files-trigger:hover {
  text-decoration: underline;
}

.clip-files-trigger.is-unmatched {
  color: var(--el-color-warning);
}

.clip-files-trigger-icon {
  font-size: 13px;
}

.clip-files-trigger-caret {
  font-size: 11px;
}

@media (max-width: 1279px) {
  .clip-workspace {
    /* 窄屏单列堆叠：工作区退出伸缩（flex:none 高度=内容自然高）：若留在伸缩流里
       会被兄弟压缩、段列表以 overflow:visible 溢出画到下方卡片上。页面滚动
       统一交详情区外层 */
    grid-template-columns: minmax(0, 1fr);
    grid-template-rows: none;
    grid-template-areas:
      'player'
      'timeline'
      'stream';
    flex: none;
    min-height: 0;
  }

  .clip-stream-col {
    height: 480px;
  }

  .clip-player-col :deep(.clip-player) {
    height: 280px;
    flex: none;
  }

  .clip-player-col :deep(.clip-player-empty) {
    min-height: 220px;
    flex: none;
  }
}

/* 页头单行紧凑态：标题+统计+按钮同排，把纵向空间让给播放器；窄屏放不下时按钮组换行 */
.clip-detail-header {
  align-items: center;
  flex-wrap: wrap;
  padding: 10px 16px;
}

.clip-detail-header .md-detail-name {
  font-size: 17px;
}

.clip-head-stat {
  font-size: 13px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.clip-head-hint {
  font-size: 13px;
  color: var(--text-placeholder);
}

/* 页头 meta 行里的统计小片 */
.clip-meta-chip {
  display: inline-block;
  margin-left: 8px;
  padding: 1px 8px;
  border-radius: 10px;
  font-size: 12px;
  background: var(--el-fill-color);
  color: var(--el-text-color-secondary);
  font-variant-numeric: tabular-nums;
}

.clip-meta-chip.is-cut {
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary);
}

.clip-meta-chip.is-done {
  background: var(--el-color-success-light-9);
  color: var(--el-color-success);
}

.clip-meta-chip.is-failed {
  background: var(--el-color-danger-light-9);
  color: var(--el-color-danger);
}

.clip-session-row {
  display: block;
  width: 100%;
  border: none;
  background: transparent;
  box-shadow: none;
  font: inherit;
  text-align: left;
  padding: 9px 12px;
}

.clip-session-row.is-selected {
  background: var(--md-accent-bg);
  box-shadow: inset 3px 0 0 0 var(--md-accent);
}

/* 未匹配场次：主行日期前加警示圆点（副行的警示文字同色），与已匹配场次拉开视觉差 */
.clip-session-row.is-unmatched .clip-session-date::before {
  content: '';
  display: inline-block;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--color-warning);
  margin-right: 6px;
  vertical-align: 1px;
}

.clip-session-main {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.clip-session-date {
  font-size: 13px;
  color: var(--text-primary);
  font-variant-numeric: tabular-nums;
}

.clip-session-row.is-selected .clip-session-date {
  font-weight: 600;
}

.clip-session-sub {
  font-size: 12px;
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 副行分段：段与段之间补分隔点；警示段（无匹配录播文件）用警示色 */
.clip-sub-seg.is-warning {
  color: var(--color-warning);
}

.clip-sub-seg + .clip-sub-seg::before {
  content: ' · ';
  color: var(--text-secondary);
}

/* 模型写的场次概览：第三行弱化展示，悬停看全文 */
.clip-session-overview {
  font-size: 11px;
  color: var(--text-placeholder);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* "备注"小标：与场次管理页的 meta-chip 同款，标出这一行摘要来自人写的备注 */
.meta-chip {
  flex-shrink: 0;
  padding: 1px 8px;
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-sm);
  background: var(--bg-hover);
  font-size: 12px;
  color: var(--text-secondary);
}

/* 场次列表搜索与状态筛选（仿 LiveObserver 的 sessions-filters） */
.clip-list-filters {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border-color-light);
  flex-shrink: 0;
}

/* 场次列表折叠态：收成窄把手竖条，点它展开回来 */
.md-list-panel.is-collapsed {
  width: 44px;
}

.clip-list-expand-handle {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  border: none;
  background: transparent;
  cursor: pointer;
  color: var(--text-secondary);
  padding: 0;
}

.clip-list-expand-handle:hover {
  color: var(--md-accent);
  background: var(--md-accent-bg);
}

.clip-list-expand-handle .el-icon {
  font-size: 16px;
}

/* 竖排"场 次"提示字 */
.clip-list-expand-label {
  writing-mode: vertical-rl;
  letter-spacing: 6px;
  font-size: 12px;
}

.clip-list-search {
  width: 100%;
}

.clip-list-match {
  width: 100%;
}

.clip-filter-cap {
  font-size: 11px;
  color: var(--text-placeholder);
}

.clip-section {
  margin-bottom: 12px;
}

.clip-settings-card {
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  padding: 12px 16px 4px;
}

.clip-settings-hint {
  margin-left: 10px;
  font-size: 12px;
  font-weight: normal;
  color: var(--el-text-color-secondary);
}

/* 吸附开关：标题旁的小按钮，开时点亮（状态也可用 S 键切换） */
.clip-snap-toggle {
  margin-left: 10px;
  border: 1px solid var(--el-border-color);
  background: var(--el-fill-color-blank);
  border-radius: 4px;
  font-size: 11px;
  color: var(--el-text-color-secondary);
  padding: 1px 8px;
  cursor: pointer;
}

.clip-snap-toggle.is-on {
  color: var(--el-color-primary);
  border-color: var(--el-color-primary-light-5);
}

.clip-settings-form {
  max-width: 640px;
}

.clip-advanced {
  margin-bottom: 18px;
  border: none;
}

.clip-dir-warning {
  width: 100%;
  font-size: 12px;
  color: var(--el-color-danger);
  line-height: 1.6;
}

.clip-card {
  background: var(--bg-card);
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-lg, 8px);
  padding: 14px 18px;
}

.clip-file-list {
  list-style: none;
  margin: 0;
  padding: 0;
}

.clip-file-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 6px 0;
}

.clip-file-row + .clip-file-row {
  border-top: 1px solid var(--border-color-light);
}

.clip-file-row.is-detached {
  opacity: 0.55;
}

.clip-file-info {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.clip-file-actions {
  flex: none;
  display: flex;
  align-items: center;
}

/* 弹层里的录像清单：限高内滚动，文件多时不撑爆弹层 */

.clip-file-list {
  list-style: none;
  margin: 0;
  padding: 0;
  max-height: 320px;
  overflow-y: auto;
}

.clip-files-empty {
  padding: 14px 16px;
  font-size: 13px;
  line-height: 1.8;
  color: var(--el-text-color-secondary);
  border: 1px dashed var(--el-border-color-lighter);
  border-radius: 6px;
}

/* 匹配录播文件选择器 */
.clip-matcher-hint {
  margin: 0 0 10px;
  font-size: 13px;
  line-height: 1.7;
  color: var(--el-text-color-secondary);
}

.clip-matcher-filter {
  margin-bottom: 8px;
}

.clip-matcher-list {
  max-height: 320px;
  overflow-y: auto;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  margin-bottom: 14px;
}

.clip-matcher-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 9px 12px;
  cursor: pointer;
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.clip-matcher-row:last-child {
  border-bottom: none;
}

.clip-matcher-row:hover {
  background: var(--el-fill-color-light);
}

.clip-matcher-row.is-selected {
  background: var(--el-color-primary-light-9);
  box-shadow: inset 3px 0 0 0 var(--el-color-primary);
}

.clip-matcher-row.is-suggested .clip-matcher-name::before {
  content: '';
  display: inline-block;
  width: 6px;
  height: 6px;
  margin-right: 6px;
  border-radius: 50%;
  background: var(--el-color-primary);
  vertical-align: middle;
}

.clip-matcher-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.clip-matcher-name {
  font-size: 13px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.clip-matcher-meta {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  font-variant-numeric: tabular-nums;
}

.clip-matcher-badge {
  flex: none;
  font-size: 11px;
  color: var(--el-color-primary);
  border: 1px solid var(--el-color-primary-light-5);
  border-radius: 10px;
  padding: 1px 8px;
}

.clip-matcher-empty {
  padding: 16px;
  font-size: 13px;
  color: var(--el-text-color-secondary);
}

.clip-matcher-form {
  margin-top: 4px;
}

.clip-file-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.clip-file-time {
  flex: none;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.clip-segment-row {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px 12px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  margin-bottom: 8px;
}

.clip-segment-row.is-selected {
  border-color: var(--el-color-primary-light-5);
  background: var(--el-color-primary-light-9);
}

/* 已弃用段视觉降级：留在"全部"里可查，但不与待核对内容抢注意力 */
.clip-segment-row.is-dismissed {
  opacity: 0.55;
}

.clip-filter-row {
  margin-bottom: 10px;
}

.clip-segment-main {
  flex: 1;
  min-width: 0;
}

.clip-segment-top {
  display: flex;
  align-items: center;
  gap: 8px;
}

.clip-title-input {
  max-width: 320px;
}

.clip-segment-time {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 8px;
}

.clip-time-input {
  width: 96px;
}

.clip-time-sep {
  color: var(--el-text-color-secondary);
}

.clip-segment-reason {
  margin: 6px 0 0;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.clip-segment-error {
  margin: 6px 0 0;
  font-size: 12px;
  color: var(--el-color-danger);
}

.clip-output-list {
  list-style: none;
  margin: 6px 0 0;
  padding: 0;
}

.clip-output-item {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  font-family: monospace;
  min-width: 0;
}

.clip-output-path {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 切割中：tag 前一枚旋转小圈，进度感不打断阅读 */
.clip-tag-cutting::before {
  content: '';
  display: inline-block;
  width: 8px;
  height: 8px;
  margin-right: 4px;
  border: 1.5px solid currentColor;
  border-top-color: transparent;
  border-radius: 50%;
  animation: clip-spin 0.9s linear infinite;
}

@keyframes clip-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .clip-tag-cutting::before {
    animation: none;
  }
}

/* 操作行收进卡片底部：横排小按钮，"更多"菜单靠右 */
.clip-segment-actions {
  flex: none;
  display: flex;
  align-items: center;
  gap: 6px;
}

.clip-segment-actions .el-button + .el-button {
  margin-left: 0;
}

.clip-segment-more {
  margin-left: auto;
}

.clip-more-danger {
  color: var(--el-color-danger);
}

/* 标题与时间输入平时无边框（去框减噪），hover/focus 才显边框提示可编辑 */
.clip-title-input :deep(.el-input__wrapper),
.clip-time-input :deep(.el-input__wrapper) {
  box-shadow: none;
  background: transparent;
}

.clip-title-input:hover :deep(.el-input__wrapper),
.clip-time-input:hover :deep(.el-input__wrapper),
.clip-title-input :deep(.el-input__wrapper.is-focus),
.clip-time-input :deep(.el-input__wrapper.is-focus) {
  box-shadow: 0 0 0 1px var(--el-border-color) inset;
  background: var(--el-fill-color-blank);
}

.clip-empty-detail {
  padding: 40px;
}
</style>
