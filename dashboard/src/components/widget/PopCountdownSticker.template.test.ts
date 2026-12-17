// PopCountdownSticker.vue 双变量层（主题配色 + 外观结构）的源码结构守护测试
//
// 项目无组件挂载测试环境（无 jsdom 环境下的 vue 插件，无法编译 .vue 单文件
// 组件），按既有惯例降级为源码结构断言。
//
// 守护的语义：主题配色差异收敛在 [data-sticker-theme] 变量表、外观结构差异
// （倾角 / 数字字号 / 铭牌飘带几何 / 挂饰位置）收敛在 [data-sticker-style]
// 变量表，共用选择器只读变量。若有人往共用选择器里写死某一主题或某一外观的
// 取值、或重新按样式前缀复制整段选择器，变量层就退化了——本测试在此处报警。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const sfcSource = readFileSync(
  fileURLToPath(new URL('./PopCountdownSticker.vue', import.meta.url)),
  'utf-8',
);

/** 取 <style scoped> 段落原文 */
const styleBlock = /<style scoped>([\s\S]*)<\/style>/.exec(sfcSource)?.[1] ?? '';

const STYLE_KEYS = ['capsule', 'console', 'ticket', 'cloud', 'window'] as const;
const THEME_KEYS = ['berry', 'soda', 'matcha', 'starry', 'cyber'] as const;

/** 统计形如 `.sel {` 的选择器出现次数（限定在样式段内） */
function countSelector(selector: string): number {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return (styleBlock.match(new RegExp(`^${escaped}\\s*\\{`, 'gm')) ?? []).length;
}

describe('主题配色变量层', () => {
  it('每套主题各有一张变量覆写表', () => {
    for (const theme of THEME_KEYS) {
      expect(
        styleBlock.includes(`.pop-countdown-viewport[data-sticker-theme='${theme}'] {`),
        `缺少主题 ${theme} 的变量表`,
      ).toBe(true);
    }
  });

  it('主题变量表只声明自定义属性，不夹带普通样式声明', () => {
    for (const theme of THEME_KEYS) {
      const block = new RegExp(
        `\\.pop-countdown-viewport\\[data-sticker-theme='${theme}'\\] \\{([\\s\\S]*?)\\n\\}`,
      ).exec(styleBlock)?.[1];
      expect(block, `主题 ${theme} 变量表缺失`).toBeTruthy();
      // 按分号切出完整声明（多行值的续行会被拼回同一条），去注释后每条声明必须以 -- 开头
      const statements = block!
        .replace(/\/\*[\s\S]*?\*\//g, '')
        .split(';')
        .map(stmt => stmt.trim())
        .filter(Boolean);
      const offenders = statements.filter(stmt => !stmt.startsWith('--'));
      expect(offenders, `主题 ${theme} 变量表混入了普通声明：${offenders.join(' | ')}`).toEqual([]);
    }
  });
});

describe('外观结构变量层', () => {
  it('每套外观各有一张变量覆写表', () => {
    for (const style of STYLE_KEYS) {
      expect(
        styleBlock.includes(`.pop-countdown-viewport[data-sticker-style='${style}'] {`),
        `缺少外观 ${style} 的变量表`,
      ).toBe(true);
    }
  });

  it('根元素声明了全部结构变量的默认值', () => {
    const rootBlock = /\.pop-countdown-viewport \{([\s\S]*?)\n\}/.exec(styleBlock)?.[1] ?? '';
    for (const varName of [
      '--shell-rotate',
      '--digit-size',
      '--ribbon-wrap-margin-top',
      '--ribbon-wrap-margin-right',
      '--ribbon-wrap-rotate',
      '--ribbon-gap',
      '--ribbon-plate-padding',
      '--ribbon-plate-radius',
      '--ribbon-plate-shadow',
      '--ribbon-text-size',
      '--deco-tr-top',
      '--deco-tr-right',
      '--deco-tr-size',
      '--deco-bl-left',
      '--deco-bl-bottom',
    ]) {
      expect(rootBlock.includes(varName), `根元素缺少 ${varName} 默认值`).toBe(true);
    }
  });

  it('共用结构选择器只出现一次且读取变量', () => {
    expect(countSelector('.main-shell')).toBe(1);
    expect(styleBlock).toContain(
      '.main-shell {\n  position: relative;\n  z-index: 5;\n  transform: rotate(var(--shell-rotate));',
    );
    expect(countSelector('.ribbon-wrap')).toBe(1);
    expect(countSelector('.ribbon-plate')).toBe(1);
    expect(styleBlock).toContain('padding: var(--ribbon-plate-padding);');
    expect(countSelector('.deco-tr')).toBe(1);
    expect(countSelector('.deco-bl')).toBe(1);
    expect(styleBlock).toContain('font-size: var(--digit-size);');
    expect(styleBlock).toContain('font-size: var(--ribbon-text-size);');
  });

  it('不再按外观前缀复制共用选择器', () => {
    for (const style of STYLE_KEYS) {
      for (const shared of ['.main-shell', '.ribbon-text', '.digit-slot', '.deco-tr', '.deco-bl']) {
        expect(
          styleBlock.includes(`[data-sticker-style='${style}'] ${shared} {`),
          `外观 ${style} 仍复制了 ${shared} 选择器`,
        ).toBe(false);
      }
    }
    // ribbon-wrap 只允许 window 的隐藏覆写，其余外观不得再写
    for (const style of ['capsule', 'console', 'ticket', 'cloud'] as const) {
      expect(
        styleBlock.includes(`[data-sticker-style='${style}'] .ribbon-wrap {`),
        `外观 ${style} 仍复制了 .ribbon-wrap 选择器`,
      ).toBe(false);
    }
    // ribbon-plate 只允许 capsule 保留过渡与虚线环两条专属规则
    expect([...styleBlock.matchAll(/data-sticker-style='[a-z]+'] \.ribbon-plate \{/g)].length).toBe(
      1,
    );
  });

  it('window 样式隐藏铭牌飘带的覆写仍在', () => {
    expect(
      styleBlock.includes(
        ".pop-countdown-viewport[data-sticker-style='window'] .ribbon-wrap {\n  display: none;\n}",
      ),
    ).toBe(true);
  });
});
