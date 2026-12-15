/**
 * 开播引导（直播控制台开播弹窗私有）：场次类型 + 组件意图清单 + 流程单选择 + 开场次提交。
 *
 * 弹窗打开时拉取组件清单与流程单库，把「本次直播要开哪些内容」物化为期望
 * 运行全集；提交经 liveSessionsApi.open({ kind, component_plan }) 单请求完成
 * 开场次 + 意图对齐——勾选的启动、在跑未勾的停止（审单即见调试残留），常驻
 * 主播不受清单影响。上次意图存 localStorage 作下次默认勾选（前端便利，不入
 * 配置契约）。场次类型（正式 / 彩排）每次开播都要明确：默认跟随弹幕接入——
 * 接了 B 站弹幕算正式，没接算彩排；手动选过就以手动为准，且不存进上次意图，
 * 免得一次彩排让下次正式开播默认成彩排。TTS 开播期可见性：弹窗打开时经
 * 配置快照 + 健康墙 tts 域做一次健康检查（服务不可达只提示不拦开播）；引导里
 * 的 TTS 开关写 infra.toml；infra 段变更不走组件对齐，两个方向都要重启进程
 * 才生效——打开后引擎未装配则拦开播，关闭后引擎仍在装配则提示重启前她仍会
 * 出声。不含定时器/订阅/WebSocket，无 keep-alive 生命周期语义。
 */

import { computed, ref } from 'vue';
import { ElMessageBox } from 'element-plus';
import { componentApi, configApi, liveSessionsApi, rundownApi, studioApi, systemApi } from '@/api';
import { getApiErrorMessage } from '@/utils/apiError';
import type {
  ComponentListResponse,
  ComponentPlanReport,
  ComponentRef,
  ComponentSummary,
  ObsSceneState,
  RundownDefinition,
  SessionKind,
} from '@/types';

/** 意图清单条目的选择键（group/name，弹幕变体与勾选项共用） */
function keyOf(item: ComponentSummary): string {
  return `${item.group}/${item.name}`;
}

function keyToRef(key: string): ComponentRef | null {
  const slash = key.indexOf('/');
  if (slash <= 0) return null;
  const group = key.slice(0, slash);
  const name = key.slice(slash + 1);
  if (group !== 'collectors' && group !== 'agents') return null;
  return { group, name };
}

/** B 站弹幕三个接入变体：互斥单选而非复选（三种身份不互通，同时启用无意义） */
const DANMAKU_VARIANTS = ['bili_danmaku', 'bili_danmaku_official', 'bili_danmaku_laplace'] as const;

const DANMAKU_LABELS: Record<string, string> = {
  bili_danmaku: 'B站弹幕（legacy）',
  bili_danmaku_official: 'B站弹幕（官方接口）',
  bili_danmaku_laplace: 'B站弹幕（Laplace 直连）',
};

type PlanGroupId = 'input' | 'video' | 'game' | 'other';

/** 组件内容标签与分组策划表（未知组件落「其他」组兜底，新增组件无需改弹窗代码） */
const COMPONENT_META: Record<string, { label: string; group: PlanGroupId }> = {
  console_input: { label: '控制台输入', group: 'input' },
  stt: { label: '语音转写', group: 'input' },
  live_frame: { label: '画面取帧', group: 'video' },
  minecraft: { label: 'Minecraft', group: 'game' },
  text_adv: { label: '文字冒险', group: 'game' },
  game_2048: { label: '2048', group: 'game' },
};

/** 分组展示顺序与标题（内容视角命名，不用采集器/Agent 系统词） */
const GROUP_ORDER: Array<{ id: PlanGroupId; title: string }> = [
  { id: 'input', title: '直播输入' },
  { id: 'video', title: '画面' },
  { id: 'game', title: '游戏' },
  { id: 'other', title: '其他' },
];

const STORAGE_KEY = 'amaidesu.startStream.plan.v1';

/** localStorage 里的上次开播意图（恢复时逐项校验，失效条目静默丢弃） */
interface SavedPlan {
  keys: string[];
  danmaku: string;
  rundownId: string;
}

function readSavedPlan(): SavedPlan | null {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<SavedPlan>;
    if (!Array.isArray(parsed.keys)) return null;
    return {
      keys: parsed.keys.filter((k): k is string => typeof k === 'string'),
      danmaku: typeof parsed.danmaku === 'string' ? parsed.danmaku : '',
      rundownId: typeof parsed.rundownId === 'string' ? parsed.rundownId : '',
    };
  } catch {
    return null;
  }
}

export function useStartStream() {
  const loading = ref(false);
  const loadError = ref('');
  const submitting = ref(false);
  const submitError = ref('');
  /** 开场响应携带的意图对齐回执（null=尚未提交或请求本身失败） */
  const report = ref<ComponentPlanReport | null>(null);

  /** 可勾选的顶层采集器（附属随 Agent、弹幕变体走单选，均不在列） */
  const collectorItems = ref<ComponentSummary[]>([]);
  /** 可勾选的游戏 Agent（主播 Agent 常驻，不出现） */
  const agentItems = ref<ComponentSummary[]>([]);
  /** Agent 名 → 附属采集器标注（如「附属：身体事件 / 游戏聊天」） */
  const companionNotes = ref<Record<string, string>>({});

  const rundowns = ref<RundownDefinition[]>([]);
  const currentRundownId = ref('');
  const selectedRundownId = ref('');

  /** 勾选的组件键集合（不含弹幕变体） */
  const selectedKeys = ref<string[]>([]);
  /** 弹幕变体注册名，空串 = 不接入 */
  const danmaku = ref('');

  const hasActiveSessionHint = ref(false);

  // ---- TTS 开播期可见性 ----
  /** TTS 基础设施开关（infra.toml [tts].enabled；配置读不到按开） */
  const ttsEnabled = ref(true);
  /** 当前进程语音引擎是否已装配（健康墙 tts 域有 ok/offline 条目即装配在位） */
  const ttsEngineReady = ref(false);
  /** TTS 健康检查/开关的提示文案（只提示不拦开播；空串=无提示） */
  const ttsNotice = ref('');
  /** 引导里打开 TTS 后引擎仍未装配 → 拦开播（infra 段变更需重启进程） */
  const ttsRestartBlock = ref(false);
  /** TTS 开关写盘进行中（防连点重复提交） */
  const ttsSaving = ref(false);

  // ---- 候场倒计时（[prelive]） ----
  /** 配置是否允许候场（infra.toml [prelive].enabled；读不到按允许） */
  const preliveAllowed = ref(true);
  /** 本次是否先进入候场倒计时（仅正式场可用） */
  const preliveEnabled = ref(true);
  /** 候场倒计时秒数（后端按毫秒接收） */
  const preliveDurationSec = ref(300);
  /** 随候场同步给其他端的直播间地址（留空由后端按配置/B站房间号拼接） */
  const preliveStreamUrl = ref('');
  /** 留空时后端将自动拼出的兜底直播间地址预览 */
  const preliveStreamUrlHint = ref('');
  /** OBS 三角色场景当前标注与连通态 */
  const obsScenes = ref<ObsSceneState | null>(null);
  /** 本次提交是否走了候场路径（成功后弹窗文案据此区分） */
  const startedPrelive = ref(false);

  /** 手动选过的场次类型；null = 未手动选，跟随弹幕接入推断 */
  const kindOverride = ref<SessionKind | null>(null);
  /** 本次场次类型：手动选过以手动为准，否则接了 B 站弹幕算正式、没接算彩排 */
  const kind = computed<SessionKind>({
    get: () => kindOverride.value ?? (danmaku.value ? 'live' : 'rehearsal'),
    set: value => {
      kindOverride.value = value;
    },
  });

  /** 分组后的勾选清单（供弹窗按组渲染） */
  const planGroups = computed(() => {
    const byGroup = new Map<PlanGroupId, ComponentSummary[]>();
    for (const item of [...collectorItems.value, ...agentItems.value]) {
      const meta = COMPONENT_META[item.name];
      const groupId: PlanGroupId = meta?.group ?? 'other';
      const bucket = byGroup.get(groupId) ?? [];
      bucket.push(item);
      byGroup.set(groupId, bucket);
    }
    return GROUP_ORDER.map(({ id, title: groupTitle }) => ({
      id,
      title: groupTitle,
      items: byGroup.get(id) ?? [],
    })).filter(group => group.items.length > 0 || group.id === 'input');
  });

  /** 最终期望运行全集 = 勾选项 + 弹幕单选 */
  const planRefs = computed<ComponentRef[]>(() => {
    const refs = selectedKeys.value.map(keyToRef).filter((r): r is ComponentRef => r !== null);
    if (danmaku.value) refs.push({ group: 'collectors', name: danmaku.value });
    return refs;
  });

  /** 提交是否干净成功（无失败项且名单写盘成功） */
  const hasFailures = computed(
    () =>
      !!report.value &&
      (report.value.items.some(i => i.result === 'failed') || report.value.config_error !== ''),
  );

  const failedItems = computed(() => report.value?.items.filter(i => i.result === 'failed') ?? []);

  function labelOf(item: ComponentSummary): string {
    return COMPONENT_META[item.name]?.label ?? DANMAKU_LABELS[item.name] ?? item.name;
  }

  function isChecked(item: ComponentSummary): boolean {
    return selectedKeys.value.includes(keyOf(item));
  }

  function toggle(item: ComponentSummary, checked: boolean): void {
    const key = keyOf(item);
    selectedKeys.value = checked
      ? [...selectedKeys.value, key]
      : selectedKeys.value.filter(k => k !== key);
  }

  /** 从组件全集按上次意图（或现状兜底）恢复默认勾选 */
  function restoreDefaults(components: ComponentListResponse): void {
    const selectable = [...components.collectors, ...components.agents].filter(
      c => !c.owner && c.name !== 'streamer' && !isDanmakuVariant(c.name),
    );
    const saved = readSavedPlan();
    if (saved) {
      selectedKeys.value = saved.keys.filter(k => selectable.some(c => keyOf(c) === k));
      danmaku.value = isDanmakuVariant(saved.danmaku) ? saved.danmaku : '';
      selectedRundownId.value = rundowns.value.some(r => r.rundown_id === saved.rundownId)
        ? saved.rundownId
        : currentRundownId.value;
      return;
    }
    // 首次使用：现状兜底 = 正在运行 ∪ 配置启用；弹幕取唯一在用的变体
    selectedKeys.value = selectable.filter(c => c.is_started || c.is_enabled).map(keyOf);
    const activeVariants = DANMAKU_VARIANTS.filter(v =>
      components.collectors.some(c => c.name === v && (c.is_started || c.is_enabled)),
    );
    danmaku.value = activeVariants.length === 1 ? activeVariants[0] : '';
    selectedRundownId.value = currentRundownId.value;
  }

  function isDanmakuVariant(name: string): boolean {
    return (DANMAKU_VARIANTS as readonly string[]).includes(name);
  }

  /** 弹窗打开时拉取数据（组件清单为主，流程单库失败不阻塞）；顺带做 TTS 健康检查 */
  async function load(activeSessionExists: boolean): Promise<void> {
    loading.value = true;
    loadError.value = '';
    report.value = null;
    submitError.value = '';
    kindOverride.value = null;
    hasActiveSessionHint.value = activeSessionExists;
    ttsNotice.value = '';
    ttsRestartBlock.value = false;
    startedPrelive.value = false;
    try {
      const [componentsRes, rundownRes] = await Promise.all([
        componentApi.getAll(),
        rundownApi.listRundowns().catch(() => null),
      ]);
      const components = componentsRes.data;
      collectorItems.value = components.collectors.filter(
        c => !c.owner && !isDanmakuVariant(c.name),
      );
      agentItems.value = components.agents.filter(c => c.name !== 'streamer');
      companionNotes.value = Object.fromEntries(
        components.agents
          .filter(c => c.name !== 'streamer')
          .map(agent => [
            agent.name,
            components.collectors
              .filter(c => c.owner === agent.name)
              .map(c => COMPONENT_META[c.name]?.label ?? c.name)
              .join(' / '),
          ]),
      );
      rundowns.value = rundownRes?.data.rundowns ?? [];
      currentRundownId.value = rundownRes?.data.current_id ?? '';
      selectedRundownId.value = currentRundownId.value;
      restoreDefaults(components);
    } catch (error) {
      loadError.value = getApiErrorMessage(error, '组件清单加载失败');
    } finally {
      loading.value = false;
    }
    await probeTts();
  }

  async function refreshObsScenes(): Promise<void> {
    const res = await studioApi.getObsScenes().catch(() => null);
    obsScenes.value = res?.data ?? null;
  }

  /** TTS 健康检查与候场/OBS 预探测：开关与地址取配置快照，连接态取健康墙与 OBS 场景接口。 */
  async function probeTts(): Promise<void> {
    const [configRes, healthRes, obsRes] = await Promise.all([
      configApi.getConfig().catch(() => null),
      systemApi.fetchSystemHealth().catch(() => null),
      studioApi.getObsScenes().catch(() => null),
    ]);
    obsScenes.value = obsRes?.data ?? null;
    const cfg = configRes?.data.config as Record<string, unknown> | undefined;
    const ttsSection = cfg?.tts;
    ttsEnabled.value =
      typeof ttsSection === 'object' && ttsSection !== null && 'enabled' in ttsSection
        ? Boolean((ttsSection as { enabled: unknown }).enabled)
        : true;
    const ttsItems = healthRes?.data.domains?.tts ?? [];
    ttsEngineReady.value = ttsItems.some(i => i.state === 'ok' || i.state === 'offline');
    if (ttsEnabled.value && ttsEngineReady.value && ttsItems.some(i => i.state === 'offline')) {
      ttsNotice.value = 'TTS 服务当前不可达（引擎未连接）：仍可开播，但开播后她不会出声';
    }

    // 候场配置：开关允许时才默认勾选（正式场）；时长与直播间地址也取配置默认值
    const prelive = cfg?.prelive as Record<string, unknown> | undefined;
    preliveAllowed.value = !(prelive && prelive.enabled === false);
    preliveEnabled.value = preliveAllowed.value;
    const defaultMs = prelive ? Number(prelive.default_duration_ms) : NaN;
    preliveDurationSec.value =
      Number.isFinite(defaultMs) && defaultMs >= 30_000 ? Math.round(defaultMs / 1000) : 300;
    preliveStreamUrl.value =
      prelive && typeof prelive.stream_url === 'string' ? prelive.stream_url : '';
    let roomHint = '';
    for (const key of ['bili_danmaku', 'bili_danmaku_official', 'bili_danmaku_laplace']) {
      const sec = cfg?.[key] as Record<string, unknown> | undefined;
      const room = sec && typeof sec.room_id === 'string' ? sec.room_id.trim() : '';
      if (room) {
        roomHint = `https://live.bilibili.com/${room}`;
        break;
      }
    }
    preliveStreamUrlHint.value = roomHint;
  }

  /** 引导里的 TTS 开关：写 infra.toml（经配置管线）；打开后引擎未装配则拦开播 */
  async function toggleTts(enabled: boolean): Promise<void> {
    if (ttsSaving.value) return;
    ttsSaving.value = true;
    ttsRestartBlock.value = false;
    const previous = ttsEnabled.value;
    ttsEnabled.value = enabled;
    try {
      await configApi.saveBatch([{ key: 'infra.tts.enabled', value: enabled }]);
    } catch (error) {
      ttsEnabled.value = previous;
      ttsNotice.value = getApiErrorMessage(error, 'TTS 开关保存失败');
      ttsSaving.value = false;
      return;
    }
    ttsSaving.value = false;
    if (enabled && !ttsEngineReady.value) {
      // 引擎未装配：infra 段变更不走组件对齐，必须重启进程才生效——拦住不让开播，
      // 防"以为开了声其实没声"就开场
      ttsRestartBlock.value = true;
      ttsNotice.value = '';
      ElMessageBox.alert(
        'TTS 开关属基础设施段，需重启进程后才生效；重启前不能开播。',
        '需重启进程',
        { confirmButtonText: '知道了' },
      ).catch(() => {});
    } else if (!enabled && ttsEngineReady.value) {
      // 引擎仍在装配：infra 段不热应用，写盘摘不掉运行中的引擎——重启前她仍会出声，
      // 不给"本场不会出声"的承诺
      ttsNotice.value = 'TTS 开关已写入配置：当前进程语音引擎仍在运行，重启进程后才会停止出声';
      ElMessageBox.alert(
        'TTS 开关属基础设施段，需重启进程后才会停止出声；重启前她仍会出声。',
        '需重启进程',
        { confirmButtonText: '知道了' },
      ).catch(() => {});
    } else {
      ttsNotice.value = enabled
        ? 'TTS 已开启：当前进程语音引擎已装配，本次开播可正常出声'
        : 'TTS 已关闭：本场直播她不会出声';
    }
  }

  /** 提交开播：必要时先切流程单，再单请求开场次 + 意图对齐。返回是否干净成功 */
  async function submit(): Promise<boolean> {
    if (ttsRestartBlock.value) {
      // 引导里打开的 TTS 引擎仍未装配，后端 open 也会 409——前端先拦，文案可读
      submitError.value = 'TTS 开关刚在引导里打开，需重启进程后才生效；请重启后再开播';
      return false;
    }
    submitting.value = true;
    submitError.value = '';
    report.value = null;
    startedPrelive.value = false;
    try {
      if (selectedRundownId.value && selectedRundownId.value !== currentRundownId.value) {
        const activateRes = await rundownApi.activate(selectedRundownId.value);
        if (!activateRes.data.success) {
          submitError.value = activateRes.data.message || '流程单切换失败';
          return false;
        }
      }
      // 正式场且勾选候场：先进入倒计时（组件对齐在候场开始时完成），彩排直接开播
      if (preliveEnabled.value && kind.value === 'live') {
        const { data } = await liveSessionsApi.startPrelive({
          kind: kind.value,
          duration_ms: Math.max(30, preliveDurationSec.value) * 1000,
          stream_url: preliveStreamUrl.value.trim() || undefined,
          component_plan: planRefs.value,
        });
        saveSelection();
        report.value = data.plan_report ?? null;
        startedPrelive.value = !hasFailures.value;
        return !hasFailures.value;
      }
      const { data } = await liveSessionsApi.open({
        kind: kind.value,
        component_plan: planRefs.value,
      });
      saveSelection();
      report.value = data.plan_report;
      return !hasFailures.value;
    } catch (error) {
      submitError.value = getApiErrorMessage(
        error,
        kind.value === 'live' ? '开播失败' : '开始彩排失败',
      );
      return false;
    } finally {
      submitting.value = false;
    }
  }

  function saveSelection(): void {
    try {
      const saved: SavedPlan = {
        keys: selectedKeys.value,
        danmaku: danmaku.value,
        rundownId: selectedRundownId.value,
      };
      localStorage.setItem(STORAGE_KEY, JSON.stringify(saved));
    } catch {
      /* 存不了就算了：下次回落现状兜底 */
    }
  }

  return {
    loading,
    loadError,
    submitting,
    submitError,
    report,
    hasFailures,
    failedItems,
    kind,
    planGroups,
    planRefs,
    companionNotes,
    rundowns,
    currentRundownId,
    selectedRundownId,
    selectedKeys,
    danmaku,
    hasActiveSessionHint,
    ttsEnabled,
    ttsEngineReady,
    ttsNotice,
    ttsSaving,
    ttsRestartBlock,
    toggleTts,
    preliveAllowed,
    preliveEnabled,
    preliveDurationSec,
    preliveStreamUrl,
    preliveStreamUrlHint,
    obsScenes,
    refreshObsScenes,
    startedPrelive,
    labelOf,
    DANMAKU_VARIANTS,
    DANMAKU_LABELS,
    isChecked,
    toggle,
    load,
    submit,
  };
}
