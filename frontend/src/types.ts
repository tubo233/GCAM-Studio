export interface Profile {
  id: string
  name: string
  description?: string
  config_repairs?: number
  base_config?: string
  created_at?: string
  updated_at?: string
  overlay_files?: number
  builds?: number
  runs?: number
  tags?: string[]
  active?: boolean
}

export interface CatalogFile {
  id: string
  path: string
  module: string
  module_label: string
  subdir?: string
  name: string
  title: string
  units?: string
  description?: string
  columns: string[]
  column_types?: string
  rows: number
  size: number
  china_relevant: boolean
  file_type: 'csv' | 'xlsx'
  year_columns?: string[]
  long_format?: boolean
  key_columns?: string[]
}

export interface XmlItem {
  id: string
  kind: 'xml' | 'policy' | 'extra'
  path: string
  name: string
  category: string
  scenario_name?: string
  size: number
}

export interface QueryItem {
  id: string
  title: string
  tag: string
  group: string
  groups: string[]
}

export interface Job {
  id: string
  kind: string
  title: string
  status: string
  progress: number
  logs?: string[]
  result?: any
  error?: string
}

export interface ProvincialCoverageCounts {
  expected: number
  direct: number
  indirect: number
  covered: number
  missing: number
  uncertain: number
}

export interface ProvincialCoverage {
  applicable: boolean
  assessed?: boolean
  review_required?: boolean
  reason?: string | null
  mode?: 'custom' | 'national_uniform'
  mode_label?: string
  strict?: boolean
  blocking?: boolean
  target_year?: number
  start_year_options?: number[]
  start_year_locked?: boolean
  first_tax_year?: number | null
  target_file?: string
  province_count?: number
  counts?: ProvincialCoverageCounts
  confirmed?: string[]
  expected?: string[]
  missing?: string[]
  unknown?: string[]
  years?: number[]
  source?: {
    path?: string
    label?: string
    region_count?: number
    label_hint?: boolean
  } | null
  scope?: {
    market?: string
    provinces?: string[]
    target_year?: number
  }
  warnings?: string[]
  notes?: string[]
  experimental?: boolean
  economic_validation?: boolean
  static_analysis?: boolean
  preview_xml?: string
  preview_filename?: string
  generation_notes?: string[]
  generation_validation?: Record<string, any>
}

/** 运行前检查问题附带的「去修改」目标（后端约定 B2）。 */
export interface PreflightFix {
  label: string
  view: 'scenario' | 'policy' | 'config' | 'xml' | 'csv' | 'parameter'
  params?: Record<string, string | number | null | undefined>
}

export interface PreflightIssue {
  severity: 'error' | 'warning'
  code: string
  message: string
  detail?: string
  file?: string
  certainty?: 'definite' | 'uncertain'
  counts?: ProvincialCoverageCounts
  missing?: string[]
  fixes?: PreflightFix[]
}

/** 后端 B11：一个省的陆上 CO₂ 封存容量（当前有效配置中各有效档位初始 available 合计）。 */
export interface CcsStorageProvince {
  region: string
  market?: string | null
  available: number | null
  unit: string | null
  source_files?: string[]
  reference_available?: number | null
  risk?: 'historical_exhaustion' | 'zero_capacity' | null
}

/** 后端 B11：预检里的封存容量汇总；老记录可能没有。 */
export interface CcsStorage {
  status: 'available' | 'partial' | 'unavailable'
  provinces: CcsStorageProvince[]
}

export interface PreflightReport {
  ok: boolean
  blocking: boolean
  status: 'ok' | 'warning' | 'error'
  provisional?: boolean
  errors: PreflightIssue[]
  warnings: PreflightIssue[]
  issues?: PreflightIssue[]
  ccs_storage?: CcsStorage | null
  error_count?: number
  warning_count?: number
  error_messages?: string[]
  warning_messages?: string[]
  find_path?: boolean
  target_file?: string
  target_market?: string
  policy_consumption?: {
    status: 'not_required' | 'missing' | 'uncertain' | 'consumed'
    target?: string
    evidence?: any[]
    uncertain?: any[]
    invalid?: any[]
  }
  provincial_coverage?: ProvincialCoverage
  source?: {
    kind?: string
    build_id?: string
    stale?: boolean
    provisional?: boolean
    reused_baseline?: boolean
    message?: string
  }
  revision?: string
  cached?: boolean
  checked_at?: string
}

/** 分期不收敛告警（后端 B9）：最近一次明确的单期求解失败。 */
export interface SolverAlert {
  code: string
  severity: string
  dispatch?: number | null
  period?: number | null
  year?: number | null
  iterations?: number | null
  consecutive_failed_periods?: number | null
  message?: string | null
}

export interface RunInfo {
  input_warnings?: string[]
  input_errors?: string[]
  errors?: string[]
  warnings?: string[]
  preflight?: PreflightReport | PreflightFinding[]
  preflight_blockers?: PreflightFinding[]
  results_available?: boolean
  result_note?: string
  result_status?: string
  result_scope?: string
  find_path?: boolean | null
  inputs?: { find_path?: boolean; [key: string]: any }
  stage?: string
  run_id: string
  profile_id: string
  scenario_name?: string
  status?: string
  created_at?: string
  elapsed_sec?: number
  db?: string
  config?: string
  log?: string
  run_dir?: string
  validation_only?: boolean
  stop_year?: number
  calculated_through?: number
  target_status?: string
  target_outcome?: string
  target_error?: string
  error?: string
  /** 公历年，仅 running + solve 阶段有效 */
  current_year?: number | null
  /** 本轮已求解的模型 period 编号（旧后端可能给数字） */
  completed_periods?: number[] | number | null
  /** `period_years[period]` 是该期的公历年 */
  period_years?: number[]
  progress_updated_at?: string | null
  /** 分期不收敛告警（B9）；后端未提供时为 null */
  solver_alert?: SolverAlert | null
  /** 提交时是否勾选「连续两期不收敛时自动停止」（B10）；老记录为 false */
  stop_on_nonconvergence?: boolean
  /** 退出原因（B10）；运行中与老记录为 null */
  exit_reason?: string | null
}

export interface PreflightFinding {
  level: 'blocker' | 'warning' | 'info'
  code: string
  message: string
  hint?: string
  components?: string[]
}

export interface EnvToolCandidate {
  path: string
  home?: string
  version?: string | null
  bits?: number | null
  vendor?: string | null
  sources?: string[]
  selected?: boolean
  usable?: boolean
  status?: string
  message?: string | null
}

export interface EnvVcRuntime {
  status?: 'installed' | 'missing' | 'unknown' | string
  version?: string | null
  message?: string | null
}

export interface EnvGcamInfo {
  root?: string | null
  usable?: boolean
  checks?: {
    exe?: boolean
    baseline_xml?: boolean
    model_interface?: boolean
  }
}

export interface EnvPackagesInfo {
  locked?: number | null
  checked?: boolean
  missing?: number | null
}

export interface EnvDownloadArtifact {
  artifact_id: string
  component: 'gcam' | 'java' | 'r' | string
  version?: string | null
  vendor?: string | null
  available?: boolean
  reason?: string | null
  sources?: string[]
  default_target_dir?: string | null
  archive_bytes?: number | null
  unpacked_bytes_estimate?: number | null
}

export interface EnvDetect {
  java?: EnvToolCandidate[]
  r?: EnvToolCandidate[]
  r_recommended?: string | null
  r_recommendation_source?: string | null
  vc_runtime?: EnvVcRuntime
  gcam?: EnvGcamInfo
  packages?: EnvPackagesInfo
  downloads?: EnvDownloadArtifact[]
}

export interface EnvDownloadProgress {
  component?: string
  phase?: string
  source_id?: string | null
  bytes_received?: number | null
  bytes_total?: number | null
  speed_bps?: number | null
  error_code?: string
}

export interface EnvJob extends Job {
  download?: EnvDownloadProgress
  error_code?: string
}

export interface StorageProfileUsage {
  profile_id: string
  build_count?: number
  run_count?: number
  runs_over_limit?: number
}

export interface StorageInfo {
  used_bytes?: number | null
  runs_bytes?: number | null
  builds_bytes?: number | null
  other_bytes?: number | null
  free_bytes?: number | null
  reclaimable_bytes?: number | null
  profiles?: StorageProfileUsage[]
  max_builds?: number | null
  max_runs_kept?: number | null
  complete?: boolean
  warnings?: string[]
}

export interface StorageCleanupCandidate {
  profile_id: string
  build_id: string
  bytes?: number
}

export interface StorageCleanupPreview {
  dry_run?: boolean
  preview_id: string
  candidates?: StorageCleanupCandidate[]
  estimated_bytes?: number
  warnings?: string[]
}

export interface StorageCleanupResult {
  deleted?: { profile_id: string; build_id: string }[]
  skipped?: any[]
  failed?: { profile_id?: string; build_id?: string; reason?: string }[]
  freed_bytes?: number
  complete?: boolean
  warnings?: string[]
}

export interface ChatKeyInfo {
  source?: 'saved' | 'environment' | 'none' | string
  state?: 'set' | 'unset' | 'unreadable' | string
  last4?: string | null
  message?: string
}

export interface ChatStatus {
  configured?: boolean
  model?: string
  api_key_configured?: boolean
  key?: ChatKeyInfo
}

export interface HealthNetwork {
  bind_host?: string | null
  bind_port?: number | null
  lan_urls?: string[]
  local_ipv4?: string[]
  lan_enabled?: boolean
}

export interface FileInfo {
  kind: string
  path: string
  resolved_path: string
  is_overlay: boolean
  title: string
  units: string
  description: string
  columns: string[]
  column_types: Record<string, string>
  key_columns: string[]
  year_columns: string[]
  long_format: boolean
  rows: number
  size: number
  diff_count: number
}
