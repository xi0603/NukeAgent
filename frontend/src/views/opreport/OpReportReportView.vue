<template>
  <div class="opreport-report">
    <el-page-header @back="router.push('/opreport')" title="返回" content="运行报告审查报告" />

    <div v-if="loading" style="margin-top: 24px">
      <el-skeleton :rows="10" animated />
    </div>

    <template v-else-if="review?.status === 'done' && review.dimension_scores">
      <!-- 综合评分 -->
      <el-card style="margin: 16px 0; text-align: center">
        <div class="total-score">{{ review.weighted_score?.toFixed(1) }}</div>
        <div class="total-label">综合评分（满分 100）</div>
        <div class="total-comment" v-if="review.summary?.overall_comment">
          {{ review.summary.overall_comment }}
        </div>
      </el-card>

      <!-- 六维度评分 -->
      <el-row :gutter="16" style="margin-bottom: 16px">
        <el-col
          :span="8"
          v-for="dim in review.dimension_scores"
          :key="dim.key"
          style="margin-bottom: 16px"
        >
          <DimensionScoreCard
            :dimension="dim.dimension"
            :score="dim.score"
            :weight="dim.weight"
            :issues="dim.issues"
            :suggestions="dim.suggestions"
          />
        </el-col>
      </el-row>

      <!-- 问题清单 -->
      <el-card v-if="review.issues?.length" style="margin-bottom: 16px">
        <template #header>问题清单（按优先级排序）</template>
        <el-table :data="review.issues" size="small">
          <el-table-column label="优先级" width="80">
            <template #default="{ row }">
              <el-tag :type="priorityType(row.priority)" size="small">{{ row.priority }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="dimension" label="维度" width="100" />
          <el-table-column prop="description" label="问题描述" />
          <el-table-column prop="location" label="原文位置" width="160" />
          <el-table-column prop="suggestion" label="修改建议" />
        </el-table>
      </el-card>

      <!-- 质疑评审 / 人在环 / 最终结果 -->
      <el-card v-if="review.quality_audit" style="margin-bottom: 16px" shadow="never">
        <template #header>
          <div style="display: flex; align-items: center; gap: 8px">
            <span>⚖️ 质量闸门（质疑评审 → 人工在环 → 结果汇总）</span>
            <el-tag :type="auditTagType(review.quality_audit.status)" size="small">
              {{ auditStatusLabel(review.quality_audit.status) }}
            </el-tag>
          </div>
        </template>

        <el-descriptions :column="3" border size="small" style="margin-bottom: 12px">
          <el-descriptions-item label="合理性得分">
            <b>{{ review.quality_audit.reasonableness_score }}</b> / 100
          </el-descriptions-item>
          <el-descriptions-item label="质疑评审置信度">
            {{ Math.round((review.quality_audit.confidence ?? 0) * 100) }}%
          </el-descriptions-item>
          <el-descriptions-item label="评审结论">
            <el-tag :type="review.quality_audit.verdict === 'pass' ? 'success' : 'danger'" size="small">
              {{ review.quality_audit.verdict === 'pass' ? '合理 · 放行' : '不合理 · 转人工' }}
            </el-tag>
          </el-descriptions-item>
        </el-descriptions>

        <p v-if="review.quality_audit.critic_output?.overall_comment" style="margin: 0 0 10px; color: #303133; line-height: 1.7">
          {{ review.quality_audit.critic_output.overall_comment }}
        </p>

        <el-alert
          v-if="review.quality_audit.status === 'pending_human'"
          type="warning"
          :closable="false"
          show-icon
          style="margin-bottom: 10px"
          :title="`质疑评审认为该结果不合理，已转考官/管理员人工复核${review.quality_audit.error_msg ? '（' + review.quality_audit.error_msg + '）' : ''}。人工处理后将自动生成最终结果。`"
        />

        <el-collapse v-if="review.quality_audit.critic_output?.findings?.length">
          <el-collapse-item :title="`查看质疑发现（${review.quality_audit.critic_output.findings.length} 条）`" name="findings">
            <el-table :data="review.quality_audit.critic_output.findings" size="small">
              <el-table-column label="严重度" width="80">
                <template #default="{ row }">
                  <el-tag :type="row.severity === 'high' ? 'danger' : (row.severity === 'medium' ? 'warning' : 'info')" size="small">
                    {{ row.severity }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="category" label="类别" width="110" />
              <el-table-column prop="target" label="对象" width="120" />
              <el-table-column prop="challenge" label="质疑点" min-width="180" />
              <el-table-column prop="suggestion" label="整改建议" min-width="160" />
            </el-table>
          </el-collapse-item>
        </el-collapse>

        <!-- 最终汇总结果 -->
        <div v-if="review.quality_audit.final_result" class="final-result">
          <div class="final-title">🧾 {{ review.quality_audit.final_result.title || '最终汇总结果' }}</div>
          <div class="final-conclusion">{{ review.quality_audit.final_result.final_conclusion }}</div>
          <div class="final-meta">
            <el-tag size="small" type="primary">最终得分 {{ review.quality_audit.final_result.final_score }}</el-tag>
            <el-tag size="small" :type="review.quality_audit.final_result.risk_level === 'high' ? 'danger' : (review.quality_audit.final_result.risk_level === 'low' ? 'success' : 'warning')">
              风险等级 {{ review.quality_audit.final_result.risk_level }}
            </el-tag>
            <el-tag size="small" type="info">{{ releaseStatusLabel(review.quality_audit.final_result.release_status) }}</el-tag>
          </div>
          <p class="final-line"><b>质疑评审处置：</b>{{ review.quality_audit.final_result.critic_verdict_summary }}</p>
          <p class="final-line"><b>人工处理：</b>{{ review.quality_audit.final_result.human_decision_summary }}</p>
          <div v-if="review.quality_audit.final_result.required_actions?.length" class="final-line">
            <b>后续动作：</b>
            <ul style="margin: 4px 0 0; padding-left: 18px">
              <li v-for="(a, i) in review.quality_audit.final_result.required_actions" :key="i">{{ a }}</li>
            </ul>
          </div>
        </div>
      </el-card>

      <!-- 总结 -->
      <el-card v-if="review.summary">
        <template #header>综合建议</template>
        <el-row :gutter="16">
          <el-col :span="12">
            <div class="summary-section">
              <div class="summary-title">✅ 亮点</div>
              <ul>
                <li v-for="(h, i) in review.summary.highlights" :key="i">{{ h }}</li>
              </ul>
            </div>
          </el-col>
          <el-col :span="12">
            <div class="summary-section">
              <div class="summary-title">🔧 核心改进项</div>
              <ul>
                <li v-for="(c, i) in review.summary.core_improvements" :key="i">{{ c }}</li>
              </ul>
            </div>
          </el-col>
        </el-row>
        <div class="fit-assessment" v-if="review.summary.fit_assessment">
          <b>值班岗位胜任度评估：</b>{{ review.summary.fit_assessment }}
        </div>
      </el-card>
    </template>

    <el-card v-else-if="review?.status === 'processing'" style="margin-top: 16px; text-align: center">
      <el-icon class="is-loading" style="font-size: 32px; color: #1677ff"><Loading /></el-icon>
      <p>AI 正在审查中，请稍候...</p>
      <p style="color: #8c8c8c; font-size: 13px">通常需要 30-60 秒</p>
      <p v-if="transientError" style="color: #d46b08; font-size: 13px">{{ transientError }}</p>
    </el-card>

    <el-card v-else-if="review?.status === 'failed'" style="margin-top: 16px; text-align: center">
      <el-result icon="error" title="审查失败" :sub-title="review?.error_msg || '请重新上传运行报告'">
        <template #extra>
          <el-button type="primary" @click="router.push('/opreport')">重新上传</el-button>
        </template>
      </el-result>
    </el-card>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, onUnmounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Loading } from '@element-plus/icons-vue'
import { opreportApi, type ReviewDetail } from '@/api/opreport'
import DimensionScoreCard from '@/components/opreport/DimensionScoreCard.vue'

const route = useRoute()
const router = useRouter()
const loading = ref(true)
const review = ref<ReviewDetail | null>(null)
const transientError = ref('')
let pollTimer: ReturnType<typeof setTimeout> | null = null
let mounted = false
let auditWaitTicks = 0

function auditTagType(status: string) {
  if (status === 'passed') return 'success'
  if (status === 'human_resolved') return 'primary'
  if (status === 'pending_human') return 'warning'
  return 'info'
}
function auditStatusLabel(status: string) {
  const map: Record<string, string> = {
    passed: '自动放行', pending_human: '待人工复核', resolving: '人工处理中', human_resolved: '人工已处理',
  }
  return map[status] ?? status
}
function releaseStatusLabel(status?: string) {
  const map: Record<string, string> = {
    auto_released: '质疑评审通过 · 自动放行', human_approved: '人工认可放行', human_modified: '人工修改放行',
  }
  return map[status ?? ''] ?? (status || '—')
}

function priorityType(p: string) {
  if (p === 'high') return 'danger'
  if (p === 'medium') return 'warning'
  return 'info'
}

async function fetchReview() {
  if (!mounted) return
  try {
    const { data } = await opreportApi.getReview(route.params.reviewId as string)
    if (!mounted) return  // navigated away while request was in-flight
    transientError.value = ''
    review.value = data
    // 运行报告状态先置 done，质量闸门（质疑评审/汇总）紧随其后落库；
    // done 但尚未看到审计记录时多轮询几次，避免用户错过评审结果
    const waitingAudit = data.status === 'done' && !data.quality_audit && auditWaitTicks < 10
    if (waitingAudit) auditWaitTicks += 1
    if (data.status !== 'processing' && !waitingAudit) stopPoll()
  } catch {
    if (mounted) transientError.value = '服务短暂不可用，正在自动重试...'
  } finally {
    if (mounted) loading.value = false
  }
}

function stopPoll() {
  if (pollTimer) { clearTimeout(pollTimer); pollTimer = null }
}

onMounted(() => {
  mounted = true
  fetchReview()
  // 使用递归setTimeout替代setInterval，避免请求堆积
  // 同时减轻浏览器并发连接压力
  const schedulePoll = () => {
    if (!mounted) return
    pollTimer = setTimeout(async () => {
      await fetchReview()
      // 仅在未拿到终态时继续轮询（处理中的短暂请求失败也会继续）
      if (mounted && (!review.value || review.value.status === 'processing' || (review.value.status === 'done' && !review.value.quality_audit && auditWaitTicks < 10))) {
        schedulePoll()
      }
    }, 5_000) // 缩短到5秒，更快响应完成状态
  }
  schedulePoll()
})
onUnmounted(() => {
  mounted = false
  stopPoll()
})
</script>

<style scoped>
.opreport-report { max-width: 1100px; }
.total-score { font-size: 56px; font-weight: 700; color: #1677ff; line-height: 1; }
.total-label { font-size: 14px; color: #8c8c8c; margin: 4px 0 8px; }
.total-comment { font-size: 14px; color: #595959; max-width: 600px; margin: 0 auto; }
.summary-section { margin-bottom: 12px; }
.summary-title { font-weight: 500; margin-bottom: 6px; }
.summary-section ul { padding-left: 20px; margin: 0; font-size: 14px; line-height: 1.8; }
.fit-assessment { margin-top: 12px; font-size: 14px; color: #595959; }

.final-result {
  margin-top: 14px;
  padding: 12px 14px;
  border-radius: 8px;
  background: linear-gradient(135deg, #f6ffed 0%, #f0f9ff 100%);
  border: 1px solid #b7eb8f;
}
.final-title { font-weight: 600; color: #262626; margin-bottom: 6px; }
.final-conclusion { color: #303133; line-height: 1.7; margin-bottom: 8px; }
.final-meta { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; }
.final-line { margin: 4px 0; font-size: 13px; color: #595959; line-height: 1.6; }
</style>
