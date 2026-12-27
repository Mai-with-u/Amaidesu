// LLMHistory.vue 查询参数直达筛选的源码结构守护测试
//
// 直达筛选的读时校验、replace 回写与 query 恢复机械已收敛进 useQueryState
// （契约自身的行为有单测覆盖）；本文件守护页面接线：每个支持的查询参数都有
// 对应的契约实例、绑定到 queryParams / dateRange 的正确字段，且契约初始化
// 发生在首拉之前——漏接会导致带参跳入后筛选不生效。

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const sfcSource = readFileSync(
  fileURLToPath(new URL('./LLMHistory.vue', import.meta.url)),
  'utf-8',
);

describe('LLMHistory 直达筛选参数', () => {
  it('六个查询参数都有 useQueryState 契约实例', () => {
    expect(sfcSource).toContain("keys: 'model_name'");
    expect(sfcSource).toContain("keys: 'profile'");
    expect(sfcSource).toContain("keys: ['start_time', 'end_time']");
    expect(sfcSource).toContain("keys: 'success_only'");
    expect(sfcSource).toContain("keys: 'latency_gt_ms'");
    expect(sfcSource).toContain("keys: 'session'");
  });

  it('各键绑定到正确的页面状态字段', () => {
    expect(sfcSource).toContain('get: () => queryParams.value.model_name');
    expect(sfcSource).toContain('get: () => queryParams.value.profile_name');
    expect(sfcSource).toContain('get: () => dateRange.value');
    expect(sfcSource).toContain('get: () => queryParams.value.success_only');
    expect(sfcSource).toContain('get: () => queryParams.value.latency_gt_ms');
    expect(sfcSource).toContain('get: () => queryParams.value.live_session_id');
  });

  it('契约初始化发生在首拉（fetchHistory）之前', () => {
    const firstContract = sfcSource.indexOf('useQueryState<');
    const lastContract = sfcSource.lastIndexOf('useQueryState<');
    expect(firstContract).toBeGreaterThan(-1);
    expect(lastContract).toBeGreaterThan(firstContract);
    expect(sfcSource.indexOf('onMounted(()')).toBeGreaterThan(lastContract);
  });

  it('?session= 场次深链走全站统一格式（utils/sessionDeepLink）', () => {
    expect(sfcSource).toContain('parseSessionDeepLink(query.session)');
  });

  it('场次筛选随筛选联动：统计请求带场次、筛选防抖与回写都在', () => {
    expect(sfcSource).toContain('live_session_id: queryParams.value.live_session_id');
    expect(sfcSource).toContain('() => queryParams.value.live_session_id');
    expect(sfcSource).toContain('useDebounceFn');
  });
});
