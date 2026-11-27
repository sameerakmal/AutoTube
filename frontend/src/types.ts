export type Run = {
  id: string
  topic: string | null
  status: string
  stage: string
  mode: string | null
  updated_at: string
  created_at: string
  managed: boolean
  dispatch_error: { code: string; message: string; retryable: boolean } | null
}

export type Checkpoint = { id: string; timestamp: string; stage: string; status?: string; next: string[]; step: number }
export type RunError = { stage: string; code: string; message: string; retryable: boolean }
type NarrationPart = { narration: string; evidence_ids: string[] }
export type Script = {
  draft: { hook: NarrationPart; scenes: NarrationPart[]; closing: NarrationPart }
  evidence: { source_id: string; excerpt: string; evidence_id: string }[]
  evaluation: {
    passed: boolean
    score: number
    revision_target: string | null
    issues: string[]
    review: { segments: { segment_id: string; reason: string; verdict: string }[]; improvements: string[] }
  } | null
}

export type RunDetail = Run & {
  busy: boolean
  resumable: boolean
  unavailable: string | null
  checkpoints: Checkpoint[]
  retries: Record<string, number>
  errors: RunError[]
  decision: string | null
  notes: string[]
  scripts: Script[]
  sources: { id: string; url: string; title: string; retrieved_at: string }[]
  strategy: (Recommendation & { strategy_id: string; recommendation_index: number }) | null
  videos: Video[]
}

export type Activity = Pick<Run, 'id' | 'topic' | 'status' | 'stage' | 'updated_at'> & {
  kind: 'research' | 'production'
  research_id?: string
}
export type Overview = { generated: number; uploaded: number; pending: number; latest: Activity | null; activity: Activity[] }
export type Settings = {
  database: string
  providers: Record<'groq' | 'gemini' | 'cloudflare', string>
  youtube: {
    connected: boolean
    channel_id: string | null
    reauthorization_required: boolean
    uploads_enabled: boolean
    nonprivate_enabled: boolean
    direct_upload_scopes?: boolean
    analytics_scope?: boolean
  }
  quota: { day: string; used: number; limit: number | null; neurons: number | null; neuron_limit: number }
  channel: { name: string; timezone: string; daily_video_count: number; daily_budget_inr: number;
    approval_mode: string; visibility: string }
}

export type Video = {
  id: string
  research_id: string
  title: string | null
  status: string
  stage: string
  created_at: string
  preview_url: string | null
  thumbnail_url: string | null
  duration: number | null
  publication_status: string | null
  revision: number | null
  youtube_id: string | null
  visibility: string | null
}

export type VideoDetail = Video & {
  review_checkpoints: Checkpoint[]
  busy: boolean
  resumable: boolean
  retries: Record<string, number>
  errors: RunError[]
  checkpoints: Checkpoint[]
  next: string | null
  script: Script
  narration: { engine: string; voice: string; seconds: number; url: string } | null
  visuals: { segment: string; kind: 'still' | 'video'; provider: string; title: string | null; url: string }[]
}
export type Draft = {
  video_id: string
  title: string
  status: string
  revision: number
  updated_at: string
  revision_note: string | null
}
export type Metadata = {
  title: string
  description: string
  hashtags: string[]
  category_id: string
  contains_synthetic_media: boolean | null
  made_for_kids: boolean | null
  visibility: string
  publish_at: string | null
}
export type Publication = {
  status: string
  revision: number
  metadata: Metadata
  description_preview: string
  disclosure: string
  history: { event: string; created_at: string }[]
}
export type Snapshot = {
  id: string
  video_id: string
  collected_at: string
  start_date: string | null
  end_date: string | null
  status: string
  metrics: Record<string, number | null>
  missing_metrics: string[]
  reason: string | null
}
export type Comparison = {
  dimension: string
  metric: string
  groups: Record<string, string[]>
  higher_group: string | null
  lower_group: string | null
  status: string
  reason: string | null
}
export type Analytics = {
  report: {
    source: 'youtube' | 'synthetic'
    reason: string | null
    videos: { snapshot: Snapshot; topic: string | null; eligible: boolean; limitations: string[] }[]
    comparisons: Comparison[]
  }
  history: Snapshot[]
}
export type Recommendation = {
  topic: string
  topic_family: string
  hook: string
  duration_seconds: number
  pacing: string
  visual_style: string
  intent: string
  rationale: string
  confidence: number
  evidence_ids: string[]
  observations: Comparison[]
}
export type Strategy = {
  id: string
  created_at: string
  provider: string
  reason: string | null
  recommendations: Recommendation[]
  evidence: Record<string, Snapshot>
  decision: { recommendation_index: number | null; note: string; decided_at: string } | null
  applied: Run[]
}
