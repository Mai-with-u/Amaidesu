// llm.ts 请求图片缩略地址助手的测试：URL 形态与 request_id 转义

import { describe, expect, it } from 'vitest';

import { requestImageThumbnailUrl } from '@/api/llm';

describe('requestImageThumbnailUrl', () => {
  it('拼出缩略端点地址并对指针做 URL 转义', () => {
    expect(requestImageThumbnailUrl('req_abc123')).toBe(
      '/api/v1/llm/history/req_abc123/images/thumbnail',
    );
    expect(requestImageThumbnailUrl('req/a b')).toBe(
      '/api/v1/llm/history/req%2Fa%20b/images/thumbnail',
    );
  });
});
