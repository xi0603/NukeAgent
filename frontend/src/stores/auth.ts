import { defineStore } from 'pinia'
import { ref, computed } from 'vue'

interface UserInfo {
  userId: string
  role: 'operator' | 'examiner' | 'admin'
  tenantId: string
  username?: string
}

export const useAuthStore = defineStore('auth', () => {
  const token = ref<string | null>(localStorage.getItem('nuke-agent-token'))
  const refreshToken = ref<string | null>(localStorage.getItem('nuke-agent-refresh-token'))
  const user = ref<UserInfo | null>((() => {
    try {
      return JSON.parse(localStorage.getItem('nuke-agent-user') ?? 'null')
    } catch {
      return null
    }
  })())

  const isLoggedIn = computed(() => !!token.value)
  const isExaminer = computed(() =>
    user.value?.role === 'examiner' || user.value?.role === 'admin'
  )

  function login(accessToken: string, userInfo: UserInfo, newRefreshToken?: string) {
    token.value = accessToken
    user.value = userInfo
    localStorage.setItem('nuke-agent-token', accessToken)
    localStorage.setItem('nuke-agent-user', JSON.stringify(userInfo))
    if (newRefreshToken) {
      refreshToken.value = newRefreshToken
      localStorage.setItem('nuke-agent-refresh-token', newRefreshToken)
    }
  }

  function logout() {
    token.value = null
    refreshToken.value = null
    user.value = null
    localStorage.removeItem('nuke-agent-token')
    localStorage.removeItem('nuke-agent-refresh-token')
    localStorage.removeItem('nuke-agent-user')
  }

  return { token, refreshToken, user, isLoggedIn, isExaminer, login, logout }
})
