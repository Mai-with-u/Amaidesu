<template>
  <!-- 候场倒计时 / 直播维护控制条：只在对应阶段出现，保留加时、改时、立即开播与取消 -->
  <section v-if="active || maintenance" class="prelive-bar" aria-label="候场与维护">
    <div class="prelive-row">
      <div class="prelive-info">
        <span class="prelive-phase">
          {{ active ? (maintenance ? '候场维护中' : '候场倒计时') : '直播维护中' }}
        </span>
        <span v-if="active && !maintenance" class="prelive-count mono">{{ display }}</span>
        <span v-if="title" class="prelive-title">{{ title }}</span>
      </div>
      <div class="prelive-actions">
        <template v-if="active">
          <el-button size="small" @click="onExtendPrelive(1)">+1 分钟</el-button>
          <el-button size="small" @click="onExtendPrelive(3)">+3 分钟</el-button>
          <el-button size="small" @click="onSetPreliveTime">修改时间</el-button>
          <el-button size="small" @click="emit('open-obs-mapping')">OBS 场景</el-button>
          <el-button v-if="!maintenance" size="small" @click="onEnterMaintenance"
            >切入维护</el-button
          >
          <el-button v-else size="small" type="warning" @click="onExitMaintenance"
            >恢复倒计时</el-button
          >
          <el-button size="small" type="primary" @click="onGoLiveNow">立即开播</el-button>
          <el-button size="small" type="danger" @click="onCancelPrelive">取消候场</el-button>
        </template>
        <el-button v-else size="small" type="warning" @click="onExitMaintenance"
          >结束维护</el-button
        >
      </div>
    </div>

    <div v-if="active && checks.length > 0" class="prelive-checks">
      <span
        v-for="item in checks"
        :key="item.key"
        class="prelive-check-chip"
        :class="`is-${item.level}`"
        :title="item.detail"
      >
        <span class="check-dot" />
        <span class="check-label">{{ item.label }}：</span>
        <span class="check-summary">{{ item.summary }}</span>
      </span>
      <el-button size="small" link :loading="checksLoading" @click="refreshChecklist">
        刷新自检
      </el-button>
    </div>
  </section>
</template>

<script setup lang="ts">
/**
 * 候场倒计时 / 直播维护控制条（直播控制台）。
 *
 * 状态与动作接口来自 usePreliveControl（在页面侧调用后整包传入，保持轮询
 * 生命周期与页面 keep-alive 同步）；组件内只承载操作件的微流程：确认弹窗、
 * 失败提示与成功后的联动回调。「切入维护 / 结束维护」也在场次侧栏出现，
 * 经 defineExpose 暴露同名处理函数，页面把它接到侧栏按钮上，错误提示
 * 与这里共用一套。
 */
import { ElMessage, ElMessageBox } from 'element-plus';

import { confirmAction } from '@/utils/confirmAction';
import type { PreliveCheckItem } from '@/views/live-console/usePreliveControl';
import type { PreliveGoLiveResponse } from '@/types';

const props = defineProps<{
  /** 候场激活态（倒计时进行中，含维护暂停） */
  active: boolean;
  /** 维护暂停态 */
  maintenance: boolean;
  /** 剩余时长的 mm:ss 显示文本 */
  display: string;
  /** 候场标题 */
  title: string;
  /** 最近一次动作失败的提示（空串 = 无失败） */
  lastError: string;
  /** 开播前自检红绿灯清单 */
  checks: PreliveCheckItem[];
  checksLoading: boolean;
  /** 剩余毫秒（维护暂停态为冻结值，「修改时间」弹窗回显用） */
  remainingMs: number;
  /** usePreliveControl 的动作接口（页面侧传入） */
  extendMinutes: (minutes: number) => Promise<boolean>;
  setRemainingSeconds: (seconds: number) => Promise<boolean>;
  goLiveNow: () => Promise<PreliveGoLiveResponse | null>;
  cancelPrelive: () => Promise<boolean>;
  enterMaintenance: () => Promise<boolean>;
  exitMaintenance: () => Promise<boolean>;
  refreshChecklist: () => Promise<void>;
  /** 立即开播成功后的联动（页面刷新场次列表）；保持 await 时机在成功分支内 */
  afterGoLive: () => Promise<void>;
}>();

const emit = defineEmits<{ 'open-obs-mapping': [] }>();

/** 六个候场动作共用的执行样板：动作失败统一弹 lastError 或兜底文案 */
async function runPreliveAction(
  action: () => Promise<boolean>,
  fallbackMessage: string,
): Promise<boolean> {
  if (!(await action())) {
    ElMessage.error(props.lastError || fallbackMessage);
    return false;
  }
  return true;
}

async function onExtendPrelive(minutes: number): Promise<void> {
  await runPreliveAction(() => props.extendMinutes(minutes), '候场加时失败');
}

/** 修改剩余时长：输入秒数；0 等价于立即开播 */
async function onSetPreliveTime(): Promise<void> {
  const current = Math.ceil(props.remainingMs / 1000);
  try {
    const result = await ElMessageBox.prompt('输入剩余秒数（0 = 立即开播）', '修改候场时间', {
      inputValue: String(current),
      inputPattern: /^\d+$/,
      inputErrorMessage: '请输入非负整数秒数',
      confirmButtonText: '保存',
      cancelButtonText: '取消',
    });
    const seconds = Number(result.value);
    await runPreliveAction(() => props.setRemainingSeconds(seconds), '修改候场时间失败');
  } catch {
    /* 用户取消 */
  }
}

async function onGoLiveNow(): Promise<void> {
  const result = await props.goLiveNow();
  if (!result) {
    ElMessage.error(props.lastError || '立即开播失败');
    return;
  }
  ElMessage.success('已正式开播');
  await props.afterGoLive();
}

async function onCancelPrelive(): Promise<void> {
  const confirmed = await confirmAction('取消候场后不会开启场次，确定吗？', '取消候场', {
    confirmButtonText: '取消候场',
    cancelButtonText: '继续候场',
  });
  if (!confirmed) return;
  await runPreliveAction(() => props.cancelPrelive(), '取消候场失败');
}

async function onEnterMaintenance(): Promise<void> {
  await runPreliveAction(() => props.enterMaintenance(), '进入维护失败');
}

async function onExitMaintenance(): Promise<void> {
  await runPreliveAction(() => props.exitMaintenance(), '结束维护失败');
}

// 场次侧栏头部的维护按钮复用同一套错误处理（页面转发侧栏事件到这两个函数）
defineExpose({ onEnterMaintenance, onExitMaintenance });
</script>

<style scoped>
/* 候场倒计时 / 维护控制条：顶行信息与操作 + 底行 6 项自检红绿灯胶囊 */
.prelive-bar {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 8px 12px;
  margin-bottom: var(--spacing-sm);
  border: 1px solid var(--border-color);
  border-radius: 8px;
  background: var(--bg-card);
}

.prelive-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-sm);
}

.prelive-checks {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  padding-top: 6px;
  border-top: 1px dashed var(--border-color);
}

.prelive-check-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  background: rgba(255, 255, 255, 0.04);
  color: var(--text-secondary);
}

.prelive-check-chip .check-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--text-muted);
}

.prelive-check-chip.is-ok .check-dot {
  background: var(--color-success);
}

.prelive-check-chip.is-warn .check-dot {
  background: var(--color-warning);
}

.prelive-check-chip.is-error {
  background: rgba(245, 108, 108, 0.12);
  color: var(--color-danger);
}

.prelive-check-chip.is-error .check-dot {
  background: var(--color-danger);
}

.prelive-check-chip .check-label {
  font-weight: 600;
}

.prelive-info {
  display: flex;
  align-items: baseline;
  gap: 10px;
  min-width: 0;
}

.prelive-phase {
  font-size: 12px;
  font-weight: 600;
  color: var(--color-warning);
  white-space: nowrap;
}

.prelive-count {
  font-size: 22px;
  font-weight: 700;
  letter-spacing: 0.04em;
  color: var(--text-primary);
}

.prelive-title {
  font-size: 12px;
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.prelive-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-left: auto;
}
</style>
