import client from './client'

export interface CriticFinding {
  category: string
  severity: 'high' | 'medium' | 'low' | string
  target: string
  challenge: string
  evidence: string
  suggestion: string
}

export interface CriticItemAssessment {
  item: string
  score: number
  verdict: string
  comment: string
}

export interface CriticOutput {
  critic?: string
  target_type?: string
  target_id?: string
  verdict?: 'pass' | 'reject' | string
  reasonableness_score?: number
  confidence?: number
  overall_comment?: string
  findings?: CriticFinding[]
  item_assessments?: CriticItemAssessment[]
  strengths?: string[]
  decision_reasons?: string[]
  review_failed?: boolean
  gate_status?: string
}

export interface HumanDecision {
  action?: 'approve' | 'modify' | string
  note?: string
  modifications?: Array<Record<string, unknown>>
  final_score?: number | null
  override_comment?: string | null
  reviewer_id?: string
}

export interface FinalResult {
  title?: string
  final_score?: number
  final_conclusion?: string
  critic_verdict_summary?: string
  human_decision_summary?: string
  key_findings?: string[]
  required_actions?: string[]
  risk_level?: string
  release_status?: string
}

export interface QualityAudit {
  audit_id: string
  target_type: 'opreport' | 'safety_exam' | string
  target_id: string
  status: 'passed' | 'pending_human' | 'resolving' | 'human_resolved' | string
  verdict: 'pass' | 'reject' | string
  reasonableness_score: number
  confidence: number
  critic_output?: CriticOutput | null
  human_decision?: HumanDecision | null
  human_handler_id?: string | null
  human_handled_at?: string | null
  final_result?: FinalResult | null
  error_msg?: string | null
  created_at?: string | null
  updated_at?: string | null
  findings_count?: number
  high_findings_count?: number
}

export interface ResolveRequest {
  action: 'approve' | 'modify'
  note: string
  modifications?: Array<Record<string, unknown>>
  final_score?: number | null
  override_comment?: string | null
}

export const qualityAuditApi = {
  listPending: () =>
    client.get<{ items: QualityAudit[]; total: number }>('/audits/pending'),

  getAudit: (auditId: string) =>
    client.get<QualityAudit>(`/audits/${auditId}`),

  resolve: (auditId: string, data: ResolveRequest) =>
    client.post<QualityAudit>(`/audits/${auditId}/resolve`, data),
}