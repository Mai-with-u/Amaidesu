// SessionDetailPanel.vue 模型调用出口与失败笔数徽标的源码结构守护测试
//
// 项目无组件挂载测试环境（无 jsdom 环境下的 vue 插件，无法编译 .vue 单文件
// 组件），按既有惯例（BackgroundTaskBar.template.test.ts）降级为源码结构断言。
//
// 守护的语义：详情面板"接着做"出口的「模型调用」必须带场次主键深链
// （?session=，LLM 历史按明细行的场次归属精确筛选）而非时间窗近似——
// 时间窗会漏掉场后收尾调用，也数不进失败请求；「请求失败」计数只在
// 有失败时出现，零失败常显会变成噪音。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const sfcSource = readFileSync(
  fileURLToPath(new URL('./SessionDetailPanel.vue', import.meta.url)),
  'utf-8',
);

describe('场次详情的模型调用出口', () => {
  it('「模型调用」链接带场次主键深链，不再走时间窗参数', () => {
    expect(sfcSource).toContain('query: { session: idText.value }');
    expect(sfcSource).not.toContain('start_time: String(target.started_at_ms)');
  });

  it('失败笔数徽标在场，且只在有失败时出现', () => {
    expect(sfcSource).toContain('record.counts.llm_failed > 0');
    expect(sfcSource).toContain('请求失败');
  });
});
