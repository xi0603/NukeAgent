<template>
  <div class="quality-audit-page">
    <el-card>
      <template #header>
        <div class="card-header">
          <div>
            <span style="font-weight: 600">质疑评审 · 人工复核</span>
            <el-tag type="danger" size="small" style="margin-left: 8px">
              {{ list.length }} 项待处理
            </el-tag>
          </div>
          <el-button :icon="Refresh" circle size="small" @click="fetchList" />
        </div>
      </template>

      <el-alert
        type="info"
        :closable="false"
        show-icon
        style="margin-bottom: 14px"
        title="质疑评审 Agent 会严苛复核运行报告审查与试卷批改结果：合理性达标自动放行；不达标则进入本页，由考官/管理员人工放行或修改后，由结果汇总 Agent 生成最终结果。"
      />

      <el-table :data="list" v-loading="loading" size="default">
        <el-table-column label="目标类型" width="130">
          <template #default="{ row }">
            <el-tag :type="row.target_type === 'opreport' ? 'info' : 'warning'" size="small">
              {{ targetTypeLabel(row.target_type) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="target_id" label="目标 ID" min-width="200" show-overflow-tooltip />
        <el-table-column label="质疑评审结论" width="150">
          <template #default="{ row }">
            <el-tag type="danger" size="small">不合理 · 待人工</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="合理性得分" width="120">
          <template #default="{ row }">
            <b :style="{ color: scoreColor(row.reasonableness_score) }">
              {{ row.reasonableness_score }}
            </b>
            / 100
          </template>
        </el-table-column>
        <el-table-column label="质疑条数" width="100">
          <template #default="{ row }">
            {{ row.critic_output?.findings?.length ?? 0 }}
          </template>
        </el-table-column>
        <el-table-column label="更新时间" width="180">
          <template #default="{ row }">{{ formatTime(row.updated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="110" fixed="right">
          <template #default="{ row }">
            <el-button type="primary" text size="small" @click="openDetail(row)">
              处理
            </el-button>
          </template>
        </el-table-column>
      </el-table>

      <el-empty v-if="!loading && list.length === 0" description="暂无待人工处理的质疑评审任务" />
    </el-card>

    <!-- 详情与人工处理抽屉 -->
    <el-drawer
      v-model="drawerVisible"
      title="质疑评审详情与人工处理"
      size="62%"
      direction="rtl"
      destroy-on-close
    >
      <div v-if="current" class="detail-body">
        <el-descriptions :column="2" border size="small" style="margin-bottom: 16px">
          <el-descriptions-item label="审计 ID">{{ current.audit_id }}</el-descriptions-item>
          <el-descriptions-item label="状态">
            <el-tag type="danger" size="small">{{ statusLabel(current.status) }}</el-tag>
          </el-descriptions-item>
          <el-descriptions-item label="目标类型">{{ targetTypeLabel(current.target_type) }}</el-descriptions-item>
          <el-descriptions-item label="目标 ID">{{ current.target_id }}</el-descriptions-item>
          <el-descriptions-item label="合理性得分">
            <b :style="{ color: scoreColor(current.reasonableness_score) }">
              {{ current.reasonableness_score }}
            </b>
            / 100（阈值 80）
          </el-descriptions-item>
          <el-descriptions-item label="置信度">
            {{ Math.round((current.confidence ?? 0) * 100) }}%
          </el-descriptions-item>
        </el-descriptions>

        <el-alert
          v-if="current.error_msg"
          type="error"
          :closable="false"
          show-icon
          :title="`异常信息：${current.error_msg}`"
          style="margin-bottom: 14px"
        />

        <!-- 质疑评审意见 -->
        <el-card shadow="never" style="margin-bottom: 16px">
          <template #header>
            <span>⚖️ 质疑评审 Agent 意见</span>
          </template>
          <p class="overall-comment">{{ current.critic_output?.overall_comment || '（无总体评价）' }}</p>

          <div v-if="current.critic_output?.decision_reasons?.length" class="reason-list">
            <b>拦截理由：</b>
            <el-tag
              v-for="(r, i) in current.critic_output.decision_reasons"
              :key="i"
              type="danger"
              size="small"
              style="margin: 3px 6px 3px 0"
            >{{ r }}</el-tag>
          </div>

          <el-table
            v-if="current.critic_output?.findings?.length"
            :data="current.critic_output.findings"
            size="small"
            style="margin-top: 12px"
          >
            <el-table-column label="严重度" width="80">
              <template #default="{ row }">
                <el-tag :type="severityType(row.severity)" size="small">{{ row.severity }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="category" label="类别" width="110" />
            <el-table-column prop="target" label="对象" width="130" show-overflow-tooltip />
            <el-table-column prop="challenge" label="质疑点" min-width="180" />
            <el-table-column prop="evidence" label="依据" min-width="150" show-overflow-tooltip />
            <el-table-column prop="suggestion" label="整改建议" min-width="150" show-overflow-tooltip />
          </el-table>

          <el-table
            v-if="current.critic_output?.item_assessments?.length"
            :data="current.critic_output.item_assessments"
            size="small"
            style="margin-top: 12px"
          >
            <el-table-column prop="item" label="逐项对象" width="160" show-overflow-tooltip />
            <el-table-column prop="score" label="合理性得分" width="100" />
            <el-table-column prop="verdict" label="判断" width="120">
              <template #default="{ row }">
                <el-tag :type="row.verdict === 'reasonable' ? 'success' : (row.verdict === 'questionable' ? 'warning' : 'danger')" size="small">
                  {{ row.verdict }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="comment" label="评价" min-width="200" show-overflow-tooltip />
          </el-table>
        </el-card>

        <!-- 人工处理表单 -->
        <el-card shadow="never">
          <template #header>
            <span>🧑‍⚖️ 人工处理（人在环）</span>
          </template>

          <el-form :model="form" label-width="110px">
            <el-form-item label="处理方式">
              <el-radio-group v-model="form.action">
                <el-radio label="approve">认可 AI 结果并放行</el-radio>
                <el-radio label="modify">人工修改后放行</el-radio>
              </el-radio-group>
            </el-form-item>

            <el-form-item label="最终得分（可选）">
              <el-input-number
                v-model="form.final_score"
                :min="0"
                :max="1000"
                :precision="1"
                :controls="false"
                placeholder="不填则沿用上游得分"
                style="width: 200px"
              />
            </el-form-item>

            <el-form-item label="补充结论（可选）">
              <el-input
                v-model="form.override_comment"
                type="textarea"
                :rows="2"
                maxlength="2000"
                placeholder="人工补充的最终结论/更正说明"
              />
            </el-form-item>

            <el-form-item label="处理说明" required>
              <el-input
                v-model="form.note"
                type="textarea"
                :rows="3"
                maxlength="2000"
                placeholder="说明为什么认可/修改该结果（会写入最终汇总与审计日志）"
              />
            </el-form-item>

            <el-alert
              v-if="current.target_type === 'safety_exam'"
              type="warning"
              :closable="false"
              show-icon
              style="margin-bottom: 12px"
              title="安全月考提示：如需逐题改分，建议前往「考核确认」页面逐题修改；本页处理会按所选方式直接放行并触发结果汇总。"
            />

            <el-form-item>
              <el-button type="primary" :loading="submitting" @click="submitResolve">
                提交并生成最终结果
              </el-button>
              <el-button @click="drawerVisible = false">取消</el-button>
            </el-form-item>
          </el-form>
        </el-card>
      </div>
    </el-drawer>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { Refresh } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { qualityAuditApi, type QualityAudit } from '@/api/qualityAudit'

const list = ref<QualityAudit[]>([])
const loading = ref(false)
const drawerVisible = ref(false)
const current = ref<QualityAudit | null>(null)
const submitting = ref(false)

const form = ref<{
  action: 'approve' | 'modify'
  note: string
  final_score: number | null
  override_comment: string
}>({
  action: 'modify',
  note: '',
  final_score: null,
  override_comment: '',
})

function targetTypeLabel(t: string) {
  return t === 'opreport' ? '运行报告审查' : (t === 'safety_exam' ? '安全月考批改' : t)
}
function statusLabel(s: string) {
  const map: Record<string, string> = {
    passed: '已自动放行', pending_human: '待人工处理', resolving: '处理中', human_resolved: '人工已处理',
  }
  return map[s] ?? s
}
function severityType(s: string) {
  if (s === 'high') return 'danger'
  if (s === 'medium') return 'warning'
  return 'info'
}
function scoreColor(score: number) {
  if (score >= 80) return '#67c23a'
  if (score >= 60) return '#e6a23c'
  return '#f56c6c'
}
function formatTime(t?: string | null) {
  if (!t) return '—'
  return new Date(t).toLocaleString('zh-CN', { hour12: false })
}

async function fetchList() {
  loading.value = true
  try {
    const { data } = await qualityAuditApi.listPending()
    list.value = data.items || []
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '加载待处理任务失败')
  } finally {
    loading.value = false
  }
}

function openDetail(row: QualityAudit) {
  current.value = row
  form.value = { action: 'modify', note: '', final_score: null, override_comment: '' }
  drawerVisible.value = true
}

async function submitResolve() {
  if (!current.value) return
  if (!form.value.note.trim()) {
    ElMessage.warning('请填写处理说明')
    return
  }
  submitting.value = true
  try {
    const { data } = await qualityAuditApi.resolve(current.value.audit_id, {
      action: form.value.action,
      note: form.value.note.trim(),
      final_score: form.value.final_score,
      override_comment: form.value.override_comment.trim() || null,
      modifications: [],
    })
    ElMessage.success('人工处理完成，结果汇总 Agent 已生成最终结果')
    drawerVisible.value = false
    // 展示最终结果摘要
    const fr = data.final_result
    if (fr) {
      ElMessage({
        type: 'success',
        duration: 6000,
        message: `${fr.title || '最终结果'}：${fr.final_conclusion || ''}`,
        showClose: true,
      })
    }
    await fetchList()
  } catch (e: any) {
    ElMessage.error(e?.response?.data?.detail || '人工处理失败，请重试')
  } finally {
    submitting.value = false
  }
}

onMounted(fetchList)
</script>

<style scoped>
.quality-audit-page { max-width: 1200px; }
.card-header { display: flex; align-items: center; justify-content: space-between; }
.overall-comment { margin: 0 0 10px; color: #303133; line-height: 1.7; }
.reason-list { display: flex; flex-wrap: wrap; align-items: center; margin-top: 6px; }
.detail-body { padding: 0 4px 20px; }
</style>