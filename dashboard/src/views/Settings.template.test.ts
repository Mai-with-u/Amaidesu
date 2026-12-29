// Settings.vue 侧栏「文件导航 - 本页目录 - 全局搜索」契约的源码结构守护测试
//
// 项目无组件挂载测试环境（无 jsdom 环境下的 vue 插件，无法编译 .vue 单文件
// 组件），按既有惯例（Clips.template.test.ts）降级为源码结构断言。
//
// 守护的语义（e7337ecc 曾在此出过目录滚动高亮卡死与搜索裸键跳转缺陷）：
// 目录条目有滚动跟随高亮、搜索结果可键盘导航并跳转定位、裸键（不属于任何
// 文件的键）跳转前先经 owner 解析，不会静默失败。
// 只断言语义结构，不断言空白与排版（对 prettier 重排脆弱）。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const sfcSource = readFileSync(fileURLToPath(new URL('./Settings.vue', import.meta.url)), 'utf-8');

describe('文件导航', () => {
  it('侧栏与移动端切换都渲染同一份页签定义，页签来自 settingsNav', () => {
    expect(sfcSource).toContain(
      "import { FILE_TABS, getGroupIcon, getFileTabLabel } from '@/utils/settingsNav';",
    );
    // 桌面侧栏按钮与移动端下拉共用 FILE_TABS，不存在第二份硬编码列表
    expect(sfcSource.match(/v-for="tab in FILE_TABS"/g)?.length).toBe(2);
    expect(sfcSource).not.toContain('FALLBACK_FILE_TABS');
    expect(sfcSource).not.toContain('const iconMap');
  });

  it('侧栏文件按钮点击切换文件，激活态跟 activeFileTab 对齐', () => {
    expect(sfcSource).toMatch(
      /class="file-nav-item"\s+:class="\{ active: tab\.key === activeFileTab \}"/,
    );
    expect(sfcSource).toContain('@click="switchFile(tab.key)"');
    expect(sfcSource).toContain('<component :is="tab.icon" />');
  });

  it('需要重启的文件在有未保存更改时标重启警示', () => {
    expect(sfcSource).toMatch(
      /v-if="tab\.restart && getFileChangeCount\(tab\.key\) > 0" class="file-nav-restart"/,
    );
  });
});

describe('本页目录与滚动高亮', () => {
  it('目录渲染 tocEntries，条目点击走 scrollToTocEntry 定位', () => {
    expect(sfcSource).toContain('v-for="entry in tocEntries"');
    expect(sfcSource).toContain('@click="scrollToTocEntry(entry.key)"');
    expect(sfcSource).toContain('本页暂无可定位的分组');
  });

  it('目录条目有滚动跟随高亮：当前项由 activeTocKey 驱动', () => {
    expect(sfcSource).toMatch(/\{ active: entry\.key === activeTocKey \}/);
    expect(sfcSource).toMatch(/const activeTocKey = ref\(''\);/);
  });

  it('滚动跟随以 data-config-key 锚点反算当前位置，滚动容器被动监听 scroll', () => {
    expect(sfcSource).toContain(
      '<div ref="scrollEl" class="settings-body" @scroll.passive="onScroll">',
    );
    expect(sfcSource).toMatch(
      /container\.querySelector\(`\[data-config-key="\$\{entry\.key\}"\]`\)/,
    );
    // 锚点越过阈值线才算当前项，避免高亮抖动
    expect(sfcSource).toMatch(/if \(top <= \d+\) \{\s*current = entry\.key;/);
  });

  it('目录点击定位走同一套 data-config-key 锚点查询', () => {
    expect(sfcSource).toMatch(
      /scrollEl\.value\?\.querySelector\(`\[data-config-key="\$\{key\}"\]`\)/,
    );
  });
});

describe('全局搜索', () => {
  it('搜索框驱动命令面板式结果，无页内过滤渲染', () => {
    expect(sfcSource).toContain('v-model="searchQuery"');
    expect(sfcSource).toMatch(/<div v-if="searchQuery" class="search-panel">/);
    expect(sfcSource).toContain('v-for="(hit, i) in searchResults.hits"');
    expect(sfcSource).toContain('没有找到匹配的配置项');
    expect(sfcSource).toContain(
      'const searchResults = computed(() => buildSearchResults(settingsStore.groups, searchQuery.value));',
    );
  });

  it('结果行点击跳转定位，命中行标高亮选中项', () => {
    expect(sfcSource).toContain('@click="selectHit(hit)"');
    expect(sfcSource).toMatch(/\{ active: i === searchHitIndex \}/);
    expect(sfcSource).toMatch(
      /function selectHit\(hit: SearchHit\) \{\s*searchQuery\.value = '';\s*jumpToField\(hit\.field\.key\);/,
    );
  });

  it('上下键移动选中项，Enter 只在选中项存在时跳转，Esc 清空搜索', () => {
    expect(sfcSource).toContain('@keydown.down.prevent="onSearchKeydown(\'down\')"');
    expect(sfcSource).toContain('@keydown.up.prevent="onSearchKeydown(\'up\')"');
    expect(sfcSource).toContain('@keydown.enter="onSearchKeydown(\'enter\')"');
    expect(sfcSource).toContain(`@keydown.esc="searchQuery = ''"`);
    // Enter 无选中项时不触发跳转（不默认跳第一条，避免误跳）
    expect(sfcSource).toMatch(
      /action === 'enter' && searchHitIndex\.value >= 0 && hits\[searchHitIndex\.value\]/,
    );
  });

  it('命中行副标题经 getFileTabLabel 展示所属文件', () => {
    expect(sfcSource).toMatch(/const fileLabel = getFileTabLabel\(hit\.fileKey\);/);
  });
});

describe('跳转定位', () => {
  it('裸键跳转先经 findFieldOwnerKey 归位，解析不出直接放弃', () => {
    // 不属于任何文件前缀的键不得静默 return，先找 owner 分组再定位
    expect(sfcSource).toMatch(
      /if \(!FILE_TABS\.some\(t => t\.key === fileKey\)\) \{\s*const ownerKey = findFieldOwnerKey\(settingsStore\.groups, key\);\s*if \(!ownerKey\) return;/,
    );
  });

  it('跨文件跳转先切文件再定位，URL 深链接到同一入口 jumpToField', () => {
    expect(sfcSource).toMatch(
      /if \(activeFileTab\.value !== fileKey\) \{\s*switchFile\(fileKey\);/,
    );
    expect(sfcSource).toMatch(/if \(key\) void jumpToField\(key\);/);
  });
});

describe('配置编辑上下文与脏状态单一所有权', () => {
  it('本页 provide 配置编辑上下文，渲染点不再逐层传字段读写函数 props', () => {
    expect(sfcSource).toContain('provideConfigEditContext(settingsStore)');
    // 卡头徽标/「已修改」标签改问 store 的 pendingChanges 后，五个渲染点
    // （ModelConfigPage ×2、ComponentCardList ×3）不再有函数 props 绑定
    expect(sfcSource).not.toContain(':get-value=');
    expect(sfcSource).not.toContain(':get-original=');
    expect(sfcSource).not.toContain(':update-value=');
    expect(sfcSource).not.toContain(':get-change-count=');
  });

  it('存在非法待保存项时保存按钮禁用（非法值也入变更清单）', () => {
    expect(sfcSource).toContain('settingsStore.hasInvalidChanges');
    expect(sfcSource).toContain('校验未通过');
  });

  it('保存入口先拦模型停用校验：某用途名单模型全部停用时不发起保存请求', () => {
    expect(sfcSource).toContain('disabledModelSaveBlockers');
    expect(sfcSource).toMatch(
      /const blockers = modelDisableSaveBlockers\(\);\s*if \(blockers\.length > 0\) \{\s*for \(const text of blockers\) ElMessage\.error\(text\);\s*return;/,
    );
  });
});
