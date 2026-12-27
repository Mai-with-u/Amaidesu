/**
 * 切片页「打开一场」的事务编排：关预览 → 清核对工作态 → 并行打开录播文件、
 * 切片段与本场记录。
 *
 * 顺序是本模块的实现细节，页面两条进入路径（点选场次、场内刷新）都只调
 * openClipSession，不得自行编排：旧场文件的播放头墙钟与核对中的选中段/草稿
 * 不得带进新场（I/O 标点会把旧墙钟写进新场段）。三路打开彼此独立，慢响应
 * 由各自子域的受理序号守卫丢弃，这里不做额外去重。
 */
export interface ClipSessionOpeningDeps {
  /** 关预览（含撤播放头与就绪轮询；预览子域动作） */
  closePreview: () => void;
  /** 清核对页场次本地工作态（选中段与行草稿；useClipReview.resetForSession） */
  resetSessionWorkState: () => void;
  /** 打开本场录播文件（useClipSessions.openSession） */
  openRecordings: (sessionId: number) => Promise<void>;
  /** 打开本场切片段与密度轨（useClipSegments.openSession） */
  openSegments: (sessionId: number) => Promise<void>;
  /** 打开本场记录流（useSessionRecords.openSession） */
  openRecords: (sessionId: number) => Promise<void>;
}

export function useClipSessionOpening(deps: ClipSessionOpeningDeps) {
  /** 打开（或刷新）一场：先撤上一场的预览与核对工作态，再三路并行取数 */
  async function openClipSession(sessionId: number): Promise<void> {
    deps.closePreview();
    deps.resetSessionWorkState();
    await Promise.all([
      deps.openRecordings(sessionId),
      deps.openSegments(sessionId),
      deps.openRecords(sessionId),
    ]);
  }

  return { openClipSession };
}
