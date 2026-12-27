/* eslint-disable vue/one-component-per-file -- 测试需要宿主+消费多个内联组件 */
// @vitest-environment happy-dom
// useQueryState 组合式的测试
//
// 覆盖：初始化解析（合法/非法值）、状态变化 replace 回写与默认态删键、
// 外部导航恢复、本页 replace 触发的变化不再回写（防回环）、同一动作改多个
// 键只发一次 replace（合并回写）、keep-alive 失活期间到达的深链在切回时生效。

import { defineComponent, h, KeepAlive, nextTick, ref, type Ref } from 'vue';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { createMemoryHistory, createRouter, RouterView, type Router } from 'vue-router';

import { useQueryState } from '@/composables/useQueryState';

let wrapper: VueWrapper | null = null;

afterEach(() => {
  wrapper?.unmount();
  wrapper = null;
  vi.restoreAllMocks();
});

/** 自持状态用的样例契约：?tab= 键，'commitment' 为默认态（删键） */
const TAB_PARSE = (query: Record<string, unknown>) => {
  const value = String(query.tab ?? '');
  return ['commitment', 'archive', 'players'].includes(value) ? value : 'commitment';
};
const TAB_SERIALIZE = (value: string): Record<string, string> => ({ tab: value });

/** 挂一个消费 useQueryState 的宿主组件（不经 router-view，直接挂载）。
 * setupBody 里声明的 ref 由测试闭包自己持有，宿主不外露状态 */
async function mountHost(
  initialQuery: Record<string, string>,
  setupBody: () => void,
): Promise<{ router: Router }> {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/:pathMatch(.*)*', component: { render: () => h('div') } }],
  });
  await router.push({ path: '/x', query: initialQuery });
  await router.isReady();

  const Host = defineComponent({
    setup() {
      setupBody();
      return () => h('div');
    },
  });
  wrapper = mount(Host, { global: { plugins: [router] } });
  await flushPromises();
  return { router };
}

describe('useQueryState 自持状态', () => {
  it('初始化解析合法深链进状态', async () => {
    let tab: Ref<string> | null = null;
    await mountHost({ tab: 'archive' }, () => {
      tab = useQueryState({ keys: 'tab', parse: TAB_PARSE, serialize: TAB_SERIALIZE });
    });
    expect(tab!.value).toBe('archive');
  });

  it('非法值读时校验落回默认态', async () => {
    let tab: Ref<string> | null = null;
    await mountHost({ tab: 'bogus' }, () => {
      tab = useQueryState({ keys: 'tab', parse: TAB_PARSE, serialize: TAB_SERIALIZE });
    });
    expect(tab!.value).toBe('commitment');
  });

  it('状态变化经 replace 回写 URL，不走 push', async () => {
    let tab: Ref<string> | null = null;
    const { router } = await mountHost({ tab: 'archive' }, () => {
      tab = useQueryState({ keys: 'tab', parse: TAB_PARSE, serialize: TAB_SERIALIZE });
    });
    const replaceSpy = vi.spyOn(router, 'replace');
    tab!.value = 'players';
    await nextTick();
    await flushPromises();

    expect(replaceSpy).toHaveBeenCalledTimes(1);
    expect(replaceSpy.mock.calls[0]?.[0]).toMatchObject({ query: { tab: 'players' } });
    expect(router.currentRoute.value.query.tab).toBe('players');
  });

  it('默认态回写删键不留空串', async () => {
    let tab: Ref<string> | null = null;
    const { router } = await mountHost({ tab: 'archive' }, () => {
      tab = useQueryState({
        keys: 'tab',
        parse: TAB_PARSE,
        serialize: value => (value === 'commitment' ? {} : { tab: value }),
      });
    });
    tab!.value = 'commitment';
    await nextTick();
    await flushPromises();

    expect(router.currentRoute.value.query).toEqual({});
  });

  it('外部导航恢复：query 变化写回状态', async () => {
    let tab: Ref<string> | null = null;
    const { router } = await mountHost({ tab: 'archive' }, () => {
      tab = useQueryState({ keys: 'tab', parse: TAB_PARSE, serialize: TAB_SERIALIZE });
    });
    await router.replace({ query: { tab: 'players' } });
    await flushPromises();

    expect(tab!.value).toBe('players');
  });

  it('防回环：本页 replace 引起的 query 变化不再写状态、不再回写', async () => {
    let tab: Ref<string> | null = null;
    const { router } = await mountHost({ tab: 'archive' }, () => {
      tab = useQueryState({ keys: 'tab', parse: TAB_PARSE, serialize: TAB_SERIALIZE });
    });
    const replaceSpy = vi.spyOn(router, 'replace');

    tab!.value = 'players';
    await nextTick();
    await flushPromises();
    // 回写完成后再等一轮：若存在回环，这里会积累出第二次 replace
    await flushPromises();

    expect(replaceSpy).toHaveBeenCalledTimes(1);
    expect(tab!.value).toBe('players');
  });
});

describe('useQueryState 绑定模式与合并回写', () => {
  it('绑定模式：初始化把深链写进页面状态，外部导航恢复经 set 到达', async () => {
    const state = ref('commitment');
    const apply = vi.fn((value: string) => {
      state.value = value;
    });
    const { router } = await mountHost({ tab: 'archive' }, () => {
      useQueryState({
        keys: 'tab',
        parse: TAB_PARSE,
        serialize: TAB_SERIALIZE,
        get: () => state.value,
        set: apply,
      });
    });
    expect(apply).toHaveBeenCalledTimes(1);
    expect(apply).toHaveBeenCalledWith('archive');
    expect(state.value).toBe('archive');

    await router.replace({ query: { tab: 'players' } });
    await flushPromises();
    expect(apply).toHaveBeenCalledTimes(2);
    expect(apply).toHaveBeenLastCalledWith('players');
    expect(state.value).toBe('players');
  });

  it('get 与 set 只给其一：就地报错', async () => {
    await expect(
      mountHost({}, () => {
        // 只给 set 是非法用法：类型层两个重载都拒绝，运行时就地抛错
        // @ts-expect-error 只给 set 的调用两个重载都不匹配
        useQueryState({
          keys: 'tab',
          parse: TAB_PARSE,
          serialize: TAB_SERIALIZE,
          set: () => undefined,
        });
      }),
    ).rejects.toThrow('get 与 set 必须成对提供');
  });

  it('同一动作改多个键：一轮只发一次 replace，两键同时落盘', async () => {
    let model: Ref<string> | null = null;
    let profile: Ref<string> | null = null;
    const { router } = await mountHost({}, () => {
      model = useQueryState({
        keys: 'model',
        parse: query => String(query.model ?? ''),
        serialize: value => (value ? { model: value } : {}),
      });
      profile = useQueryState({
        keys: 'profile',
        parse: query => String(query.profile ?? ''),
        serialize: value => (value ? { profile: value } : {}),
      });
    });
    const replaceSpy = vi.spyOn(router, 'replace');

    model!.value = 'gpt';
    profile!.value = 'chat';
    await nextTick();
    await flushPromises();

    expect(replaceSpy).toHaveBeenCalledTimes(1);
    expect(router.currentRoute.value.query).toEqual({ model: 'gpt', profile: 'chat' });
  });

  it('同轮把多键改回默认态：一次性删净，不互相覆盖', async () => {
    let model: Ref<string> | null = null;
    let profile: Ref<string> | null = null;
    const { router } = await mountHost({ model: 'gpt', profile: 'chat' }, () => {
      model = useQueryState({
        keys: 'model',
        parse: query => String(query.model ?? ''),
        serialize: value => (value ? { model: value } : {}),
      });
      profile = useQueryState({
        keys: 'profile',
        parse: query => String(query.profile ?? ''),
        serialize: value => (value ? { profile: value } : {}),
      });
    });

    model!.value = '';
    profile!.value = '';
    await nextTick();
    await flushPromises();

    expect(router.currentRoute.value.query).toEqual({});
  });

  it('成对键（时间窗）：联合校验解析，回写成对出现、缺位成对删除', async () => {
    let range: Ref<[number, number] | null> | null = null;
    const { router } = await mountHost({ start_time: '100', end_time: '200' }, () => {
      range = useQueryState<[number, number] | null>({
        keys: ['start_time', 'end_time'],
        parse: query => {
          const start = Number(query.start_time ?? '');
          const end = Number(query.end_time ?? '');
          return Number.isFinite(start) && Number.isFinite(end) && end > start
            ? [start, end]
            : null;
        },
        serialize: value =>
          value === null ? {} : { start_time: String(value[0]), end_time: String(value[1]) },
        equals: (a, b) => a === b || (a !== null && b !== null && a[0] === b[0] && a[1] === b[1]),
      });
    });
    expect(range!.value).toEqual([100, 200]);

    range!.value = null;
    await nextTick();
    await flushPromises();
    expect(router.currentRoute.value.query).toEqual({});
  });

  it('外来键原样保留：回写不动契约之外的键', async () => {
    let model: Ref<string> | null = null;
    const { router } = await mountHost({ model: 'gpt', request_id: 'abc' }, () => {
      model = useQueryState({
        keys: 'model',
        parse: query => String(query.model ?? ''),
        serialize: value => (value ? { model: value } : {}),
      });
    });
    model!.value = 'glm';
    await nextTick();
    await flushPromises();

    expect(router.currentRoute.value.query).toEqual({ model: 'glm', request_id: 'abc' });
  });
});

describe('useQueryState 的 keep-alive 缺口补解析', () => {
  it('失活期间到达的深链，切回页面时生效', async () => {
    const state = ref('commitment');
    const PageA = defineComponent({
      setup() {
        useQueryState({
          keys: 'tab',
          parse: TAB_PARSE,
          serialize: TAB_SERIALIZE,
          get: () => state.value,
          set: value => {
            state.value = value;
          },
        });
        return () => h('div', 'A');
      },
    });
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/a', component: PageA },
        { path: '/b', component: { render: () => h('div', 'B') } },
      ],
    });
    await router.push('/a?tab=archive');
    await router.isReady();

    const Host = defineComponent({
      setup() {
        return () => h(KeepAlive, () => h(RouterView));
      },
    });
    wrapper = mount(Host, { global: { plugins: [router] } });
    await flushPromises();
    expect(state.value).toBe('archive');

    // 切走（失活）期间 query 变化，watch 看不见
    await router.push('/b?tab=players');
    await flushPromises();
    expect(state.value).toBe('archive');

    // 带新深链切回：onActivated 补解析生效
    await router.push('/a?tab=players');
    await flushPromises();
    expect(state.value).toBe('players');
    expect(router.currentRoute.value.query.tab).toBe('players');
  });
});
