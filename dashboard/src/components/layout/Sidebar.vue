<template>
  <div class="sidebar">
    <nav class="sidebar-nav">
      <!--
        导航按一场直播的工作流排布：直播中 → 档案与复盘 → 系统组件 → 运行记录
        → 调试 → 外部集成 → 设置。运营者找页面的依据是「现在该做什么」，不是页面
        归属哪个子系统；组件启停类页面（采集器 / Agent / 工具）因此统一沉到
        系统组件，不再与直播主循环页面混排。

        观众页统计的是累计名单与活跃度，不是直播现场的实时看板（现场数据在
        直播控制台里），所以与场次复盘、记忆账本同列在档案侧。调试组收的是
        「把自己系统调到预期状态」的手段：基础设施直测、形象链路排查与调参、
        注入模拟观众的观众模拟器；外部集成留给 OBS 嵌入页这类对外输出页。
      -->
      <el-menu :default-active="currentRoute" class="sidebar-menu" router>
        <el-menu-item-group title="直播中">
          <el-menu-item index="/">
            <el-icon><Monitor /></el-icon>
            <span>运行总览</span>
          </el-menu-item>
          <el-menu-item index="/live">
            <el-icon><VideoCamera /></el-icon>
            <span>直播控制台</span>
          </el-menu-item>
          <el-menu-item index="/outline">
            <el-icon><List /></el-icon>
            <span>流程单工作台</span>
          </el-menu-item>
        </el-menu-item-group>

        <el-menu-item-group title="档案与复盘">
          <el-menu-item index="/sessions">
            <el-icon><Tickets /></el-icon>
            <span>场次管理</span>
          </el-menu-item>
          <el-menu-item index="/review">
            <el-icon><DataAnalysis /></el-icon>
            <span>场次复盘</span>
          </el-menu-item>
          <el-menu-item index="/clips">
            <el-icon><VideoPlay /></el-icon>
            <span>直播切片</span>
          </el-menu-item>
          <el-menu-item index="/memory">
            <el-icon><Avatar /></el-icon>
            <span>记忆账本</span>
          </el-menu-item>
          <el-menu-item index="/viewers">
            <el-icon><User /></el-icon>
            <span>观众</span>
          </el-menu-item>
        </el-menu-item-group>

        <el-menu-item-group title="系统组件">
          <el-menu-item index="/collectors">
            <el-icon><Connection /></el-icon>
            <span>采集器</span>
          </el-menu-item>
          <el-menu-item index="/agents">
            <el-icon><Cpu /></el-icon>
            <span>Agent</span>
          </el-menu-item>
          <el-menu-item index="/tools">
            <el-icon><Tools /></el-icon>
            <span>工具</span>
          </el-menu-item>
          <el-menu-item index="/skills">
            <el-icon><Reading /></el-icon>
            <span>技能</span>
          </el-menu-item>
        </el-menu-item-group>

        <el-menu-item-group title="运行记录">
          <el-menu-item index="/eventlog">
            <el-icon><Document /></el-icon>
            <span>事件流</span>
          </el-menu-item>
          <el-menu-item index="/logs">
            <el-icon><Tickets /></el-icon>
            <span>日志</span>
          </el-menu-item>
          <el-menu-item index="/llm/usage">
            <el-icon><TrendCharts /></el-icon>
            <span>LLM 用量</span>
          </el-menu-item>
          <el-menu-item index="/llm/history">
            <el-icon><Clock /></el-icon>
            <span>LLM 历史</span>
          </el-menu-item>
          <el-menu-item index="/problem-feedback">
            <el-icon><ChatDotRound /></el-icon>
            <span>问题反馈</span>
          </el-menu-item>
        </el-menu-item-group>

        <el-menu-item-group title="调试">
          <el-menu-item index="/debug">
            <el-icon><Odometer /></el-icon>
            <span>调试</span>
          </el-menu-item>
          <el-menu-item index="/avatar-tuning">
            <el-icon><Operation /></el-icon>
            <span>形象调校</span>
          </el-menu-item>
          <el-menu-item index="/simulator">
            <el-icon><MagicStick /></el-icon>
            <span>观众模拟器</span>
          </el-menu-item>
        </el-menu-item-group>

        <el-menu-item-group title="外部集成">
          <el-menu-item index="/widgets">
            <el-icon><Grid /></el-icon>
            <span>小部件</span>
          </el-menu-item>
          <el-menu-item index="/maigo-sync">
            <el-icon><Share /></el-icon>
            <span>Maigo 同步</span>
          </el-menu-item>
        </el-menu-item-group>

        <el-menu-item-group title="设置">
          <el-menu-item index="/settings">
            <el-icon><Setting /></el-icon>
            <span>设置</span>
          </el-menu-item>
        </el-menu-item-group>
      </el-menu>
    </nav>

    <div class="sidebar-footer">
      <button v-if="version" type="button" class="changelog-entry" @click="changelogVisible = true">
        <el-icon class="entry-icon"><Memo /></el-icon>
        <span class="version-num">v{{ version }}</span>
        <span class="entry-label">更新日志</span>
      </button>
    </div>
    <ChangelogDialog v-model="changelogVisible" />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { useRoute } from 'vue-router';
import {
  Monitor,
  Connection,
  DataAnalysis,
  Document,
  Tools,
  Setting,
  Cpu,
  TrendCharts,
  Clock,
  Tickets,
  Grid,
  VideoCamera,
  List,
  MagicStick,
  Odometer,
  Operation,
  User,
  Avatar,
  Memo,
  VideoPlay,
  Reading,
  Share,
  ChatDotRound,
} from '@element-plus/icons-vue';
import { useSystemStore } from '@/stores';
import ChangelogDialog from './ChangelogDialog.vue';

const route = useRoute();
// 菜单高亮：地址正好是菜单项路径；末尾带数字路径段的详情地址（/sessions/42、/viewers/7）
// 归到它的列表页菜单项
const currentRoute = computed(() => route.path.replace(/\/\d+$/, ''));

const systemStore = useSystemStore();
const version = computed(() => systemStore.status?.version ?? '');
const changelogVisible = ref(false);
onMounted(() => {
  // 轮询由各视图按需启动，侧边栏在无状态时主动取一次保证版本号可见
  if (!systemStore.status) void systemStore.fetchStatus();
});
</script>

<style scoped>
.sidebar {
  height: 100%;
  display: flex;
  flex-direction: column;
  background-color: var(--bg-sidebar);
}

.sidebar-nav {
  flex: 1;
  overflow-y: auto;
  padding: var(--spacing-md) 0;
}

.sidebar-menu {
  border-right: none;
  background-color: transparent;
}

.sidebar-menu :deep(.el-menu-item) {
  height: 40px;
  line-height: 40px;
  margin: 2px var(--spacing-sm);
  border-radius: var(--radius-md);
  color: var(--text-regular);
  transition:
    color var(--transition-fast),
    background-color var(--transition-fast);
}

.sidebar-menu :deep(.el-menu-item:hover) {
  background-color: var(--bg-hover);
  color: var(--text-primary);
}

.sidebar-menu :deep(.el-menu-item.is-active) {
  background-color: var(--bg-active);
  color: var(--color-primary);
  font-weight: 500;
}

/* 选中指示条：切到新菜单时从中间弹性伸展出来 */
.sidebar-menu :deep(.el-menu-item.is-active)::before {
  content: '';
  position: absolute;
  left: 0;
  top: 50%;
  translate: 0 -50%;
  width: 3px;
  height: 20px;
  background-color: var(--color-primary);
  border-radius: 0 2px 2px 0;
  animation: indicator-in 0.35s var(--ease-spring);
}

@keyframes indicator-in {
  from {
    scale: 1 0;
    opacity: 0;
  }
}

.sidebar-menu :deep(.el-menu-item .el-icon) {
  font-size: 17px;
  margin-right: var(--spacing-sm);
  transition: transform 0.25s var(--ease-spring);
}

/* 悬停时图标轻推一下，提示可点 */
.sidebar-menu :deep(.el-menu-item:hover .el-icon) {
  transform: translateX(2px);
}

.sidebar-menu :deep(.el-menu-item:active) {
  transform: scale(0.98);
}

.sidebar-menu :deep(.el-menu-item-group__title) {
  padding: var(--spacing-sm) var(--spacing-lg) var(--spacing-xs);
  font-size: var(--text-2xs);
  font-weight: 600;
  letter-spacing: 0.08em;
  line-height: 1.5;
  color: var(--text-secondary);
}

/* 首组紧贴导航区顶部，不额外留白 */
.sidebar-menu :deep(.el-menu-item-group:first-child .el-menu-item-group__title) {
  padding-top: var(--spacing-xs);
}

.sidebar-footer {
  padding: var(--spacing-md) var(--spacing-lg);
  border-top: 1px solid var(--border-color-light);
  text-align: center;
}

.changelog-entry {
  display: flex;
  width: 100%;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 7px 10px;
  border: 1px solid var(--border-color-light);
  border-radius: var(--radius-md);
  background-color: transparent;
  color: var(--text-regular);
  font-family: inherit;
  font-size: 12px;
  cursor: pointer;
  transition:
    color var(--transition-fast),
    background-color var(--transition-fast);
}

.changelog-entry:hover {
  color: var(--color-primary);
  border-color: var(--color-primary);
  background-color: var(--bg-hover);
}

.version-num {
  font-family: var(--font-mono);
  font-size: 13px;
  font-weight: 600;
}
</style>
