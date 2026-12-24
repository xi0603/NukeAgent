import client from './client'
import type { QualityAudit, FinalResult } from './qualityAudit'

export interface SafetyExamSubmitResponse {
  submission_id: string
  status: string
  message: string
}

export interface PendingReviewItem {
  submission_id: string
  operator_name: string
  exam_title: string
  submitted_at: string
  pre_review: {
    total_score: number
    full_score: number
    needs_review_count: number
  }
  weak_points: Array<{ tag: string; wrong_count: number; total_count?: number; question_nos?: number[]; suggestion?: string }>
  quality_audit?: Pick<QualityAudit, 'audit_id' | 'status' | 'verdict' | 'reasonableness_score' | 'confidence' | 'findings_count' | 'high_findings_count'> | null
}

export interface ReviewDetail {
  submission_id: string
  operator_id: string
  pre_review_summary: {
    total_score: number
    full_score: number
    by_question: Array<{
      question_id: string
      question_no: number
      question_type: string
      full_score: number
      score: number
      content?: string
      operator_answer: string
      correct_answer?: string
      ai_feedback: string
      needs_review: boolean
      point_results?: Array<{
        point_score: number
        point_desc: string
        earned: boolean
        missing?: string
      }>
      quality_feedback?: string[]
      examiner_comment?: string
      final_score?: number
    }>
  }
  weak_points: Array<{ tag: string; wrong_count: number; total_count?: number; question_nos?: number[]; suggestion?: string }>
  weak_points_summary: string
  quality_audit?: QualityAudit | null
  final_result?: FinalResult | null
}

export interface ConfirmRequest {
  action: 'approve' | 'modify'
  modifications: Array<{
    question_id: string
    new_score?: number
    comment?: string
  }>
}

export interface ConfirmResponse {
  submission_id: string
  status: string
  final_score: number
  full_score: number
  score_rate: number
  weak_points: Array<{ tag: string; wrong_count: number; total_count?: number; question_nos?: number[]; suggestion?: string }>
  weak_points_summary: string
  final_result?: FinalResult | null
}

export interface MySubmissionItem {
  submission_id: string
  safety_exam_id: string
  exam_title: string
  status: string
  submitted_at: string
}

export const safetyExamApi = {
  listMySubmissions: () =>
    client.get<{ items: MySubmissionItem[] }>('/safety-exam/my-submissions'),

  submit: (examId: string, file: File) => {
    const form = new FormData()
    form.append('safety_exam_id', examId)
    form.append('file', file)
    return client.post<SafetyExamSubmitResponse>('/safety-exam/submit', form, {
      headers: { 'Content-Type': 'multipart/form-data' },
    })
  },

  getPendingReviews: () =>
    client.get<{ items: PendingReviewItem[]; total: number }>('/safety-exam/pending-reviews'),

  getSubmissionReview: (submissionId: string) =>
    client.get<ReviewDetail>(`/safety-exam/my-submissions/${submissionId}`),

  getSubmissionReviewExaminer: (submissionId: string) =>
    client.get<ReviewDetail>(`/safety-exam/submissions/${submissionId}/review`),

  confirmReview: (submissionId: string, data: ConfirmRequest) =>
    client.post<ConfirmResponse>(`/safety-exam/submissions/${submissionId}/confirm`, data),
}
