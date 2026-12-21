// 统一 API 基址配置
// - 默认空字符串 = 同源：开发环境走 Vite proxy，生产环境走 nginx `/api/` 反向代理
// - 前后端分离部署时通过构建参数 VITE_API_BASE_URL 指定（如 https://api.example.com）
export const API_BASE = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/+$/, '')
export const API_PREFIX = `${API_BASE}/api/v1`
