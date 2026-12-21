import axios, { type AxiosError, type InternalAxiosRequestConfig } from 'axios'
import { ElMessage } from 'element-plus'
import router from '@/router'
import { useAuthStore } from '@/stores/auth'
import { API_PREFIX } from './config'
import { refreshAccessTokenOnce } from './sse'

const client = axios.create({
  baseURL: API_PREFIX,
  timeout: 30_000,  // 缩短超时时间，避免长时间占用连接
})

type RetryableConfig = InternalAxiosRequestConfig & { _retry?: boolean }

// 请求拦截器：注入 JWT（懒加载 store 避免循环依赖）
client.interceptors.request.use((config: InternalAxiosRequestConfig) => {
  const token = localStorage.getItem('nuke-agent-token')
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

// 响应拦截器：统一错误处理 + access token 过期自动 refresh 并重试一次
client.interceptors.response.use(
  res => res,
  async (error: AxiosError<{ detail: string }>) => {
    const status = error.response?.status
    const detail = error.response?.data?.detail
    const original = error.config as RetryableConfig | undefined
    const url = String(original?.url ?? '')

    // 401 且不是登录/刷新接口本身：尝试用 refresh token 换新 access token 后重放一次
    if (status === 401 && original && !original._retry && !url.includes('/auth/')) {
      original._retry = true
      const newToken = await refreshAccessTokenOnce()
      if (newToken) {
        ;(original.headers as unknown as Record<string, unknown>).Authorization = `Bearer ${newToken}`
        return client(original)
      }
    }

    if (status === 401) {
      // 同时清除 Pinia store（响应式 token）和 localStorage，
      // 否则 auth.isLoggedIn 仍为 true，router.push('/login') 会被导航守卫重定向回 /dashboard
      useAuthStore().logout()
      router.push('/login').catch(() => {})
      return Promise.reject(error)
    }

    if (status === 403) {
      ElMessage.error('权限不足')
    } else if (status === 429) {
      ElMessage.warning('请求过于频繁，请稍后再试')
    } else if (status && status >= 500) {
      ElMessage.error(detail ?? '服务异常，请稍后重试')
    } else if (detail) {
      ElMessage.error(detail)
    }

    return Promise.reject(error)
  },
)

export default client
