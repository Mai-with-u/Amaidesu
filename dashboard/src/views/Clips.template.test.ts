// Clips.vue 段卡片操作排布与核对自动前进的源码结构守护测试
//
// 挂载级交互测试见 components/clips/SegmentTimeline.test.ts（happy-dom 环境
// 已具备）；本文件锁的是源码里的关键结构，防止重构时交互语义无声漂移。
//
// 守护的语义：核对阶段的扫描效率——操作按钮收成卡片底部横排（纵向按钮列不再
// 撑高卡片），低频操作（看产物/删除）收进"更多"菜单；确认/弃用后自动跳到
// 下一个待核对段并预览，省掉逐段手动定位。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const sfcSource = readFileSync(fileURLToPath(new URL('./Clips.vue', import.meta.url)), 'utf-8');
const streamSource = readFileSync(
  fileURLToPath(new URL('../components/clips/RecordStream.vue', import.meta.url)),
  'utf-8',
);

describe('段卡片操作排布', () => {
  it('操作区是卡片底部横排，不再是纵向按钮列', () => {
    const css = sfcSource.slice(sfcSource.indexOf('<style scoped>'));
    expect(css).toMatch(/\.clip-segment-row \{[\s\S]*?flex-direction: column/);
    expect(css).toMatch(/\.clip-segment-actions \{[\s\S]*?align-items: center/);
    expect(css).not.toMatch(/\.clip-segment-actions \{[\s\S]*?flex-direction: column/);
  });

  it('主操作（预览/确认/切这段/弃用）仍是独立按钮，弃用为 text 型', () => {
    expect(sfcSource).toContain('@click="onPreviewSegment(segment)"');
    expect(sfcSource).toContain('@click="onConfirmSegment(segment)"');
    expect(sfcSource).toContain('@click="onCutOne(segment)"');
    expect(sfcSource).toMatch(
      /v-if="segment\.status !== 'dismissed'"[\s\S]*?text[\s\S]*?@click="onDismissSegment\(segment\)"/,
    );
  });

  it('看产物与删除收进"更多"下拉菜单，删除走 command 分发', () => {
    expect(sfcSource).toContain(
      '@command="(command: string) => onSegmentMoreCommand(segment, command)"',
    );
    expect(sfcSource).toMatch(/v-if="outputsOf\(segment\)\.length" command="output"/);
    expect(sfcSource).toContain('command="delete"');
    expect(sfcSource).toMatch(/function onSegmentMoreCommand[\s\S]*?'output'[\s\S]*?'delete'/);
    // 删除按钮本体不再直接出现在操作行（只能经菜单触发）
    expect(sfcSource).not.toContain('@click="onDeleteSegment(segment)"');
  });

  it('标题/时间输入平时无边框，hover 或 focus 才显边框', () => {
    const css = sfcSource.slice(sfcSource.indexOf('.clip-title-input :deep(.el-input__wrapper)'));
    expect(css).toMatch(/box-shadow: none/);
    expect(css).toMatch(/\.clip-title-input:hover :deep\(\.el-input__wrapper\)/);
    expect(css).toMatch(/\.el-input__wrapper\.is-focus/);
  });
});

describe('核对工作流与播放器接线', () => {
  it('核对逻辑收拢在 useClipReview，预览联动接到页面播放器入口', () => {
    expect(sfcSource).toContain('useClipReview({');
    expect(sfcSource).toContain('previewSegment: segment => onPreviewSegment(segment)');
    // 页面不再内联核对逻辑（草稿/前进已搬走，行为由 useClipReview.test.ts 锁定）
    expect(sfcSource).not.toContain('function advanceToNextReviewable');
    expect(sfcSource).not.toContain('interface RowDraft');
  });

  it('播放器交互收拢在 ClipPreviewPlayer，页面只转发播放头/就绪/关闭事件（动作本体在预览子域）', () => {
    expect(sfcSource).toContain('<ClipPreviewPlayer');
    expect(sfcSource).toContain('@playhead="setPlayhead"');
    expect(sfcSource).toContain('@ready="ackPreviewReady"');
    expect(sfcSource).toContain('@close="closePreview"');
    // 反向回写已拆：页面不再直接改预览子域的转换等待态
    expect(sfcSource).not.toContain('previewConverting.value');
    // <video> 本体已不在页面（事件绑定随之消失）
    expect(sfcSource).not.toContain('onloadedmetadata');
  });

  it('时间轴的调界/建段事件接到 useClipReview 的同名处理函数', () => {
    expect(sfcSource).toContain('@resize="onResize"');
    expect(sfcSource).toContain('@create="onCreate"');
    expect(sfcSource).toContain('@seek="seekPreviewTo"');
  });

  it('时间轴拖动浏览三事件接到预览定位组合式的处理函数（整场直服门在 usePreviewSeek，由其测试守护）', () => {
    expect(sfcSource).toContain('@scrub-start="onScrubStart"');
    expect(sfcSource).toContain('@scrub-seek="onScrubSeek"');
    expect(sfcSource).toContain('@scrub-end="onScrubEnd"');
  });

  it('点行即预览（行点击与时间轴点块都走 selectSegment），入出点标记接到播放器事件', () => {
    expect(sfcSource).toContain('@click="selectSegment(segment.id)"');
    expect(sfcSource).toContain('@select="selectSegment($event)"');
    // 拖段边松手的"只选中"：不动预览（画面停在边缘保持暂停）
    expect(sfcSource).toContain('@select-only="selectSegment($event, false)"');
    expect(sfcSource).toContain('@mark-start="wall => markSegmentStart(wall)"');
    expect(sfcSource).toContain('@mark-end="wall => markSegmentEnd(wall)"');
    // 入出点在预览打开时即可标（无选中段时 I/O 改为新建段）
    expect(sfcSource).toContain(':can-mark="!!preview"');
    // 核对键盘：Enter 确认 / X 弃用在页面层监听
    expect(sfcSource).toMatch(/function onReviewKeydown[\s\S]*?Enter[\s\S]*?onConfirmSegment/);
    expect(sfcSource).toMatch(/function onReviewKeydown[\s\S]*?'x'[\s\S]*?onDismissSegment/);
  });

  it('状态过滤页签移入合并视图组件：待核对默认聚焦，弃用段置灰样式留在页面槽内', () => {
    expect(streamSource).toMatch(/const segmentFilter = ref<SegmentFilter>\('reviewable'\)/);
    expect(streamSource).toContain('value="reviewable"');
    expect(sfcSource).toContain("'is-dismissed': segment.status === 'dismissed'");
  });

  it('切场走唯一事务入口：选场与场内刷新都只调 openClipSession，页面不再自行编排步骤', () => {
    // 关预览→清核对工作态→并行取数的顺序已收进 useClipSessionOpening，
    // 行为（换场后无预览、无播放头、竞态守卫）由其测试文件的行为用例锁定；
    // 这里锁页面的接线形态：两条路径都没有第三份编排。
    expect(sfcSource).toMatch(
      /async function onSelectSession\(sessionId: number\): Promise<void> \{\s*selectedSessionId\.value = sessionId;\s*await openClipSession\(sessionId\);/,
    );
    expect(sfcSource).toMatch(
      /async function refreshSession\(\): Promise<void> \{\s*if \(selectedSessionId\.value !== null\) await openClipSession\(selectedSessionId\.value\);/,
    );
    expect(sfcSource).toContain('resetSessionWorkState: resetForSession');
    expect(sfcSource).not.toMatch(/closePreview\(\);\s*resetForSession\(\)/);
    expect(sfcSource).not.toMatch(/Promise\.all\(\[openSession/);
  });

  it('地址栏 ?session= 深链接到选中场次的入口：清单取回或地址变了都看一次，同一条深链只应用一次', () => {
    expect(sfcSource).toContain("import { parseSessionDeepLink } from '@/utils/sessionDeepLink';");
    expect(sfcSource).toMatch(
      /function applySessionDeepLink\(\): void \{[\s\S]*?raw === appliedSessionDeepLink[\s\S]*?void onSelectSession\(target\);/,
    );
    expect(sfcSource).toMatch(
      /watch\(\s*\[\(\) => route\.query\.session, sessions\],\s*applySessionDeepLink,\s*\{ immediate: true \},?\s*\);/,
    );
  });

  it('段行更多菜单有合并项：紧邻下一行可合并才出现，走 onMergeNext 二次确认', () => {
    // （\s+ 容忍 prettier 把属性折行，只锁属性顺序不锁排版）
    expect(sfcSource).toMatch(/v-if="mergeTargetOf\(segment\) !== null"\s+command="merge-next"/);
    expect(sfcSource).toContain('与下一段合并');
    expect(sfcSource).toContain("command === 'merge-next'");
    expect(sfcSource).toContain('mergeSegment,'); // 合并动作注入 useClipReview deps
  });

  it('产物行有「打开文件夹」按钮接到 revealOutput', () => {
    expect(sfcSource).toContain('@click="revealOutput(path)"');
    expect(sfcSource).toContain('打开文件夹');
  });

  it('AI 选段先弹窗收集本次重点方向：取消不发起，hint 随请求透传', () => {
    // ElMessageBox.prompt 弹窗（不占常驻空间），取消静默返回
    expect(sfcSource).toContain('ElMessageBox.prompt');
    expect(sfcSource).toMatch(/catch \{\s*return; \/\/ 用户取消/);
    // hint 剥空白后随选段请求透传（空 = 按默认标准）
    expect(sfcSource).toMatch(/hint = \(value \?\? ''\)\.trim\(\);/);
    expect(sfcSource).toMatch(/runSelection\(selectedSession\.value\.live_session_id, hint\)/);
  });

  it('录像清单收进页头弹层：统计文字是触发按钮，零匹配染警示色，底部不再占卡', () => {
    // 头部触发按钮在 el-popover 的 reference 槽里，弹层宽 480、点击触发
    expect(sfcSource).toMatch(
      /<el-popover trigger="click" placement="bottom-start" :width="480">[\s\S]*?class="clip-files-trigger"/,
    );
    // 零匹配信号：触发按钮带 is-unmatched 条件类（警示色），不做载入后自动弹开
    expect(sfcSource).toContain("'is-unmatched': recordings.length === 0");
    // 可发现性修饰：胶片图标+下拉箭头，让这个入口在一排灰色统计里可辨是开关
    expect(sfcSource).toContain('<Film />');
    expect(sfcSource).toContain('<ArrowDown />');
    // 空态引导文案与匹配入口都在弹层内容里
    expect(sfcSource).toContain('这场还没有对应到录像文件');
    expect(sfcSource).toMatch(/clip-files-pop-head[\s\S]*?@click="openMatcher\(\)"/);
    // 旧的折叠条形态已删：折叠条按钮、展开状态与工作区 files 网格区都不再存在
    expect(sfcSource).not.toContain('clip-files-toggle');
    expect(sfcSource).not.toContain('filesExpanded');
    expect(sfcSource).not.toMatch(/'files stream'/);
  });

  it('匹配选择器：本场候选置顶推荐、归属冲突标注、时刻按识别/推算预填', () => {
    expect(sfcSource).toMatch(/function isSuggestedCatalogEntry/);
    expect(sfcSource).toContain('已属于 #');
    // 时刻预填优先级：识别出的开始时刻 > 推算窗起点 > 本场开播时刻
    // （\s+ 容忍 prettier 把赋值号后折行，只锁表达式顺序不锁排版）
    expect(sfcSource).toMatch(
      /const startMs =\s+entry\.started_at_ms \?\? entry\.inferred_start_ms \?\? selectedSession\.value\?\.started_at_ms;/,
    );
    expect(sfcSource).toContain('>归入本场<');
    expect(sfcSource).toContain('onConfirmMatch');
  });

  it('自动识别来源标记与替换动线', () => {
    expect(sfcSource).toContain("file.started_at_source !== 'filename'");
    expect(sfcSource).toContain('按时间自动识别');
    expect(sfcSource).toContain('openMatcher(file)'); // 行内「替换」进选择器
    expect(sfcSource).toMatch(/replaceTarget\.value = replace \?\? null/);
  });

  it('弹窗列表带文件名筛选框，空结果与目录空态分开提示', () => {
    expect(sfcSource).toContain('aria-label="按文件名筛选录播文件"');
    expect(sfcSource).toContain('v-for="entry in filteredCatalogEntries"');
    expect(sfcSource).toMatch(/const filteredCatalogEntries = computed/);
    expect(sfcSource).toContain('没有文件名命中');
  });

  it('只有日期线索的文件标文件名日期，并按同日推荐置顶', () => {
    expect(sfcSource).toContain('文件名日期');
    expect(sfcSource).toContain('entry.filename_date_ms === null');
    // 日期线索只做推荐判定，不做时间窗判断（预填链路不变）
    expect(sfcSource).toMatch(/sameLocalDay\(entry\.filename_date_ms, sessionStart\)/);
  });
});

describe('时间轴吸附开关与拆分快捷键', () => {
  it('吸附开关归页面：经 prop 传给时间轴，标题旁有开关按钮，S 键切换状态', () => {
    expect(sfcSource).toContain(':snap-enabled="snapEnabled"');
    expect(sfcSource).toContain('class="clip-snap-toggle"');
    expect(sfcSource).toContain('snapEnabled.value = !snapEnabled.value');
    expect(sfcSource).toMatch(/event\.key === 's' \|\| event\.key === 'S'/);
  });

  it('Ctrl+Shift+K 按播放头拆分接到 useClipReview 的 splitSegmentAt；播放头未定位时先提示', () => {
    expect(sfcSource).toContain('splitSegmentAt,');
    expect(sfcSource).toMatch(
      /function onSplitSegmentAtPlayhead[\s\S]*?playheadMs\.value === null[\s\S]*?splitSegmentAt\(playheadMs\.value\)/,
    );
    // 拆分键判定只有这一处：Ctrl/Cmd+Shift+K（不带 Shift 的 Ctrl/Cmd+K 是命令面板呼出键）
    expect(sfcSource).toMatch(
      /\(event\.ctrlKey \|\| event\.metaKey\) && event\.shiftKey && event\.key\.toLowerCase\(\) === 'k'/,
    );
  });

  it('修饰键守卫：Ctrl+Shift+K 先放行，其余 Ctrl/Meta/Alt 组合不处理不拦截（Ctrl+S 不切换吸附、Ctrl+X 不弃用）', () => {
    // 分支顺序即行为：拆分键判定在守卫之前，S/Enter/X 的判定都在守卫之后——
    // 带修饰键时页面直接返回，裸键才走到各自动作
    const fn = sfcSource.slice(
      sfcSource.indexOf('function onReviewKeydown'),
      sfcSource.indexOf('useKeepAliveKeydown(onReviewKeydown)'),
    );
    expect(fn).toContain("event.key.toLowerCase() === 'k'");
    expect(fn).toContain('if (event.ctrlKey || event.metaKey || event.altKey) return;');
    const guardPos = fn.indexOf('if (event.ctrlKey || event.metaKey || event.altKey) return;');
    expect(fn.indexOf("=== 'k'")).toBeLessThan(guardPos);
    expect(fn.indexOf("=== 's'")).toBeGreaterThan(guardPos);
    expect(fn.indexOf("=== 'Enter'")).toBeGreaterThan(guardPos);
    expect(fn.indexOf("=== 'x'")).toBeGreaterThan(guardPos);
  });

  it('时间轴标题提示文案覆盖吸附开关与拆分快捷键，不写具体数值', () => {
    expect(sfcSource).toContain('拖段边微调（自动吸附，S');
    expect(sfcSource).toContain('Ctrl+Shift+K 按播放头拆分');
  });

  it('页面键盘监听随激活态启停（useKeepAliveKeydown），不再手动挂摘 window 监听', () => {
    expect(sfcSource).toContain('useKeepAliveKeydown(onReviewKeydown)');
    expect(sfcSource).not.toContain("window.addEventListener('keydown'");
    expect(sfcSource).not.toContain("window.removeEventListener('keydown'");
  });
});

describe('场次列表筛选与状态区分', () => {
  it('列表头下有搜索框与匹配状态筛选，列表渲染过滤结果', () => {
    expect(sfcSource).toContain('aria-label="搜索场次标题或概览"');
    expect(sfcSource).toContain('aria-label="按录播匹配状态筛选场次"');
    expect(sfcSource).toContain('v-for="item in filteredSessions"');
    expect(sfcSource).toMatch(/const filteredSessions = computed/);
    expect(sfcSource).toContain('value="unmatched"');
    expect(sfcSource).toContain('value="matched"');
  });

  it('未匹配场次有 is-unmatched 标记：警示圆点与警示色文字', () => {
    expect(sfcSource).toContain("'is-unmatched': item.file_count === 0");
    const css = sfcSource.slice(sfcSource.indexOf('<style scoped>'));
    expect(css).toMatch(/\.clip-session-row\.is-unmatched \.clip-session-date::before/);
    expect(css).toMatch(/\.clip-sub-seg\.is-warning \{[\s\S]*?var\(--color-warning\)/);
    expect(sfcSource).toContain('class="clip-sub-seg is-warning"');
  });

  it('场次概览独立成行弱化展示，悬停可看全文', () => {
    expect(sfcSource).toContain('v-if="sessionSummary(item).text"');
    expect(sfcSource).toMatch(
      /class="clip-session-overview"[\s\S]{0,120}:title="sessionSummary\(item\)\.text"/,
    );
    const css = sfcSource.slice(sfcSource.indexOf('<style scoped>'));
    expect(css).toMatch(/\.clip-session-overview \{[\s\S]*?text-overflow: ellipsis/);
  });

  it('场次行：有备注显示备注不显示概要', () => {
    expect(sfcSource).toContain('sessionSummary(item).fromNotes');
    expect(sfcSource).toMatch(/class="meta-chip"[\s\S]{0,60}>备注</);
    const css = sfcSource.slice(sfcSource.indexOf('<style scoped>'));
    expect(css).toMatch(/\.meta-chip \{/);
  });

  it('筛选生效时头部计数改 X / N 形态，筛选无结果给独立空态', () => {
    expect(sfcSource).toMatch(/v-if="sessionsFilterActive"/);
    expect(sfcSource).toContain('没有符合筛选条件的场次');
  });
});

describe('播放器空态与页头细节', () => {
  it('空态改为概览 + 快捷动作，保留固定播放器说明', () => {
    expect(sfcSource).toContain('class="clip-player-empty-stat"');
    expect(sfcSource).toContain('@click="onPreviewSegment(segments[0])"');
    expect(sfcSource).toContain('播放器固定在这里，调段不用来回滚');
    expect(sfcSource).not.toContain('点右侧段行的「预览」核对切点');
  });

  it('页头"已出片"chip 仅在有已出片时显示，刷新按钮为 text 型', () => {
    expect(sfcSource).toContain('v-if="doneCount" class="clip-meta-chip is-done"');
    expect(sfcSource).toContain('text :loading="detailLoading" @click="refreshSession"');
  });
});

describe('合并视图（本场记录 × 切片段）', () => {
  it('段列表被合并视图替代：记录流占工作区右列，段头经插槽由页面渲染', () => {
    expect(sfcSource).toContain('<RecordStream');
    expect(sfcSource).toContain('#segment-head="{ segment, selected }"');
    // 旧段列表容器与内滚样式不再存在
    expect(sfcSource).not.toContain('clip-segments-col');
    expect(sfcSource).not.toContain('clip-segments-scroll');
  });

  it('记录流事件全部接线：跳转/建段/设起止/选段/搜索/续翻', () => {
    expect(sfcSource).toContain('@seek="seekPreviewTo"');
    expect(sfcSource).toContain('@create-from-record="onCreateFromRecord"');
    expect(sfcSource).toContain('@set-start="onRecordSetStart"');
    expect(sfcSource).toContain('@set-end="onRecordSetEnd"');
    expect(sfcSource).toContain('@select-segment="selectSegment($event)"');
    expect(sfcSource).toContain('@search="runSearch"');
    expect(sfcSource).toContain('@exit-search="exitSearch"');
    expect(sfcSource).toContain('@load-older="loadOlder"');
  });

  it('切场事务收拢三路并行打开：页面把录播/段/记录三路接进 openClipSession，不再自行 Promise.all（并行与竞态守卫由 useClipSessionOpening.test.ts 行为用例锁定）', () => {
    expect(sfcSource).toMatch(/openRecordings,\s*openSegments,\s*openRecords,/);
    expect(sfcSource).toContain('useClipSessionOpening({');
  });

  it('记录建段默认时长 = 配置最短片段秒数（未配置兜底 30 秒），并注入 useClipReview', () => {
    expect(sfcSource).toMatch(/const defaultSpanMs = computed/);
    expect(sfcSource).toContain('min_segment_seconds ?? 30');
    expect(sfcSource).toContain('await onCreate(record.tsMs, record.tsMs + defaultSpanMs.value)');
    expect(sfcSource).toContain('defaultSpanMs,');
  });

  it('无选中段时记录行"设起点/设终点"退化为建段', () => {
    expect(sfcSource).toMatch(
      /async function onRecordSetStart\(record: ClipRecord\): Promise<void> \{\s*if \(!selectedSegment\.value\) \{\s*await onCreateFromRecord/,
    );
    expect(sfcSource).toMatch(
      /async function onRecordSetEnd\(record: ClipRecord\): Promise<void> \{\s*if \(!selectedSegment\.value\) \{\s*await onCreateFromRecord/,
    );
  });

  it('时间轴素材轨接到记录投影（礼物/醒目留言/上舰/游戏事件）', () => {
    expect(sfcSource).toContain(':material-markers="timelineMaterialMarkers"');
    expect(sfcSource).toMatch(/const timelineMaterialMarkers = computed/);
    expect(sfcSource).toContain(
      "record.type === 'game_event' ? ('game' as const) : ('paid' as const)",
    );
  });
});
