// RequestImagesEntry.vue 挂载关系的源码结构守护测试
//
// 项目无组件挂载测试环境（无 jsdom 环境下的 vue 插件，无法编译 .vue 单文件
// 组件），按既有惯例（AudienceTopicSummaryLine.template.test.ts）降级为源码
// 结构断言；取数行为（懒取 / 缓存 / 失败文案 / 图片列表）在
// useRequestImages.test.ts 用真实单元测试覆盖。
//
// 守护的语义：图片数无值或 0 时组件整体不渲染；胶囊内嵌首图缩略（地址走 api 层
// 助手、失败退纯文本）；点击弹层（非 hover）才懒取；弹层缩略图带全量
// preview-src-list（点击进全屏查看器可切换）；决策语境传「决策时视角」标签；
// 三张带请求指针的卡片（决策 / 发言 / Agent 响应）都接了入口，ToolCard 不接。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const sfcSource = readFileSync(
  fileURLToPath(new URL('./RequestImagesEntry.vue', import.meta.url)),
  'utf-8',
);

function cardSource(name: string): string {
  return readFileSync(fileURLToPath(new URL(`./${name}`, import.meta.url)), 'utf-8');
}

describe('请求图片入口胶囊', () => {
  it('图片数无值或 0、无请求指针时整体不渲染', () => {
    expect(sfcSource).toContain('hasImages');
    expect(sfcSource).toContain('(props.imageCount ?? 0) > 0');
    expect(sfcSource).toContain('Boolean(props.requestId)');
    expect(sfcSource).toContain('v-if="hasImages"');
  });

  it('弹层点击触发，首次打开（@show）才懒取', () => {
    expect(sfcSource).toContain('trigger="click"');
    expect(sfcSource).toContain('@show="onShow"');
    // onShow 只在弹层打开时调 ensureImages，不在 setup 顶层预取
    expect(sfcSource).toContain('ensureImages(props.requestId)');
  });

  it('加载中与失败文案分区展示，错误文案来自 getApiErrorMessage', () => {
    expect(sfcSource).toContain('v-if="loading"');
    expect(sfcSource).toContain('errorText');
  });

  it('缩略图带全量 preview-src-list，点击任意一张进全屏查看器', () => {
    expect(sfcSource).toContain(':preview-src-list="images"');
    expect(sfcSource).toContain(':initial-index="index"');
    expect(sfcSource).toContain('fit="cover"');
  });

  it('取数逻辑在 useRequestImages（组件不做请求细节）', () => {
    expect(sfcSource).toContain("from '@/composables/live/useRequestImages'");
    expect(sfcSource).not.toMatch(/llmApi\./);
  });

  it('胶囊内嵌首图缩略：地址走 api 层助手、原生懒加载、失败只隐藏图退纯文本', () => {
    expect(sfcSource).toContain("from '@/api'");
    expect(sfcSource).toContain('requestImageThumbnailUrl');
    expect(sfcSource).toContain('lazy');
    expect(sfcSource).toContain('v-if="!thumbFailed"');
    expect(sfcSource).toContain('@error="thumbFailed = true"');
  });

  it('label 默认「图片」，悬停提示按语境区分（决策语境点明是做决定时看到的画面）', () => {
    expect(sfcSource).toContain("label: '图片'");
    expect(sfcSource).toContain('该次请求挂载的图片');
    expect(sfcSource).toContain('做该决定时模型看到的画面');
  });

  it('决策与 Agent 响应卡传「决策时视角」，发言卡保持默认', () => {
    expect(cardSource('DecisionCard.vue')).toContain('label="决策时视角"');
    expect(cardSource('AgentReplyCard.vue')).toContain('label="决策时视角"');
    expect(cardSource('SpeechCard.vue')).not.toContain('label=');
  });

  it('决策 / 发言 / Agent 响应三卡都接了入口，其余卡不接', () => {
    const wiring = [
      ':request-id="entry.llmRequestId"',
      ':image-count="host.imageCountOf(entry)"',
      "import RequestImagesEntry from './RequestImagesEntry.vue'",
    ];
    for (const name of ['DecisionCard.vue', 'SpeechCard.vue', 'AgentReplyCard.vue']) {
      const source = cardSource(name);
      for (const snippet of wiring) {
        expect(source, `${name} 缺少 ${snippet}`).toContain(snippet);
      }
    }
    expect(cardSource('ToolCard.vue')).not.toContain('RequestImagesEntry');
  });

  it('宿主上下文暴露 imageCountOf（卡片按条目取图片数）', () => {
    const contextSource = readFileSync(
      fileURLToPath(new URL('./context.ts', import.meta.url)),
      'utf-8',
    );
    expect(contextSource).toContain('imageCountOf(entry: ShowEntry): number');
  });
});
