// @vitest-environment happy-dom
// IssueDraftDialog.vue 起草 issue 弹窗的挂载级行为测试
//
// 覆盖三条开 issue 的路的关键行为：打开时拉服务端草稿并回填；[直接创建]
// 成功后就地显示 issue 链接、通知父组件刷新且不关窗（人可能还要去网页补
// 截图）；[保存地址]（人肉开完贴回）成功后通知父组件刷新并关窗。
// 惯例：vi.mock 掉 api 模块（后端接口另一条线施工，不依赖其存在）、
// element-plus 只换掉 ElMessage（组件全量装，ElDialog 经 append-to-body
// 传送到 body，宿主 attachTo document.body 才能查到弹层内容）。

import type { AxiosResponse } from 'axios';
import { mount } from '@vue/test-utils';
import { describe, expect, it, vi, beforeEach } from 'vitest';
import { nextTick } from 'vue';
import ElementPlus, { ElMessage } from 'element-plus';
import IssueDraftDialog from './IssueDraftDialog.vue';
import { problemFeedbackApi } from '@/api/problemFeedback';

vi.mock('@/api/problemFeedback', () => ({
  problemFeedbackApi: {
    getIssueDraft: vi.fn(),
    createIssue: vi.fn(),
    saveIssueUrl: vi.fn(),
  },
}));

vi.mock('element-plus', async importOriginal => {
  const actual = await importOriginal<typeof import('element-plus')>();
  return { ...actual, ElMessage: { success: vi.fn(), warning: vi.fn(), error: vi.fn() } };
});

const draftApi = vi.mocked(problemFeedbackApi.getIssueDraft);
const createApi = vi.mocked(problemFeedbackApi.createIssue);
const saveUrlApi = vi.mocked(problemFeedbackApi.saveIssueUrl);

/** 造一个只带 data 的 axios 响应（测试只关心载荷） */
function ok<T>(data: T): AxiosResponse<T> {
  return { data } as unknown as AxiosResponse<T>;
}

const DRAFT = {
  repo: 'Mai-with-u/Amaidesu',
  title: '问题反馈：想开门但门是假的',
  body: '记录 #7 的证据与原话（玩家名已换成「某位玩家」）',
};

/** 让挂起的 promise 微任务跑完并等弹层渲染 */
async function flush(): Promise<void> {
  await Promise.resolve();
  await Promise.resolve();
  await nextTick();
}

/** 在传送进 body 的弹层里按文案找按钮 */
function bodyButton(text: string): HTMLButtonElement | undefined {
  return [...document.body.querySelectorAll('button')].find(button =>
    (button.textContent ?? '').includes(text),
  );
}

/** 挂一个关着的弹窗宿主，再打开（el-dialog 的 open 事件在变 true 时才发） */
async function mountAndOpen(feedbackId = 7) {
  const wrapper = mount(IssueDraftDialog, {
    props: { modelValue: false, feedbackId },
    attachTo: document.body,
    global: { plugins: [ElementPlus] },
  });
  await wrapper.setProps({ modelValue: true });
  await flush();
  return wrapper;
}

beforeEach(() => {
  vi.clearAllMocks();
  document.body.innerHTML = '';
});

describe('起草 issue 弹窗', () => {
  it('打开时拉服务端草稿，仓库/标题/正文回填', async () => {
    draftApi.mockResolvedValue(ok(DRAFT));
    await mountAndOpen();

    expect(draftApi).toHaveBeenCalledWith(7);
    const repoInput = [...document.body.querySelectorAll('input')].find(
      input => input.value === DRAFT.repo,
    );
    expect(repoInput).toBeTruthy();
    expect(document.body.textContent).toContain(DRAFT.title);
    // 正文在 textarea 里（textarea 的值不算 textContent，查元素值）
    const bodyTextarea = document.body.querySelector('textarea');
    expect(bodyTextarea?.value).toBe(DRAFT.body);
  });

  it('草稿拉取失败：窗内显示原因，不空白也不关窗', async () => {
    draftApi.mockRejectedValue(new Error('后端 503'));
    const wrapper = await mountAndOpen();

    expect(document.body.textContent).toContain('后端 503');
    expect(wrapper.emitted('update:modelValue')).toBeUndefined();
  });

  it('直接创建成功：就地显示 issue 链接、抛 saved、不关窗', async () => {
    draftApi.mockResolvedValue(ok(DRAFT));
    const wrapper = await mountAndOpen();
    createApi.mockResolvedValue(
      ok({ issue_url: 'https://github.com/Mai-with-u/Amaidesu/issues/42' }),
    );

    const createButton = bodyButton('直接创建');
    expect(createButton).toBeTruthy();
    createButton!.click();
    await flush();

    expect(createApi).toHaveBeenCalledWith(7, {
      repo: DRAFT.repo,
      title: DRAFT.title,
      body: DRAFT.body,
    });
    // 链接就地显示在弹层里（弹窗仍开着）
    expect(document.body.textContent).toContain('https://github.com/Mai-with-u/Amaidesu/issues/42');
    expect(wrapper.emitted('saved')).toHaveLength(1);
    // 创建成功路径不得关窗（没有向父组件发 update:modelValue=false）
    const updates = (wrapper.emitted('update:modelValue') ?? []) as unknown[][];
    expect(updates.some(([value]) => value === false)).toBe(false);
  });

  it('直接创建失败：窗内显示原因，不关窗也不抛 saved', async () => {
    draftApi.mockResolvedValue(ok(DRAFT));
    const wrapper = await mountAndOpen();
    createApi.mockRejectedValue(new Error('gh 没装'));

    bodyButton('直接创建')!.click();
    await flush();

    // getApiErrorMessage 取接口给的原因原文展示
    expect(document.body.textContent).toContain('gh 没装');
    expect(wrapper.emitted('saved')).toBeUndefined();
  });

  it('保存地址成功：调 issue-url 接口、抛 saved、关窗', async () => {
    draftApi.mockResolvedValue(ok(DRAFT));
    const wrapper = await mountAndOpen();
    saveUrlApi.mockResolvedValue(
      ok({ issue_url: 'https://github.com/Mai-with-u/Amaidesu/issues/43' }),
    );

    const urlInput = [...document.body.querySelectorAll('input')].find(input =>
      (input.getAttribute('placeholder') ?? '').includes('issues'),
    );
    expect(urlInput).toBeTruthy();
    urlInput!.value = 'https://github.com/Mai-with-u/Amaidesu/issues/43';
    urlInput!.dispatchEvent(new Event('input', { bubbles: true }));
    await flush();

    bodyButton('保存地址')!.click();
    await flush();

    expect(saveUrlApi).toHaveBeenCalledWith(7, 'https://github.com/Mai-with-u/Amaidesu/issues/43');
    expect(wrapper.emitted('saved')).toHaveLength(1);
    const updates = (wrapper.emitted('update:modelValue') ?? []) as unknown[][];
    expect(updates.some(([value]) => value === false)).toBe(true);
  });

  it('地址为空点保存：窗内提示先贴地址，不发请求', async () => {
    draftApi.mockResolvedValue(ok(DRAFT));
    const wrapper = await mountAndOpen();

    bodyButton('保存地址')!.click();
    await flush();

    expect(saveUrlApi).not.toHaveBeenCalled();
    expect(document.body.textContent).toContain('先把 issue 地址贴进输入框');
    expect(wrapper.emitted('saved')).toBeUndefined();
  });

  it('复制走剪贴板：成功提示、失败提示手动复制', async () => {
    draftApi.mockResolvedValue(ok(DRAFT));
    await mountAndOpen();

    const writeText = vi.fn();
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });

    writeText.mockResolvedValue(undefined);
    bodyButton('复制标题')!.click();
    await flush();
    expect(writeText).toHaveBeenCalledWith(DRAFT.title);
    expect(vi.mocked(ElMessage.success)).toHaveBeenCalledWith('已复制标题');

    writeText.mockRejectedValue(new Error('NotAllowedError'));
    bodyButton('复制正文')!.click();
    await flush();
    expect(vi.mocked(ElMessage.warning)).toHaveBeenCalledWith('复制失败，请手动选择文本复制');
  });
});
