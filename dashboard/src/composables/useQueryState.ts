/**
 * 单个（或成对）URL 查询参数与页面状态的双向契约。
 *
 * 收敛页面各自手写的三段深链机械：setup 期把 query 解析进状态（读时校验，
 * 非法值就地落回默认态）；状态变化回写 URL（router.replace 不产生历史记录，
 * 默认态删键不留空串）；query 变化恢复状态（本页 replace 触发的变化解析后
 * 与现值一致，跳过——不回写自己刚写的值）。
 *
 * 两种用法：
 * - 自持状态：不传 get/set，组合式自建 ref 并返回，页面 watch 它做页内联动
 *   （记忆页 tab、问题反馈页选中编号）；
 * - 绑定页面既有状态：传 get/set，把 query 契约挂到页面现成的响应式字段上
 *   （LLM 历史页把六个筛选键绑到 queryParams 与日期范围）。
 *
 * 回写合并：同组件内的全部实例共享一条 replace 通道，一轮只发一次 replace
 * ——一个动作同时改多个键（如筛选重置）不会各自拿着过期的 route.query 互相
 * 覆盖；不属于任何实例的外来键（如 ?request_id=）原样保留。
 *
 * keep-alive 生命周期语义：路由被 keep-alive 缓存的页面失活期间，route.query
 * 的 watch 不触发（实验结论），离开期间到达的深链变化不会被看见；本组合式在
 * onActivated 重新解析当前 query 补上这段缺口，带回新深链切回页面即生效。
 * 不含定时器、事件订阅或 WebSocket。
 */

import { getCurrentInstance, nextTick, onActivated, ref, watch, type Ref } from 'vue';
import {
  useRoute,
  useRouter,
  type LocationQuery,
  type LocationQueryRaw,
  type RouteLocationNormalizedLoaded,
  type Router,
} from 'vue-router';

export interface UseQueryStateOptions<T> {
  /** URL 上的键名；一个逻辑状态可占多个键（如时间窗的 start_time + end_time） */
  keys: string | readonly string[];
  /** 读时校验：从整条 query 解析状态，非法值就地落回默认态 */
  parse: (query: LocationQuery) => T;
  /** 回写序列化：返回的键值对并入当前 query；键缺位或值为 undefined 即从 URL 删除 */
  serialize: (value: T) => Partial<Record<string, string>>;
  /** 解析结果与现值的相等判定，缺省 Object.is；数组/对象状态必须提供 */
  equals?: (a: T, b: T) => boolean;
  /** 绑定模式：读页面既有状态（与 set 成对提供；省略时组合式自建 ref） */
  get?: () => T;
  /** 绑定模式：写页面既有状态 */
  set?: (value: T) => void;
}

/** 单个 query 键的契约登记：回写合并时按实例逐条重序列化 */
interface QueryStateEntry {
  keys: readonly string[];
  serialize: () => Partial<Record<string, string>>;
}

/** 同组件实例内全部 query 键实例共享的回写通道 */
interface QueryStateGroup {
  router: Router;
  /** 响应式路由对象：flush 时读到的总是当前 query */
  route: RouteLocationNormalizedLoaded;
  entries: QueryStateEntry[];
  flushScheduled: boolean;
}

/** 组件实例 → 该实例登记的全部 query 键实例（WeakMap：卸载后随实例回收） */
const groupsByInstance = new WeakMap<object, QueryStateGroup>();

function createGroup(router: Router, route: RouteLocationNormalizedLoaded): QueryStateGroup {
  return { router, route, entries: [], flushScheduled: false };
}

/** 拿到当前组件实例的回写组；组件外调用（极端场景）各自成组，互不合并 */
function groupFor(
  instance: object | null,
  router: Router,
  route: RouteLocationNormalizedLoaded,
): QueryStateGroup {
  if (instance === null) return createGroup(router, route);
  const existing = groupsByInstance.get(instance);
  if (existing) return existing;
  const group = createGroup(router, route);
  groupsByInstance.set(instance, group);
  return group;
}

/**
 * 一轮回写：从当前 URL 出发把全部实例重序列化后合并成一条 query，一次
 * replace 落盘。读全部实例（而非只读变更过的）保证同一动作改多个键时
 * 各键的取值来自同一时刻的状态。
 */
function flushWriteback(group: QueryStateGroup): void {
  group.flushScheduled = false;
  const query: Record<string, unknown> = { ...group.route.query };
  for (const entry of group.entries) {
    const serialized = entry.serialize();
    // 键缺位或序列化成 undefined 都视为默认态：从 URL 删掉而不是留空串
    for (const key of entry.keys) {
      const value = serialized[key];
      if (value === undefined) delete query[key];
      else query[key] = value;
    }
  }
  void group.router.replace({ query: query as LocationQueryRaw });
}

/** 登记回写并排定一轮合并 flush（同一轮的后续登记不再重复排） */
function scheduleWriteback(group: QueryStateGroup): void {
  if (group.flushScheduled) return;
  group.flushScheduled = true;
  void nextTick(() => flushWriteback(group));
}

export function useQueryState<T>(
  options: UseQueryStateOptions<T> & { get: () => T; set: (value: T) => void },
): void;
export function useQueryState<T>(
  options: UseQueryStateOptions<T> & { get?: undefined; set?: undefined },
): Ref<T>;
export function useQueryState<T>(options: UseQueryStateOptions<T>): Ref<T> | void {
  if ((options.get === undefined) !== (options.set === undefined)) {
    throw new Error('useQueryState 的 get 与 set 必须成对提供（自持状态则都不传）');
  }

  const route = useRoute();
  const router = useRouter();
  const keys: readonly string[] =
    typeof options.keys === 'string' ? [options.keys] : [...options.keys];
  const equals = options.equals ?? ((a: T, b: T) => Object.is(a, b));

  const bound = options.get !== undefined && options.set !== undefined;
  const owned = bound ? null : ref<T>(options.parse(route.query));
  const getState = bound ? options.get! : () => owned!.value;
  const setState = bound
    ? options.set!
    : (value: T) => {
        owned!.value = value;
      };

  // 绑定模式在 setup 期把深链写进页面状态（首拉之前）；自持模式 ref 初值
  // 即解析结果，无需再写。两者都不触发回写
  if (bound) setState(options.parse(route.query));

  const instance = getCurrentInstance();
  const group = groupFor(instance, router, route);
  const entry: QueryStateEntry = {
    keys,
    serialize: () => options.serialize(getState()),
  };
  group.entries.push(entry);

  // 状态变化 → 排定一次合并回写。绑定模式 watch 页面状态本身（以 options.get
  // 的判空收窄类型，与 bound 同义）
  if (options.get !== undefined) {
    watch(options.get, () => scheduleWriteback(group));
  } else {
    watch(owned!, () => scheduleWriteback(group));
  }

  /** query 变化恢复：解析后与现值一致（本页 replace 触发）时跳过，否则写回状态 */
  function applyFromQuery(query: LocationQuery): void {
    const parsed = options.parse(query);
    if (!equals(parsed, getState())) setState(parsed);
  }

  watch(
    () => route.query,
    query => {
      applyFromQuery(query);
    },
  );

  // keep-alive 失活期间的 query 变化 watch 看不见，切回时补一次解析——
  // 离开期间到达的深链（他页跳入、前进后退）在此生效
  if (instance !== null) {
    onActivated(() => applyFromQuery(route.query));
  }

  return owned ?? undefined;
}
