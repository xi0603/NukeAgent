// SSE 请求辅助：统一附带 JWT；遇到 401 时用 refresh token 换新 access token 并重试一次
// 跨标签页单飞：优先用 Web Locks API 串行化刷新（避免多标签页同时轮换触发复用检测）
import axios from 'axios'
import { API_PREFIX } from './config'

const TOKEN_TS_KEY = 'nuke-agent-token-updated-at'
let refreshing: Promise<string | null> | null = null

async function performRefresh(): Promise<string | null> {
  const refreshToken = localStorage.getItem('nuke-agent-refresh-token')
  if (!refreshToken) return null
  try {
    const { data } = await axios.post(
      `${API_PREFIX}/auth/refresh`,
      { refresh_token: refreshToken },
      { timeout: 15_000 },
    )
    if (!data?.access_token) return null
    localStorage.setItem('nuke-agent-token', data.access_token)
    if (data.refresh_token) localStorage.setItem('nuke-agent-refresh-token', data.refresh_token)
    localStorage.setItem(TOKEN_TS_KEY, String(Date.now()))
    return data.access_token as string
  } catch {
    return null
  }
}

export async function refreshAccessToken(): Promise<string | null> {
  const locks = (navigator as unknown as { locks?: { request: Function } })?.locks
  if (locks?.request) {
    const before = localStorage.getItem(TOKEN_TS_KEY)
    return await locks.request('nuke-token-refresh', async () => {
      const currentTs = localStorage.getItem(TOKEN_TS_KEY)
      const currentAccess = localStorage.getItem('nuke-agent-token')
      // 等锁期间其他标签页已刷新过 → 直接复用最新 access token
      if (before && currentTs && currentTs !== before && currentAccess) return currentAccess
      return await performRefresh()
    })
  }
  return await performRefresh()
}

export function refreshAccessTokenOnce(): Promise<string | null> {
  if (!refreshing) {
    refreshing = refreshAccessToken().finally(() => { refreshing = null })
  }
  return refreshing
}

export async function sseFetch(input: string, init: RequestInit = {}, retried = false): Promise<Response> {
  const token = localStorage.getItem('nuke-agent-token') || ''
  const headers: Record<string, string> = {
    ...((init.headers as Record<string, string> | undefined) ?? {}),
  }
  if (token) headers.Authorization = `Bearer ${token}`

  const resp = await fetch(input, { ...init, headers })
  if (resp.status === 401 && !retried) {
    const newToken = await refreshAccessTokenOnce()
    if (newToken) return sseFetch(input, init, true)
  }
  return resp
}
