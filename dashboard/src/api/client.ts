/**
 * Dashboard 共享 axios 实例。
 *
 * 全部域客户端（本目录各文件）统一经这里发出的实例访问后端 `/api/v1`：
 * 超时、请求头与全局行为一致；切片 / 场次等既有域文件从 `@/api`（转发桶）
 * 或直接从本文件拿到的都是同一个实例。
 */
import axios from 'axios';

const api = axios.create({
  baseURL: '/api/v1',
  timeout: 10000,
  headers: {
    'Content-Type': 'application/json',
  },
});

export default api;
