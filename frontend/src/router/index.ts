import { createRouter, createWebHistory } from 'vue-router'
import { useAuthStore } from '@/stores/auth'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: '/login',
      name: 'login',
      component: () => import('@/views/LoginView.vue'),
      meta: { public: true },
    },
    {
      path: '/',
      component: () => import('@/components/layout/AppLayout.vue'),
      meta: { requiresAuth: true },
      children: [
        {
          path: '',
          redirect: '/dashboard',
        },
        {
          path: 'dashboard',
          name: 'dashboard',
          component: () => import('@/views/DashboardView.vue'),
        },
        // AI 助手（统一入口）
        {
          path: 'chat',
          name: 'chat',
          component: () => import('@/views/UnifiedChatView.vue'),
        },
        // QA 问答
        {
          path: 'qa',
          name: 'qa',
          component: () => import('@/views/qa/QAChatView.vue'),
        },
        // 安全月考
        {
          path: 'safety-exam',
          name: 'safety-exam',
          component: () => import('@/views/safety-exam/SafetyExamSubmitView.vue'),
        },
        {
          path: 'safety-exam/:submissionId',
          name: 'safety-exam-result',
          component: () => import('@/views/safety-exam/SafetyExamResultView.vue'),
        },
        // 运行报告审查
        {
          path: 'opreport',
          name: 'opreport',
          component: () => import('@/views/opreport/OpReportUploadView.vue'),
        },
        {
          path: 'opreport/:reviewId',
          name: 'opreport-report',
          component: () => import('@/views/opreport/OpReportReportView.vue'),
        },
        // 执照答辩
        {
          path: 'interview',
          name: 'interview',
          component: () => import('@/views/interview/InterviewSetupView.vue'),
        },
        {
          path: 'interview/:sessionId',
          name: 'interview-chat',
          component: () => import('@/views/interview/InterviewChatView.vue'),
        },
        // 考官端（需要 examiner/admin 角色）
        {
          path: 'examiner/safety-exam-review',
          name: 'examiner-safety-exam-review',
          component: () => import('@/views/examiner/SafetyExamReviewView.vue'),
          meta: { requiresExaminer: true },
        },
        {
          path: 'examiner/knowledge-pending',
          name: 'examiner-knowledge-pending',
          component: () => import('@/views/examiner/KnowledgePendingView.vue'),
          meta: { requiresExaminer: true },
        },
      ],
    },
    {
      path: '/:pathMatch(.*)*',
      redirect: '/dashboard',
    },
  ],
})

router.beforeEach((to, _from, next) => {
  const auth = useAuthStore()

  if (to.meta.public) {
    if (auth.isLoggedIn && to.name === 'login') return next('/dashboard')
    return next()
  }

  if (!auth.isLoggedIn) return next('/login')

  if (to.meta.requiresExaminer && !auth.isExaminer) return next('/dashboard')

  next()
})

export default router
