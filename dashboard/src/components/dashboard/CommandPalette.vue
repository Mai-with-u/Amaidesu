<!--
  导演命令面板：全局 Ctrl/Cmd+K 呼出的命令列表，把常用干预动作（催主播 /
  控流程单 / 取消催办任务 / 页面跳转）收进一个键盘驱动的浮层。
  动作注册表、关键词过滤与键盘选择的状态机都在本组件内——本组件是这份清单的
  唯一消费者，不与其他页面共享。直播状态来自 useActiveLiveSession
  （开播前专用动作随直播中收起）。

  热键监听的生命周期语义：本组件挂在 App.vue（keep-alive 之外、layout 之上），
  整个应用生命周期只挂载一次——keydown 监听随 mounted 绑定、unmounted 移除，
  不存在 deactivated 后仍响应热键的问题；隐式依赖全局唯一实例，勿放进 keep-alive 页面。
-->
<script setup lang="ts">
import {
  computed,
  onBeforeUnmount,
  onMounted,
  ref,
  watch,
  type ComponentPublicInstance,
} from 'vue';
import { useRouter } from 'vue-router';
import { ElMessage, ElMessageBox } from 'element-plus';
import { getApiErrorMessage } from '@/utils/apiError';
import { confirmAction } from '@/utils/confirmAction';
import { agentsApi, rundownApi, streamerApi, tasksApi } from '@/api';
import { useActiveLiveSession } from '@/composables/live/useActiveLiveSession';

/** 动作执行前需要的文本输入请求（title 为弹窗标题，initial 为输入框预填文案） */
interface CommandInputRequest {
  title: string;
  placeholder: string;
  initial?: string;
}

/** 传给动作执行函数的交互能力集合（弹窗交互由默认实现装配，导航由 router 承接） */
interface CommandRunContext {
  /** 弹文本输入框；用户取消时 resolve null */
  input: (request: CommandInputRequest) => Promise<string | null>;
  /** 弹确认框；resolve true 表示用户确认 */
  confirm: (message: string, title: string) => Promise<boolean>;
  /** 页面跳转（导航组动作专用） */
  navigate: (path: string) => void;
}

/** 注册表中的一个动作：标签面向场控用"动作 + 对象"措辞，禁系统术语 */
interface CommandAction {
  key: string;
  label: string;
  /** 分组名（主播 / 流程单 / 任务 / 导航），同组相邻展示 */
  group: string;
  /** 参与关键词匹配的补充词（如路由路径、英文别名），不展示 */
  keywords?: string;
  /** 危险动作：执行前必须过 confirm（渲染层可据此标红） */
  danger?: boolean;
  /** 直播中隐藏：开播前专用的调试动作，存在进行中场次时不进列表 */
  hideDuringLive?: boolean;
  run: (ctx: CommandRunContext) => Promise<void>;
}

/** 过滤结果的一个分组 */
interface CommandGroupView {
  group: string;
  items: CommandAction[];
}

// —— 命令清单：动作注册表与执行辅助（全部复用 api/index.ts 既有函数，一个都不新增）——

/** 幕后提醒的目标：命令面板的主播组动作都递给她 */
const STREAMER_AGENT_NAME = 'streamer';

/** 默认输入/确认交互：走 element-plus 弹窗与统一确认 helper */
async function promptInput(request: CommandInputRequest): Promise<string | null> {
  try {
    const { value } = await ElMessageBox.prompt(request.placeholder, request.title, {
      confirmButtonText: '确定',
      cancelButtonText: '取消',
      inputValue: request.initial ?? '',
    });
    return value;
  } catch {
    return null;
  }
}

/** 驱动一次流程单控制并按后端回执提示（success=false 时 message 带拒绝原因） */
async function runRundownControl(action: 'pause' | 'resume' | 'next'): Promise<void> {
  const response = await rundownApi.control({ action });
  if (response.data.success) {
    ElMessage.success(
      action === 'pause' ? '流程单已暂停' : action === 'resume' ? '流程单已继续' : '已切到下一环节',
    );
  } else {
    ElMessage.error(response.data.message || '流程单控制未生效');
  }
}

/** 按任务编号或说明关键词在"进行中"任务列表里找唯一任务；找不到/多个命中时提示并返回 null */
async function findRunningTask(keyword: string): Promise<{
  task_id: string;
  instruction: string;
  owner_agent: string;
} | null> {
  const snapshot = await tasksApi.listTasks();
  const needle = keyword.trim().toLowerCase();
  const matches = snapshot.data.running.filter(
    task =>
      task.task_id.toLowerCase().includes(needle) ||
      task.instruction.toLowerCase().includes(needle),
  );
  if (matches.length === 0) {
    ElMessage.warning('没有找到匹配的进行中任务——可换说明里的关键词，或去任务页看任务编号');
    return null;
  }
  if (matches.length > 1) {
    ElMessage.warning(`找到 ${matches.length} 个匹配任务，请换更精确的关键词（如完整任务编号）`);
    return null;
  }
  return matches[0];
}

function createDefaultActions(): CommandAction[] {
  return [
    // —— 主播组 ——
    {
      key: 'streamer.trigger-proactive',
      label: '催一下主播主动发言',
      group: '主播',
      keywords: 'proactive trigger 主动',
      run: async () => {
        const response = await streamerApi.triggerProactive({});
        if (response.data.success) {
          ElMessage.success(response.data.message || '已递上话头——主播经限流判定后开口');
        } else {
          ElMessage.error(response.data.message || '催促未生效');
        }
      },
    },
    {
      key: 'streamer.toggle-proactive',
      label: '打开或关掉主播主动发言',
      group: '主播',
      keywords: 'proactive toggle 开关',
      run: async () => {
        const status = await streamerApi.getStatus();
        const current = status.data.config?.proactive_enabled ?? false;
        const response = await streamerApi.toggleProactive({ enabled: !current });
        ElMessage.success(
          response.data.message || `主动发言已${response.data.enabled ? '打开' : '关掉'}`,
        );
      },
    },
    {
      key: 'streamer.force-reply',
      label: '让主播立刻回应当前话题',
      group: '主播',
      keywords: 'force reply 强制回应',
      // 强制回应是开播前调试工具：直播中不提供（与干预输入条的门控同一裁定）
      hideDuringLive: true,
      run: async () => {
        // 与干预输入条一致：留空 = 主播自由发挥，后台执行，结果落时间线决策卡
        const response = await streamerApi.testDecision({ forced: true, proactive: true });
        if (response.data.success) {
          if (response.data.plan?.should_reply) {
            ElMessage.success('主播已回应（详见时间线决策卡）');
          } else {
            ElMessage.info('本轮主播未回应（详见时间线决策卡）');
          }
        } else {
          ElMessage.error(response.data.message || '回应未执行成功');
        }
      },
    },
    {
      key: 'streamer.prompt',
      label: '给主播递一句幕后提醒',
      group: '主播',
      keywords: 'prompt 提醒 递话',
      run: async ctx => {
        const text = await ctx.input({
          title: '给主播的幕后提醒',
          placeholder: '想提醒主播的话（必达送达）',
        });
        if (!text) return;
        await agentsApi.promptAgent(STREAMER_AGENT_NAME, text);
        ElMessage.success('已递到主播手里——下个决策回合她一定看到');
      },
    },
    // —— 流程单组 ——
    {
      key: 'rundown.pause',
      label: '暂停流程单',
      group: '流程单',
      keywords: 'rundown pause',
      run: async () => runRundownControl('pause'),
    },
    {
      key: 'rundown.resume',
      label: '继续流程单',
      group: '流程单',
      keywords: 'rundown resume',
      run: async () => runRundownControl('resume'),
    },
    {
      key: 'rundown.next',
      label: '流程单切到下一环节',
      group: '流程单',
      keywords: 'rundown next',
      run: async () => runRundownControl('next'),
    },
    {
      key: 'rundown.goto',
      label: '流程单跳到指定环节',
      group: '流程单',
      keywords: 'rundown goto 跳转',
      run: async ctx => {
        const raw = await ctx.input({
          title: '跳到第几个环节？',
          placeholder: '输入环节序号（从 1 数起）',
        });
        if (!raw) return;
        const seq = Number.parseInt(raw.trim(), 10);
        if (!Number.isInteger(seq) || seq < 1) {
          ElMessage.warning('请输入从 1 数起的环节序号');
          return;
        }
        const state = await rundownApi.getState();
        const segment = state.data.segments[seq - 1];
        if (!segment) {
          ElMessage.warning(`当前流程单共 ${state.data.segments.length} 个环节，没有第 ${seq} 个`);
          return;
        }
        const response = await rundownApi.control({ action: 'goto', segment_id: segment.id });
        if (response.data.success) {
          ElMessage.success(`已跳到「${segment.title}」`);
        } else {
          ElMessage.error(response.data.message || '跳转未生效');
        }
      },
    },
    // —— 任务组 ——
    {
      key: 'tasks.cancel',
      label: '取消一个进行中的任务',
      group: '任务',
      keywords: 'cancel task 取消',
      danger: true,
      run: async ctx => {
        const keyword = await ctx.input({
          title: '取消哪个任务？',
          placeholder: '输入任务编号，或任务说明里的关键词',
        });
        if (!keyword) return;
        const task = await findRunningTask(keyword);
        if (!task) return;
        const confirmed = await ctx.confirm(
          `确定取消任务「${task.instruction}」（${task.task_id}）吗？任务会被立刻停手，已做的部分不会回退。`,
          '取消任务',
        );
        if (!confirmed) return;
        await agentsApi.cancelAgentTask(task.owner_agent, task.task_id);
        ElMessage.success('已取消该任务');
      },
    },
    {
      key: 'tasks.urge',
      label: '催一下执行任务的 Agent',
      group: '任务',
      keywords: 'urge task 催办',
      run: async ctx => {
        const keyword = await ctx.input({
          title: '催办哪个任务？',
          placeholder: '输入任务编号，或任务说明里的关键词',
          initial: '请加快推进手头正在做的任务；如有阻塞，说明卡在哪里。',
        });
        if (!keyword) return;
        const task = await findRunningTask(keyword);
        if (!task) return;
        // 关键词与催办文案合并在同一次输入里不够清晰：再取一次输入专门编辑催办文案
        const text = await ctx.input({
          title: `催办「${task.instruction}」——递给 ${task.owner_agent} 的话`,
          placeholder: '催办文案（会作为幕后提醒必达送达）',
          initial: '请加快推进手头正在做的任务；如有阻塞，说明卡在哪里。',
        });
        if (!text) return;
        await agentsApi.promptAgent(task.owner_agent, text);
        ElMessage.success(`已把催办递给 ${task.owner_agent}`);
      },
    },
    // —— 导航组（标签与路径对齐 router/index.ts）——
    ...(
      [
        { label: '去直播控制台', path: '/live', keywords: 'live 直播' },
        { label: '去 Agent 一览页', path: '/agents', keywords: 'agents' },
        { label: '去采集器页', path: '/collectors', keywords: 'collectors' },
        { label: '去工具页', path: '/tools', keywords: 'tools' },
        { label: '去记忆页', path: '/memory', keywords: 'memory 记忆' },
        { label: '去观众页', path: '/viewers', keywords: 'viewers 观众' },
        { label: '去事件页', path: '/eventlog', keywords: 'event 事件' },
        { label: '去日志页', path: '/logs', keywords: 'logs 日志' },
        { label: '去 LLM 用量页', path: '/llm/usage', keywords: 'llm usage 用量' },
        { label: '去流程单编排页', path: '/outline', keywords: 'outline rundown 编排' },
        { label: '去设置页', path: '/settings', keywords: 'settings 设置' },
      ] satisfies { label: string; path: string; keywords: string }[]
    ).map(
      (entry): CommandAction => ({
        key: `nav.${entry.path}`,
        label: entry.label,
        group: '导航',
        keywords: entry.keywords,
        run: async ctx => {
          ctx.navigate(entry.path);
        },
      }),
    ),
  ];
}

// —— 面板状态机：可见性、关键词过滤与键盘选择 ——

const router = useRouter();

const { hasActiveSession } = useActiveLiveSession();

const actions = createDefaultActions();

const visible = ref(false);
const query = ref('');
/** 键盘选择的下标（指向过滤后的扁平列表） */
const activeIndex = ref(0);

/** 执行上下文：element-plus 弹窗交互 + 页面跳转（导航动作需要） */
const runContext: CommandRunContext = {
  input: request => promptInput(request),
  confirm: (message: string, title: string) => confirmAction(message, title),
  navigate: (path: string) => {
    void router.push(path);
  },
};

// 关键词过滤：直播中先收起 hideDuringLive 的开播前专用动作，再对标签与
// 补充关键词做不区分大小写的包含匹配
const filteredActions = computed<CommandAction[]>(() => {
  const pool =
    hasActiveSession.value === true ? actions.filter(action => !action.hideDuringLive) : actions;
  const needle = query.value.trim().toLowerCase();
  if (!needle) return pool;
  return pool.filter(
    action =>
      action.label.toLowerCase().includes(needle) ||
      (action.keywords ?? '').toLowerCase().includes(needle),
  );
});

/** 按注册表顺序分组展示（组名只在首个成员出现时建立） */
const groupedActions = computed<CommandGroupView[]>(() => {
  const groups: CommandGroupView[] = [];
  for (const action of filteredActions.value) {
    const last = groups[groups.length - 1];
    if (last && last.group === action.group) {
      last.items.push(action);
    } else {
      groups.push({ group: action.group, items: [action] });
    }
  }
  return groups;
});

/** 扁平列表：键盘上下移动与回车执行都按这个顺序 */
const flatActions = computed<CommandAction[]>(() =>
  groupedActions.value.flatMap(group => group.items),
);

function close(): void {
  visible.value = false;
}

// 打开时清空上一轮的搜索与选择，避免残留状态迷惑下一轮
watch(visible, isOpen => {
  if (isOpen) {
    query.value = '';
    activeIndex.value = 0;
  }
});

// 搜索词变化时把选择光标拨回第一条，避免高亮停留在被过滤掉的条目位置
watch(query, () => {
  activeIndex.value = 0;
});

async function execute(action: CommandAction): Promise<void> {
  close();
  try {
    await action.run(runContext);
  } catch (error) {
    ElMessage.error(getApiErrorMessage(error, '动作执行失败'));
  }
}

/**
 * 全局键盘状态机：window keydown 原样转发到这里。
 * 未打开时只认不带 Shift 的 Ctrl/Cmd+K 呼出（Ctrl+Shift+K 是切片页的拆分
 * 快捷键）；打开后处理 Esc 关闭、上下选择、回车执行，其余按键（含输入框
 * 打字）放行给输入框的 v-model。
 */
function onKeydown(event: KeyboardEvent): void {
  const isToggleKey =
    !event.shiftKey && (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k';
  if (!visible.value) {
    if (isToggleKey) {
      event.preventDefault();
      visible.value = true;
    }
    return;
  }
  const items = flatActions.value;
  if (event.key === 'Escape') {
    event.preventDefault();
    close();
  } else if (event.key === 'ArrowDown') {
    event.preventDefault();
    if (items.length > 0) activeIndex.value = (activeIndex.value + 1) % items.length;
  } else if (event.key === 'ArrowUp') {
    event.preventDefault();
    if (items.length > 0) {
      activeIndex.value = (activeIndex.value - 1 + items.length) % items.length;
    }
  } else if (event.key === 'Enter') {
    event.preventDefault();
    const action = items[activeIndex.value];
    if (action) void execute(action);
  } else if (isToggleKey) {
    event.preventDefault();
    close();
  }
}

function onGlobalKeydown(event: KeyboardEvent): void {
  onKeydown(event);
}

onMounted(() => {
  window.addEventListener('keydown', onGlobalKeydown);
});

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onGlobalKeydown);
});

// 浮层打开时聚焦搜索框，键盘即可直接打字过滤（函数 ref 的入参形态由 Vue 约定）
function focusInput(el: Element | ComponentPublicInstance | null): void {
  (el as HTMLInputElement | null)?.focus();
}
</script>

<template>
  <Teleport to="body">
    <transition name="palette">
      <div v-if="visible" class="palette-overlay" @mousedown.self="close()">
        <div class="palette-panel" role="dialog" aria-label="导演命令面板">
          <input
            :ref="focusInput"
            v-model="query"
            class="palette-input"
            type="text"
            placeholder="输入关键词找动作（如：催、跳转、取消）…"
            @keydown.down.prevent="activeIndex += 1"
            @keydown.up.prevent="activeIndex -= 1"
            @keydown.enter.prevent="execute(flatActions[activeIndex]!)"
          />
          <div class="palette-list">
            <template v-if="flatActions.length === 0">
              <div class="palette-empty">没有匹配的动作，换个关键词试试</div>
            </template>
            <template v-for="group in groupedActions" :key="group.group">
              <div class="palette-group-title">{{ group.group }}</div>
              <button
                v-for="item in group.items"
                :key="item.key"
                type="button"
                class="palette-item"
                :class="{
                  'is-active': flatActions[activeIndex] === item,
                  'is-danger': item.danger === true,
                }"
                @mousemove="activeIndex = flatActions.indexOf(item)"
                @click="execute(item)"
              >
                <span class="palette-item-label">{{ item.label }}</span>
                <span v-if="item.danger" class="palette-item-badge">危险</span>
              </button>
            </template>
          </div>
          <div class="palette-footer">↑↓ 选择 · Enter 执行 · Esc 关闭</div>
        </div>
      </div>
    </transition>
  </Teleport>
</template>

<style scoped>
.palette-overlay {
  position: fixed;
  inset: 0;
  z-index: 3000;
  background: rgba(0, 0, 0, 0.45);
  display: flex;
  justify-content: center;
  align-items: flex-start;
  padding-top: 12vh;
}

.palette-panel {
  width: 560px;
  max-width: calc(100vw - 32px);
  background: var(--el-bg-color);
  border-radius: 10px;
  box-shadow: var(--el-box-shadow-dark);
  overflow: hidden;
  display: flex;
  flex-direction: column;
}

.palette-input {
  border: none;
  outline: none;
  padding: 14px 16px;
  font-size: 15px;
  background: transparent;
  color: var(--el-text-color-primary);
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.palette-list {
  max-height: 50vh;
  overflow-y: auto;
  padding: 6px 0;
}

.palette-group-title {
  padding: 8px 16px 4px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.palette-item {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 9px 16px;
  border: none;
  background: transparent;
  text-align: left;
  font-size: 14px;
  color: var(--el-text-color-primary);
  cursor: pointer;
}

.palette-item.is-active {
  background: var(--el-fill-color-light);
}

.palette-item.is-danger .palette-item-label {
  color: var(--el-color-danger);
}

.palette-item-badge {
  font-size: 11px;
  color: var(--el-color-danger);
  border: 1px solid var(--el-color-danger);
  border-radius: 4px;
  padding: 0 4px;
}

.palette-empty {
  padding: 24px 16px;
  text-align: center;
  color: var(--el-text-color-secondary);
}

.palette-footer {
  padding: 8px 16px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  border-top: 1px solid var(--el-border-color-lighter);
}

.palette-enter-active,
.palette-leave-active {
  transition: opacity 0.15s ease;
}

.palette-enter-from,
.palette-leave-to {
  opacity: 0;
}
</style>
