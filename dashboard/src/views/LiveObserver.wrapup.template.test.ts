// LiveObserver.vue 场次操作区的准备下播结构测试
//
// 页面依赖 WebSocket、路由与大量子组件，整体挂载代价高；按钮随状态切换的
// 响应式行为由 useLiveSessions 的组合式测试覆盖（wrapupActive 派生与动作），
// 这里守护模板结构：准备下播/取消按钮互斥切换、强制下播按钮不受状态影响、
// 准备下播中有场卡标签。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const source = readFileSync(fileURLToPath(new URL('./LiveObserver.vue', import.meta.url)), 'utf-8');

describe('LiveObserver.vue 场次操作区的准备下播结构', () => {
  it('准备下播与取消准备下播按钮按 wrapupActive 互斥切换', () => {
    expect(source).toContain('<el-button v-if="!wrapupActive"');
    expect(source).toContain('<el-button v-else @click="cancelWrapup">取消准备下播</el-button>');
    expect(source).toContain('@click="startWrapup"');
  });

  it('下播按钮始终渲染且不被准备下播状态禁用语义以外的条件隐藏', () => {
    // 强制出口：无论是否处于准备下播都要在页面上可点（禁用只跟随有无进行中场次）
    expect(source).toContain(':disabled="!activeExplicitSession" @click="closeSession"');
    expect(source).toContain('>下播</el-button>');
  });

  it('进行中场次在准备下播时显示"准备下播中"标签', () => {
    expect(source).toContain('v-if="item.is_active && wrapupActive"');
    expect(source).toContain('准备下播中');
  });
});
