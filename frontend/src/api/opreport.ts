import client from './client'
import type { QualityAudit } from './qualityAudit'

export interface OpReportUploadResponse {
  review_id: string
  status: string
  message: string
}

export interface DimensionScore {
  key: string
  dimension: string
  score: number
  weight: number
  issues: string[]
  suggestions: string[]
}

export interface IssueItem {
  priority: 'high' | 'medium' | 'low'
  dimension: string
  description: string
  location: string
  suggestion: string
}

export interface OpReportSummary {
  highlights: string[]
  core_improvements: string[]
  overall_comment: string
  fit_assessment: string
}

export interface ReviewDetail {
  review_id: string
  status: 'processing' | 'done' | 'failed'
  error_msg?: string
  weighted_score?: number
  dimension_scores?: DimensionScore[]
  issues?: IssueItem[]
  summary?: OpReportSummary
  quality_audit?: QualityAudit | null
}

export interface ReviewListItem {
  review_id: string
  status: string
  created_at: string
  weighted_score?: number
}

export const opreportApi = {
  upload: (file: File) => {
    const form = new FormData()
    form.append('file', file)
    return client.post<OpReportUploadResponse>('/opreport/upload', form, {
      headers: { 'Content-Type': 'multipart/form-data' },
    })
  },

  getReview: (reviewId: string) =>
    client.get<ReviewDetail>(`/opreport/reviews/${reviewId}`),

  listReviews: () =>
    client.get<{ items: ReviewListItem[]; total: number }>('/opreport/reviews'),

  deleteReview: (reviewId: string) =>
    client.delete(`/opreport/reviews/${reviewId}`),
}
