// LiveObserver.vue 场次操作区的准备下播结构测试
//
// 页面依赖 WebSocket、路由与大量子组件，整体挂载代价高；按钮随状态切换的
// 响应式行为由 useLiveSessions 的组合式测试覆盖（wrapupActive 派生与动作），
// 这里守护模板结构：场次生命周期按钮在 SessionSidebar 组件内互斥切换、
// 强制下播按钮不受状态影响、准备下播中有场卡标签，且页面仍装配该侧栏。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const here = fileURLToPath(new URL('.', import.meta.url));
const observerSource = readFileSync(`${here}LiveObserver.vue`, 'utf-8');
const sidebarSource = readFileSync(`${here}../components/live/SessionSidebar.vue`, 'utf-8');

describe('LiveObserver.vue 场次操作区的准备下播结构', () => {
  it('页面仍装配场次侧栏组件', () => {
    expect(observerSource).toContain('<SessionSidebar');
  });

  it('准备下播与取消准备下播按钮按 wrapupActive 互斥切换', () => {
    expect(sidebarSource).toMatch(
      /<el-button[^>]*v-if="!wrapupActive"[^>]*@click="emit\('start-wrapup'\)"/,
    );
    expect(sidebarSource).toMatch(
      /<el-button[^>]*v-else[^>]*@click="emit\('cancel-wrapup'\)"[^>]*>\s*取消准备下播/,
    );
  });

  it('下播按钮始终渲染且不被准备下播状态禁用语义以外的条件隐藏', () => {
    // 强制出口：无论是否处于准备下播都要在页面上可点（禁用只跟随有无进行中场次）
    expect(sidebarSource).toMatch(
      /<el-button[^>]*:disabled="!activeExplicitSession"[^>]*@click="emit\('close-session'\)"[^>]*>\s*下播/,
    );
  });

  it('场次生命周期按钮同属一个动作组，窄侧栏时整组换行', () => {
    // 三个按钮挤在一行会超出侧栏宽度：标题被压成竖排、末位按钮被裁掉
    const group = sidebarSource.slice(
      sidebarSource.indexOf('<div class="sessions-actions">'),
      sidebarSource.indexOf('</div>', sidebarSource.indexOf('<div class="sessions-actions">')),
    );
    expect(group).toContain('@click="emit(\'open-start-stream\')"');
    expect(group).toContain('@click="emit(\'start-wrapup\')"');
    expect(group).toContain('@click="emit(\'cancel-wrapup\')"');
    expect(group).toContain('@click="emit(\'close-session\')"');
  });

  it('进行中场次在准备下播时显示"准备下播中"标签', () => {
    expect(sidebarSource).toContain('v-if="item.is_active && wrapupActive"');
    expect(sidebarSource).toContain('准备下播中');
  });
});
