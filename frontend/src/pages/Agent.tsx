import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Alert, Drawer, Input, Modal, Select, Spin, message } from 'antd'
import { Link } from 'react-router-dom'
import ReactECharts from 'echarts-for-react'
import { apiGet, apiStream } from '../api'
import { useProfiles } from '../context/ProfileContext'
import { useCapabilities } from '../context/CapabilitiesContext'
import { describeRunStatus, RunLike } from '../utils/runStatus'
import { CorrectionItem, TemplateItem } from '../components/AgentAssetLists'
import HistoryRail, { HistoryRailState } from './agent/HistoryRail'
import CorrectionCard from './agent/CorrectionCard'
import TemplateCard from './agent/TemplateCard'
import CorrectionPreviewModal from './agent/CorrectionPreviewModal'
import TemplatePreviewModal from './agent/TemplatePreviewModal'
import {
  createSessionId, deleteSession, fetchSession, isMissingEndpoint, listSessions,
  renameSession, saveSession, sessionConflictDetail, sessionLimitDetail, titleFromQuestion,
  SessionDetail, SessionSummary,
} from './agent/sessions'
import './agent/Agent.css'

type Basis = 'raw' | 'corrected'
type ReportRequest = { basis: Basis; template_id: string; require_target: boolean }
type ExportFormat = 'xlsx' | 'docx' | 'csv'
type Citation = { label: string; url: string; id?: string }
type TableArtifact = {
  type: 'table'; title: string; columns: string[]; rows: Record<string, unknown>[]; citation?: Citation
  total_rows?: number; total_columns?: number; total?: number; truncated?: boolean
}
type ChartArtifact = { type: 'chart'; title: string; option: any }
type Artifact = TableArtifact | ChartArtifact
type ToolTrace = { name: string; label?: string; args?: Record<string, unknown> }
type Evidence = Record<string, unknown> & {
  id?: string; evidence_id?: string; label?: string; metric_label?: string; title?: string
  metric?: string; section?: string; name?: string; operands?: unknown; formula?: unknown
  operation?: unknown; result?: unknown; formula_result?: unknown; unit?: unknown; operand_unit?: unknown
  filters?: unknown; requested_filters?: unknown; original_value?: unknown; corrected_value?: unknown
  corrections_applied?: unknown; run_id?: string; run_ids?: string[]; run_status?: unknown
  run_name?: string; scenario_name?: string; result_id?: string; result_ids?: string[]
  result_status?: unknown; target_status?: unknown; target_status_source?: unknown; target_met?: unknown
  allowed_uses?: unknown; source_file?: unknown; source_files?: string[]; source_path?: unknown
  result_file?: unknown; source_links?: unknown; evidence_url?: unknown; basis?: Basis
  scope?: unknown; result_scope?: unknown; status?: unknown; error?: unknown; error_code?: unknown
  target_error?: unknown; result_note?: unknown; note?: unknown; ok?: unknown; success?: unknown
  value?: unknown; year?: unknown; years?: unknown
}
type Report = {
  report_id: string; answer: string; artifacts: Artifact[]; evidence: Evidence[]; tools: ToolTrace[]
  template_id?: string; basis?: Basis; require_target?: boolean
}
type ChatMessage = {
  id: string
  role: 'user' | 'assistant'
  content: string
  streaming?: boolean
  request?: ReportRequest
  report?: Report
  error?: string
}

const BASIS_LABELS: Record<Basis, string> = { raw: '模型原始值', corrected: '用校正值替换' }

const EVIDENCE_LABELS: Record<string, string> = {
  id: '来源编号', evidence_id: '来源编号', operands: '操作数', formula: '公式', operation: '计算方式',
  result: '计算结果', formula_result: '计算结果', value: '数值', unit: '单位', operand_unit: '原始单位',
  filters: '筛选条件', section: '查询表', metric: '指标', year: '年份', years: '年份范围',
  original_value: '原始值', corrected_value: '校正值', corrections_applied: '应用校正数',
  run_id: '运行 ID', run_status: '运行状态', result_id: '结果 ID', result_status: '结果状态',
  target_status: '目标状态', target_status_source: '目标判定依据', allowed_uses: '允许用途',
  source_file: '来源文件', source_path: '来源路径', source_files: '来源文件', result_file: '结果文件',
  source_links: '来源链接', evidence_url: '来源接口',
  basis: '数据口径', status: '来源状态', scope: '来源范围', result_scope: '结果范围',
  target_error: '目标搜索错误', result_note: '诊断说明', error: '错误信息', error_code: '错误码', note: '说明',
}

/** §10.1：多序列图表的固定分类色顺序 */
const CHART_COLORS = ['#257DE0', '#F47230', '#00B894', '#F2A600', '#EE7FAC', '#008A17', '#6A4CE2', '#EC4647']
/** 表格超过这个行数就限高滚动（§8.3） */
const TABLE_SCROLL_ROWS = 12

/** 展示层统一用词：界面上不出现「证据」，后端/模型文本里的旧用词显示为「来源」（只替换这一个词）。 */
function cleanText(value: unknown): string {
  return String(value ?? '').split('证据').join('来源')
}

function statusLabel(field: string, value: unknown): string {
  const raw = String(value ?? '').trim()
  if (!raw) return '未提供'
  const key = raw.toLowerCase()
  const labels: Record<string, string> = {
    success: '成功', failed: '失败', error: '失败', cancelled: '已取消', available: '可用',
    unavailable: '不可用', unknown: '历史未知', unconfirmed: '未确认', diagnostic: '仅供诊断',
    confirmed: '已确认', target_confirmed: '目标已确认', target_met: '目标已确认',
    target_satisfied: '目标已确认', target_validated: '目标已确认', target_achieved: '目标已确认',
    achieved: '目标已确认', not_achieved: '目标未达成', unmet: '目标未达成',
    baseline: '基准情景（无目标）', scenario_analysis: '情景分析',
    validation_only: '仅快速验证', no_data: '无数据', blocked: '已拦截', unsupported: '不支持',
    no_target: '无目标', not_requested: '无目标', not_applicable: '无目标', not_required: '无目标',
  }
  if (field === 'target_status') {
    if (['1', 'confirmed', 'target_confirmed', 'achieved', 'target_met', 'target_achieved'].includes(key)) return `目标已确认（${raw}）`
    if (['0', 'not_achieved', 'unmet'].includes(key)) return `目标未达成（${raw}）`
    if (key === 'failed') return `目标搜索失败（${raw}）`
    if (['no_target', 'not_requested', 'not_applicable', 'not_required'].includes(key)) return `无目标（${raw}）`
    if (key === 'unknown') return `目标未知（历史记录 · ${raw}）`
    if (['success', 'complete', 'completed', 'unconfirmed'].includes(key)) return `目标未确认（${raw}）`
  }
  return labels[key] ? `${labels[key]}（${raw}）` : raw
}

function evidenceIdOf(entry: Evidence): string {
  return String(entry.id ?? entry.evidence_id ?? '')
}

function evidenceLabel(entry: Evidence): string {
  return cleanText(entry.label ?? entry.metric_label ?? entry.title ?? entry.metric ?? entry.section ?? entry.name ?? '记录值')
}

function formatDetail(field: string, value: unknown): string | null {
  if (value == null || value === '') return null
  if (Array.isArray(value)) {
    if (field === 'operands') {
      const parts = value.map((item) => {
        if (item && typeof item === 'object') {
          const op = item as Record<string, unknown>
          const label = String(op.label ?? op.name ?? op.metric ?? op.section ?? '').trim()
          const amount = op.value ?? op.original_value
          const unit = String(op.unit ?? '')
          const rendered = amount != null ? `${String(amount)}${unit ? ` ${unit}` : ''}` : ''
          return [label, rendered].filter(Boolean).join(' = ')
        }
        return String(item)
      }).filter(Boolean)
      return parts.length ? parts.join(' · ') : null
    }
    return value.map((item) => (item && typeof item === 'object' ? JSON.stringify(item) : String(item))).join('、')
  }
  if (typeof value === 'object') {
    const parts = Object.entries(value as Record<string, unknown>)
      .filter(([, item]) => item != null && item !== '')
      .map(([key, item]) => `${key}=${Array.isArray(item) ? item.join(',') : String(item)}`)
    return parts.length ? parts.join(' · ') : null
  }
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (field === 'scope' || field === 'status' || field.endsWith('_status')) return statusLabel(field, value)
  if (value === 'raw' || value === 'corrected') {
    return field === 'basis' ? BASIS_LABELS[value as Basis] : String(value)
  }
  return cleanText(value)
}

function formatCell(value: unknown): string {
  if (value == null) return ''
  if (typeof value === 'object') return cleanText(JSON.stringify(value))
  return cleanText(value)
}

/** 与 analyzeReportEvidence 一致的“仅供诊断”判定，用于编号配色和右栏用途。 */
function isDiagnosticEvidence(entry: Evidence): boolean {
  const scope = String(entry.scope ?? entry.result_scope ?? '').toLowerCase()
  const target = String(entry.target_status ?? '').toLowerCase()
  const runStatus = String(entry.run_status ?? '').toLowerCase()
  return (
    scope === 'diagnostic' ||
    ['0', 'not_achieved', 'unmet', 'failed'].includes(target) ||
    runStatus === 'failed' ||
    Boolean(entry.target_error) ||
    Boolean(entry.result_note)
  )
}

function runLikeFromEvidence(entry: Evidence): RunLike {
  const scope = String(entry.scope ?? entry.result_scope ?? '')
  const runStatus = String(entry.run_status ?? '')
  return {
    status: runStatus,
    results_available: Boolean(runStatus),
    result_scope: scope,
    result_status: String(entry.result_status ?? ''),
    target_status: String(entry.target_status ?? ''),
    target_outcome: String(entry.target_outcome ?? ''),
    target_error: entry.target_error ? String(entry.target_error) : undefined,
    validation_only: scope.toLowerCase() === 'validation_only',
    find_path: typeof entry.find_path === 'boolean' ? entry.find_path : undefined,
  }
}

function isSummaryEvidence(entry: Evidence): boolean {
  return !['formula', 'operands', 'source_file', 'run_id', 'result_id']
    .some((field) => entry[field] != null && entry[field] !== '')
}

function goalStatus(value: unknown): { label: string; tone: 'ok' | 'warn' | 'err' | 'muted' } {
  const key = String(value ?? '').trim().toLowerCase()
  if (['1', 'confirmed', 'target_confirmed', 'achieved', 'target_met', 'target_satisfied', 'target_validated', 'target_achieved'].includes(key)) {
    return { label: '确认达标', tone: 'ok' }
  }
  if (['0', 'not_achieved', 'unmet'].includes(key)) return { label: '未达标 · 仅供诊断', tone: 'warn' }
  if (key === 'failed') return { label: '目标搜索失败', tone: 'err' }
  if (['no_target', 'not_requested', 'not_applicable', 'not_required'].includes(key)) return { label: '无目标', tone: 'muted' }
  return { label: cleanText(statusLabel('target_status', value)), tone: 'muted' }
}

function analyzeReportEvidence(evidence: Evidence[], requireTarget: boolean) {
  const blockedStatuses = new Set(['failure', 'failed', 'error', 'no_data', 'unavailable', 'unsupported', 'blocked'])
  const hasNumericEvidence = evidence.some((entry) => {
    const status = String(entry.status ?? '').toLowerCase()
    const scope = String(entry.scope ?? entry.result_scope ?? '').toLowerCase()
    if (entry.ok === false || entry.success === false || entry.error || blockedStatuses.has(status) || scope === 'unavailable' || scope === 'none') {
      return false
    }
    if (requireTarget) {
      const targetMet = entry.target_met === true || ['target_met', 'target_satisfied', 'target_validated', 'target_achieved'].includes(scope)
      if (!targetMet) return false
    }
    return typeof entry.value === 'number' && Number.isFinite(entry.value)
  })
  const diagnosticNotes = new Set<string>()
  let hasDiagnosticFailure = false
  let blockedByTarget = false
  const noDataReasons = new Set<string>()
  evidence.forEach((entry) => {
    const scope = String(entry.scope ?? entry.result_scope ?? '').toLowerCase()
    const target = String(entry.target_status ?? '').toLowerCase()
    const runStatus = String(entry.run_status ?? '').toLowerCase()
    const errorCode = String(entry.error_code ?? '').toLowerCase()
    if (
      scope === 'diagnostic' ||
      ['0', 'not_achieved', 'unmet', 'failed'].includes(target) ||
      runStatus === 'failed' ||
      Boolean(entry.target_error) ||
      Boolean(entry.result_note)
    ) {
      hasDiagnosticFailure = true
    }
    if (typeof entry.result_note === 'string' && entry.result_note.trim()) diagnosticNotes.add(cleanText(entry.result_note.trim()))
    if (typeof entry.target_error === 'string' && entry.target_error.trim()) diagnosticNotes.add(cleanText(entry.target_error.trim()))
    if (errorCode === 'target_required') blockedByTarget = true
    if (typeof entry.error === 'string' && entry.error.trim()) noDataReasons.add(cleanText(entry.error.trim()))
  })
  return {
    hasNumericEvidence,
    hasDiagnosticFailure,
    diagnosticNotes: Array.from(diagnosticNotes),
    blockedByTarget,
    noDataReasons: Array.from(noDataReasons),
  }
}

const SUGGESTIONS = [
  'gcam-china 模块里有哪些输入数据文件？',
  '帮我看看最近的模型运行结果有哪些',
  '能源相关的输出查询有哪些？',
  '对比一下两次运行的结果差异',
]

let seq = 0
const nextId = () => `m${Date.now()}-${seq++}`

/** 历史栏第二行的灰字：最后一条消息的前 40 字。 */
function previewText(list: ChatMessage[]): string {
  for (let index = list.length - 1; index >= 0; index -= 1) {
    const content = String(list[index].content || '').replace(/\s+/g, ' ').trim()
    if (content) return cleanText(content).slice(0, 40)
  }
  return ''
}

/** 后端存的是不透明 JSON，读回来时只认这里用到的字段。 */
function normalizeMessages(raw: unknown): ChatMessage[] {
  const list = Array.isArray(raw) ? raw : []
  return list.map((item: any, index) => ({
    id: typeof item?.id === 'string' && item.id ? item.id : `srv-${index}`,
    role: item?.role === 'user' ? 'user' : 'assistant',
    content: typeof item?.content === 'string' ? item.content : '',
    request: item?.request && typeof item.request === 'object' ? item.request as ReportRequest : undefined,
    report: item?.report && typeof item.report === 'object' ? item.report as Report : undefined,
    error: typeof item?.error === 'string' && item.error ? item.error : undefined,
  }))
}

function IconLock() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect x="3" y="11" width="18" height="11" rx="2" /><path d="M7 11V7a5 5 0 0 1 10 0v4" />
    </svg>
  )
}

function IconSparkle() {
  return (
    <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M12 3l1.9 4.6L18.5 9.5l-4.6 1.9L12 16l-1.9-4.6L5.5 9.5l4.6-1.9z" />
      <path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z" />
    </svg>
  )
}

function IconSend() {
  return (
    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="m22 2-7 20-4-9-9-4Z" /><path d="M22 2 11 13" />
    </svg>
  )
}

function IconCheck() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M20 6 9 17l-5-5" />
    </svg>
  )
}

function IconChevron() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="m6 9 6 6 6-6" />
    </svg>
  )
}

async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    try {
      const area = document.createElement('textarea')
      area.value = text
      area.style.position = 'fixed'
      area.style.opacity = '0'
      document.body.appendChild(area)
      area.select()
      const ok = document.execCommand('copy')
      document.body.removeChild(area)
      return ok
    } catch {
      return false
    }
  }
}

export default function Chat() {
  const { activeId } = useProfiles()
  return <ChatSession key={activeId || 'base'} activeId={activeId} />
}

function ChatSession({ activeId }: { activeId: string }) {
  const { canConfigureAgent } = useCapabilities()
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [input, setInput] = useState('')
  const [basis, setBasis] = useState<Basis>('raw')
  const [templateId, setTemplateId] = useState('')
  const [requireTarget, setRequireTarget] = useState(false)
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const [chatStatus, setChatStatus] = useState<{ configured: boolean; model: string } | null>(null)
  const [loadError, setLoadError] = useState(false)

  // 历史对话
  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [railState, setRailState] = useState<HistoryRailState>('loading')
  const [sessionId, setSessionId] = useState('')
  const [sessionTitle, setSessionTitle] = useState('')
  const [previews, setPreviews] = useState<Record<string, string>>({})
  const [historyOpen, setHistoryOpen] = useState(false)

  // 资料库（校正数据 / 报告模板）
  const [corrections, setCorrections] = useState<CorrectionItem[]>([])
  const [templates, setTemplates] = useState<TemplateItem[]>([])
  const [assetsError, setAssetsError] = useState(false)
  const [assetBusy, setAssetBusy] = useState(false)
  const [correctionPreview, setCorrectionPreview] = useState<CorrectionItem | null>(null)
  const [templatePreview, setTemplatePreview] = useState<TemplateItem | null>(null)
  const [logModal, setLogModal] = useState(false)
  const [corrLog, setCorrLog] = useState('')

  // 数据来源
  const [selected, setSelected] = useState<{ reportId: string; evidenceId: string } | null>(null)
  const [detailCache, setDetailCache] = useState<Record<string, Evidence>>({})
  const [detailLoadingKey, setDetailLoadingKey] = useState('')
  const [toolsOpen, setToolsOpen] = useState<Record<string, boolean>>({})
  const [artifactView, setArtifactView] = useState<Record<string, 'table' | 'chart'>>({})

  const abortRef = useRef<AbortController | null>(null)
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const detailRequested = useRef<Set<string>>(new Set())
  const railStateRef = useRef<HistoryRailState>('loading')
  const mountedRef = useRef(true)
  /** 切换对话时递增：防止上一轮的收尾把消息写进新对话。 */
  const epochRef = useRef(0)
  /** 当前对话在服务端的版本时间（`updated_at`），发给后端做并发校验。 */
  const sessionBaseRef = useRef<{ id: string; updatedAt: string }>({ id: '', updatedAt: '' })

  const updateRailState = (next: HistoryRailState) => {
    railStateRef.current = next
    setRailState(next)
  }

  /** 记住服务端版本时间；空字符串表示“这个对话还没存过”。 */
  const setSessionBase = (id: string, updatedAt?: string) => {
    sessionBaseRef.current = { id, updatedAt: updatedAt || '' }
  }

  const loadAssets = async () => {
    try {
      const [c, t] = await Promise.all([
        apiGet<{ items: CorrectionItem[] }>('/api/agent/corrections'),
        apiGet<{ items: TemplateItem[] }>('/api/agent/templates'),
      ])
      setAssetsError(false)
      setCorrections(c.items || [])
      setTemplates(t.items || [])
      setTemplateId((id) => (t.items?.some((item) => item.id === id) ? id : ''))
    } catch {
      /* 资料库是可选的；读取失败不影响继续提问 */
      setAssetsError(true)
    }
  }

  const loadStatus = async () => {
    const status = await apiGet<{ configured: boolean; model: string }>('/api/chat/status')
    setChatStatus(status)
    setLoadError(false)
  }

  useEffect(() => {
    mountedRef.current = true
    loadStatus().catch(() => setLoadError(true))
    loadAssets()
    return () => {
      mountedRef.current = false
      abortRef.current?.abort()
    }
  }, [])

  // 打开页面时载入历史对话，并自动打开最近一次
  useEffect(() => {
    ;(async () => {
      try {
        const items = await listSessions()
        if (!mountedRef.current) return
        setSessions(items)
        updateRailState('ok')
        if (items.length) await openSession(items[0].id)
      } catch (err) {
        if (!mountedRef.current) return
        updateRailState(isMissingEndpoint(err) ? 'missing' : 'error')
      }
    })()
  }, [])

  useEffect(() => {
    const el = scrollRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [messages, status])

  const latestReport = useMemo(() => {
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      if (messages[index].report) return messages[index].report as Report
    }
    return null
  }, [messages])

  useEffect(() => {
    if (!latestReport) return
    const first = latestReport.evidence?.[0]
    setSelected((prev) => {
      if (prev?.reportId === latestReport.report_id) return prev
      return first ? { reportId: latestReport.report_id, evidenceId: evidenceIdOf(first) } : null
    })
  }, [latestReport])

  const selectedReport = useMemo(() => {
    if (!selected) return null
    const msg = messages.find((m) => m.report && m.report.report_id === selected.reportId)
    return msg?.report ?? null
  }, [messages, selected])

  const selectedSummary = useMemo(() => {
    if (!selected || !selectedReport) return null
    return selectedReport.evidence.find((entry) => evidenceIdOf(entry) === selected.evidenceId) ?? null
  }, [selected, selectedReport])

  const selectedKey = selected ? `${selected.reportId}:${selected.evidenceId}` : ''
  const selectedEntry = selectedKey && detailCache[selectedKey] ? detailCache[selectedKey] : selectedSummary

  useEffect(() => {
    if (!selected || !selectedReport || !selectedSummary) return
    if (!selectedReport.report_id || !selected.evidenceId) return
    if (!isSummaryEvidence(selectedSummary)) return
    const key = `${selectedReport.report_id}:${selected.evidenceId}`
    if (detailCache[key] || detailRequested.current.has(key)) return
    detailRequested.current.add(key)
    setDetailLoadingKey(key)
    apiGet<Evidence>(`/api/agent/reports/${selectedReport.report_id}/evidence/${encodeURIComponent(selected.evidenceId)}`)
      .then((record) => {
        if (record && typeof record === 'object') setDetailCache((prev) => ({ ...prev, [key]: record }))
      })
      .catch(() => {
        /* 取不到明细时保留摘要 */
      })
      .finally(() => setDetailLoadingKey((current) => (current === key ? '' : current)))
  }, [selected, selectedReport, selectedSummary, detailCache])

  const updateAssistant = (id: string, patch: Partial<ChatMessage>) => {
    setMessages((prev) => prev.map((m) => (m.id === id ? { ...m, ...patch } : m)))
  }

  const stop = () => {
    abortRef.current?.abort()
    setStatus('')
  }

  /** 保存整份对话；只在消息都结束后调用（streaming 标记不落盘）。 */
  const persistTurn = (id: string, title: string, list: ChatMessage[]) => {
    if (railStateRef.current === 'missing') return
    const payload = list
      .filter((item) => !item.streaming)
      .map((item) => {
        const { streaming, ...rest } = item
        return rest
      })
    const base = sessionBaseRef.current.id === id ? sessionBaseRef.current.updatedAt : ''
    saveSession(id, title, payload, base)
      .then((saved: SessionSummary | null) => {
        if (!mountedRef.current) return
        if (saved?.updated_at) setSessionBase(id, saved.updated_at)
        else void syncSessionBase(id)
        const preview = previewText(list)
        setSessions((prev) => {
          const existing = prev.find((item) => item.id === id)
          const next: SessionSummary = {
            id,
            title,
            created_at: saved?.created_at || existing?.created_at,
            updated_at: saved?.updated_at || new Date().toISOString(),
            message_count: payload.length,
          }
          return [next, ...prev.filter((item) => item.id !== id)]
        })
        setPreviews((prev) => ({ ...prev, [id]: preview }))
      })
      .catch((err) => {
        if (!mountedRef.current) return
        const conflict = sessionConflictDetail(err)
        if (conflict) {
          message.warning(conflict)
          void reloadAfterConflict(id)
          return
        }
        const limit = sessionLimitDetail(err)
        if (limit) {
          message.warning(limit)
          return
        }
        if (isMissingEndpoint(err)) {
          updateRailState('missing')
          return
        }
        message.warning('本轮对话未能保存到历史记录。')
      })
  }

  /** 只同步服务端版本时间（重命名会改 `updated_at`），不动本地消息。 */
  const syncSessionBase = async (id: string) => {
    try {
      const detail = await fetchSession(id)
      if (!mountedRef.current) return
      if (sessionBaseRef.current.id !== id) return
      setSessionBase(id, detail.updated_at)
    } catch {
      /* 取不到版本时下一次保存不带 base_updated_at，按旧行为整份覆盖 */
    }
  }

  /**
   * 409 `session_conflict`：这份对话已被同事改过。
   * 用服务端的副本替换本地消息（刚完成的一轮可能丢失，这是接受的），并刷新历史列表。
   */
  const reloadAfterConflict = async (id: string) => {
    try {
      const detail = await fetchSession(id)
      if (!mountedRef.current) return
      // 新一轮问答已经开始了：不要用旧副本盖掉它
      if (abortRef.current) return
      const restored = normalizeMessages(detail.messages)
      setSessionId(detail.id)
      setSessionTitle(detail.title || '')
      setMessages(restored)
      setSelected(null)
      setDetailCache({})
      detailRequested.current = new Set()
      setPreviews((prev) => ({ ...prev, [detail.id]: previewText(restored) }))
      setSessionBase(detail.id, detail.updated_at)
    } catch {
      /* 取不到服务端副本时保留本地内容，下次保存会继续提示冲突 */
    }
    try {
      const items = await listSessions()
      if (!mountedRef.current) return
      setSessions(items)
      updateRailState('ok')
    } catch (err) {
      if (!mountedRef.current) return
      updateRailState(isMissingEndpoint(err) ? 'missing' : 'error')
    }
  }

  /** 切换/新建对话前停掉正在流的回答。 */
  const abortStream = () => {
    abortRef.current?.abort()
    setStatus('')
  }

  const openSession = async (id: string) => {
    abortStream()
    epochRef.current += 1
    try {
      const detail: SessionDetail = await fetchSession(id)
      if (!mountedRef.current) return
      const restored = normalizeMessages(detail.messages)
      setSessionId(detail.id)
      setSessionTitle(detail.title || '')
      setSessionBase(detail.id, detail.updated_at)
      setMessages(restored)
      setSelected(null)
      setDetailCache({})
      detailRequested.current = new Set()
      setPreviews((prev) => ({ ...prev, [detail.id]: previewText(restored) }))
    } catch (err) {
      if (!mountedRef.current) return
      if (isMissingEndpoint(err)) updateRailState('missing')
      else message.error('打开历史对话失败，请稍后重试。')
    }
  }

  const startNewSession = () => {
    abortStream()
    epochRef.current += 1
    setSessionId('')
    setSessionTitle('')
    setSessionBase('', '')
    setMessages([])
    setSelected(null)
    setHistoryOpen(false)
  }

  const handleRename = async (id: string, title: string) => {
    try {
      const saved = await renameSession(id, title)
      setSessions((prev) => prev.map((item) => (item.id === id ? { ...item, title } : item)))
      if (id === sessionId) {
        setSessionTitle(title)
        // 重命名也会改服务端的 updated_at，同步一下免得上一次保存被判成冲突
        if (saved?.updated_at) setSessionBase(id, saved.updated_at)
        else void syncSessionBase(id)
      }
      message.success('已重命名')
    } catch (err) {
      if (isMissingEndpoint(err)) updateRailState('missing')
      else message.error('重命名失败，请稍后重试。')
    }
  }

  const handleDelete = (id: string) => {
    Modal.confirm({
      title: '删除这个对话？',
      content: '删除后无法恢复。报告本体已经单独存盘，不受影响。',
      okText: '删除',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: async () => {
        try {
          await deleteSession(id)
          setSessions((prev) => prev.filter((item) => item.id !== id))
          setPreviews((prev) => {
            const next = { ...prev }
            delete next[id]
            return next
          })
          if (id === sessionId) startNewSession()
          message.success('对话已删除')
        } catch (err) {
          if (isMissingEndpoint(err)) updateRailState('missing')
          else message.error('删除失败，请稍后重试。')
        }
      },
    })
  }

  const send = async (text?: string) => {
    const question = (text ?? input).trim()
    if (!question || busy || abortRef.current) return
    if (!chatStatus?.configured) {
      message.warning(
        canConfigureAgent
          ? '请先在「环境设置」的 AI 智能体部分填写接口地址、模型和 API Key。'
          : 'AI 服务由主机管理员在主机上配置，尚未启用。',
      )
      return
    }
    const userMsg: ChatMessage = { id: nextId(), role: 'user', content: question }
    const assistantId = nextId()
    const request: ReportRequest = { basis, template_id: templateId, require_target: requireTarget }
    let assistant: ChatMessage = { id: assistantId, role: 'assistant', content: '', streaming: true, request }
    const history = messages
      .filter((m) => m.content && (m.role === 'user' || m.report))
      .map((m) => ({ role: m.role, content: m.content }))
    const base = messages
    const sid = sessionId || createSessionId()
    const title = sessionTitle || titleFromQuestion(question) || '新对话'
    const epoch = epochRef.current
    if (!sessionId) {
      setSessionId(sid)
      setSessionTitle(title)
      setSessionBase(sid, '')
    }
    const patchAssistant = (patch: Partial<ChatMessage>) => {
      assistant = { ...assistant, ...patch }
      updateAssistant(assistantId, patch)
    }
    setMessages((prev) => [...prev, userMsg, assistant])
    setInput('')
    setBusy(true)
    setStatus('正在分析')
    const controller = new AbortController()
    abortRef.current = controller

    let acc = ''
    let finished = false
    try {
      await apiStream(
        '/api/chat',
        { question, history, profile_id: activeId || '', ...request },
        (evt) => {
          if (finished) return
          const data = evt.data || {}
          if (evt.event === 'status') {
            setStatus(data.message || '正在分析')
          } else if (evt.event === 'delta') {
            acc += data.text || ''
            patchAssistant({ content: acc })
          } else if (evt.event === 'error') {
            finished = true
            patchAssistant({ error: cleanText(data.message || '发生错误'), streaming: false })
            setStatus('')
          } else if (evt.event === 'done') {
            finished = true
            const report: Report = {
              report_id: typeof data.report_id === 'string' ? data.report_id : '',
              answer: typeof data.answer === 'string' ? data.answer : '',
              artifacts: Array.isArray(data.artifacts) ? data.artifacts : [],
              evidence: Array.isArray(data.evidence) ? data.evidence : [],
              tools: Array.isArray(data.tools) ? data.tools : [],
              template_id: typeof data.template_id === 'string' ? data.template_id : undefined,
              basis: data.basis === 'raw' || data.basis === 'corrected' ? data.basis : undefined,
              require_target: typeof data.require_target === 'boolean' ? data.require_target : undefined,
            }
            patchAssistant({ content: report.answer, report, streaming: false })
            setStatus('')
          }
        },
        controller.signal,
      )
      if (!finished) throw new Error('连接提前结束，请重试。')
    } catch (err: any) {
      if (err?.name !== 'AbortError') {
        patchAssistant({ error: cleanText(err?.message || '连接失败'), streaming: false })
      } else {
        patchAssistant({ content: acc, error: '已停止生成，报告未完成。', streaming: false })
      }
      setStatus('')
    } finally {
      abortRef.current = null
      setBusy(false)
      if (epoch === epochRef.current) {
        assistant = { ...assistant, streaming: false }
        updateAssistant(assistantId, { streaming: false })
        persistTurn(sid, title, [...base, userMsg, assistant])
      }
    }
  }

  const toggleCorrection = async (id: string, enabled: boolean) => {
    setAssetBusy(true)
    try {
      const res = await fetch(`/api/agent/corrections/${id}/toggle`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
      })
      if (!res.ok) throw new Error('操作失败')
      await loadAssets()
      message.success(enabled ? '已启用该校正集' : '已停用该校正集')
    } catch {
      message.error('操作失败')
    } finally {
      setAssetBusy(false)
    }
  }

  const deleteCorrection = (item: CorrectionItem) => {
    Modal.confirm({
      title: `删除校正集「${cleanText(item.name)}」？`,
      content: '删除后需要重新上传才能再次使用。',
      okText: '删除',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: async () => {
        setAssetBusy(true)
        try {
          const res = await fetch(`/api/agent/corrections/${item.id}`, { method: 'DELETE' })
          if (!res.ok) throw new Error('删除失败')
          await loadAssets()
          message.success('校正集已删除')
        } catch (err: any) {
          message.error(err?.message || '删除失败')
        } finally {
          setAssetBusy(false)
        }
      },
    })
  }

  const deleteTemplateAsset = (item: TemplateItem) => {
    Modal.confirm({
      title: `删除报告模板「${cleanText(item.name)}」？`,
      content: '删除后，「报告格式」会回到默认格式。',
      okText: '删除',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: async () => {
        setAssetBusy(true)
        try {
          const res = await fetch(`/api/agent/templates/${item.id}`, { method: 'DELETE' })
          if (!res.ok) throw new Error('删除失败')
          await loadAssets()
          message.success('模板已删除')
        } catch (err: any) {
          message.error(err?.message || '删除失败')
        } finally {
          setAssetBusy(false)
        }
      },
    })
  }

  const openCorrLog = async () => {
    try {
      const data = await apiGet<{ exists: boolean; text: string }>('/api/agent/corrections/log')
      setCorrLog(cleanText(data.text) || '暂无校正记录。')
      setLogModal(true)
    } catch {
      message.error('读取校正记录失败')
    }
  }

  const exportMessage = async (m: ChatMessage, format: ExportFormat) => {
    if (!m.report?.report_id) return
    try {
      const res = await fetch('/api/agent/export', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          report_id: m.report.report_id,
          format,
          template_id: m.report.template_id ?? m.request?.template_id ?? '',
        }),
      })
      if (!res.ok) {
        let detail = '导出失败'
        try {
          const json = await res.json()
          if (json?.detail) detail = json.detail
        } catch { /* ignore */ }
        throw new Error(detail)
      }
      const blob = await res.blob()
      const disposition = res.headers.get('Content-Disposition') || ''
      const match = /filename="?([^";]+)"?/.exec(disposition)
      const filename = match ? match[1] : `AI智能体输出.${format === 'csv' ? 'zip' : format}`
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = filename
      document.body.appendChild(link)
      link.click()
      document.body.removeChild(link)
      URL.revokeObjectURL(url)
      message.success(`已导出：${filename}`)
    } catch (err: any) {
      message.error(err?.message || '导出失败')
    }
  }

  const templateName = (id: string): string => {
    if (!id) return '默认格式'
    return templates.find((item) => item.id === id)?.name || id
  }

  const renderAnswerText = (report: Report, text: string, messageId: string) => {
    const regex = /\[E\d{2,}\]|\bE\d{2,}\b/g
    const nodes: React.ReactNode[] = []
    let last = 0
    let index = 0
    for (const match of text.matchAll(regex)) {
      const token = match[0]
      const id = token.replace(/[\[\]]/g, '')
      const entry = report.evidence.find((item) => evidenceIdOf(item) === id)
      if (!entry) continue
      const start = match.index ?? 0
      if (start > last) nodes.push(text.slice(last, start))
      const on = selected?.reportId === report.report_id && selected?.evidenceId === id
      const diagnostic = isDiagnosticEvidence(entry)
      nodes.push(
        <button
          key={`${messageId}-${id}-${index}`}
          type="button"
          className={`gs-agent-ev${diagnostic ? ' is-diag' : ''}${on ? ' is-on' : ''}`}
          aria-pressed={on}
          onClick={() => setSelected({ reportId: report.report_id, evidenceId: id })}
        >
          {id}
        </button>,
      )
      index += 1
      last = start + token.length
    }
    if (!nodes.length) return text
    if (last < text.length) nodes.push(text.slice(last))
    return nodes
  }

  const renderArtifacts = (m: ChatMessage, report: Report) => {
    const groups: { title: string; table?: TableArtifact; chart?: ChartArtifact }[] = []
    const used = new Set<number>()
    report.artifacts.forEach((artifact, index) => {
      if (used.has(index)) return
      if (artifact.type === 'table') {
        const chartIndex = report.artifacts.findIndex((other, otherIndex) => (
          otherIndex !== index && !used.has(otherIndex) && other.type === 'chart' && other.title === artifact.title
        ))
        if (chartIndex >= 0) {
          used.add(index)
          used.add(chartIndex)
          groups.push({
            title: artifact.title,
            table: artifact,
            chart: report.artifacts[chartIndex] as ChartArtifact,
          })
        } else {
          used.add(index)
          groups.push({ title: artifact.title, table: artifact })
        }
      } else {
        const tableIndex = report.artifacts.findIndex((other, otherIndex) => (
          otherIndex !== index && !used.has(otherIndex) && other.type === 'table' && other.title === artifact.title
        ))
        if (tableIndex >= 0) {
          used.add(index)
          used.add(tableIndex)
          groups.push({
            title: artifact.title,
            table: report.artifacts[tableIndex] as TableArtifact,
            chart: artifact,
          })
        } else {
          used.add(index)
          groups.push({ title: artifact.title, chart: artifact })
        }
      }
    })

    return groups.map((group, groupIndex) => {
      const rawTitle = String(group.title || '')
      const key = `${m.id}:${rawTitle}`
      const both = Boolean(group.table && group.chart)
      const view = both ? (artifactView[key] ?? 'table') : group.table ? 'table' : 'chart'
      const title = cleanText(rawTitle.replace(/（前 \d+ 行(?: \/ 共 \d+ 行)?）/, ''))
      const tableRows = group.table?.rows || []
      const tableColumns = group.table?.columns || []
      const citation = group.table?.citation
      return (
        <div key={`${key}-${groupIndex}`} className="gs-agent__artifact">
          <div className="gs-agent__artifact-head">
            <span className="gs-agent__artifact-title">{title}</span>
            <span className="gs-agent__artifact-modes">
              {both ? (
                <>
                  <button
                    type="button"
                    className={`gs-agent__artifact-mode${view === 'table' ? ' is-on' : ''}`}
                    aria-pressed={view === 'table'}
                    onClick={() => setArtifactView((prev) => ({ ...prev, [key]: 'table' }))}
                  >
                    表格
                  </button>
                  <span className="gs-agent__artifact-sep">·</span>
                  <button
                    type="button"
                    className={`gs-agent__artifact-mode${view === 'chart' ? ' is-on' : ''}`}
                    aria-pressed={view === 'chart'}
                    onClick={() => setArtifactView((prev) => ({ ...prev, [key]: 'chart' }))}
                  >
                    图表
                  </button>
                </>
              ) : (
                <span>{group.table ? '表格' : '图表'}</span>
              )}
            </span>
          </div>
          {view === 'table' && group.table ? (
            tableRows.length ? (
              <>
                <div className={`gsagt-tblwrap${tableRows.length > TABLE_SCROLL_ROWS ? ' is-scroll' : ''}`}>
                  <div className="gs-agent__tblscroll">
                    <table className="gs-tbl">
                      <thead>
                        <tr>
                          {tableColumns.map((column, columnIndex) => (
                            <th key={`${column}-${columnIndex}`} scope="col">{column}</th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {tableRows.map((row, rowIndex) => (
                          <tr key={rowIndex}>
                            {tableColumns.map((column, columnIndex) => {
                              const goal = column === '目标状态' || column.toLowerCase() === 'target_status'
                              const value = row[column]
                              return (
                                <td key={`${column}-${columnIndex}`} style={columnIndex === 0 ? { fontWeight: 500 } : undefined}>
                                  {goal ? (
                                    <span className={`gs-agent__goal${goalStatus(value).tone === 'ok' ? '' : ` is-${goalStatus(value).tone}`}`}>
                                      <i aria-hidden="true" />
                                      {goalStatus(value).label}
                                    </span>
                                  ) : formatCell(value)}
                                </td>
                              )
                            })}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
                {citation && citation.url && (
                  <div className="gs-agent__artifact-source">
                    来源：{citation.url.startsWith('/api/') ? (
                      <a href={citation.url} target="_blank" rel="noreferrer">{cleanText(citation.label)}</a>
                    ) : (
                      <Link to={citation.url}>{cleanText(citation.label)}</Link>
                    )}
                  </div>
                )}
              </>
            ) : (
              <div className="gs-agent__artifact-note">该表格没有数据行。</div>
            )
          ) : group.chart ? (
            Array.isArray(group.chart.option?.series) && group.chart.option.series.length > 0 ? (
              <div className="gs-agent__chart">
                <ReactECharts
                  option={{ ...(group.chart.option || {}), color: CHART_COLORS }}
                  style={{ height: 260 }}
                  notMerge
                  lazyUpdate
                />
              </div>
            ) : (
              <div className="gs-agent__artifact-note">没有可绘制的数值序列。</div>
            )
          ) : null}
        </div>
      )
    })
  }

  const renderMessage = (m: ChatMessage) => {
    if (m.role === 'user') {
      const request = m.request
      return (
        <div key={m.id} className="gsagt-turn gsagt-turn--user">
          <div className="gsagt-turn__wrap">
            <div className="gs-agent__bubble">{m.content}</div>
            {request && (
              <span className="gs-agent__req">
                {BASIS_LABELS[request.basis]} · {request.require_target ? '只用确认达标' : '允许诊断结果'}
                {request.template_id ? ` · 报告格式：${templateName(request.template_id)}` : ''}
              </span>
            )}
          </div>
        </div>
      )
    }

    const report = m.report
    const effectiveRequireTarget = report?.require_target ?? m.request?.require_target ?? false
    const evidenceSummary = report ? analyzeReportEvidence(report.evidence, effectiveRequireTarget) : null
    const diagnosticIds = report
      ? report.evidence.filter(isDiagnosticEvidence).map(evidenceIdOf).filter(Boolean)
      : []
    const hasDiagnostic = Boolean(evidenceSummary?.hasDiagnosticFailure)
    const toolsExpanded = Boolean(toolsOpen[m.id])
    const answerNodes = report ? renderAnswerText(report, cleanText(report.answer || ''), m.id) : null

    return (
      <div key={m.id} className="gsagt-turn gsagt-turn--assistant">
        <span className="gs-agent__avatar" aria-hidden="true"><IconSparkle /></span>
        <div className="gsagt-body">
          <div className="gsagt-meta">
            <span className="gsagt-meta__title gs-num">
              分析报告{report?.report_id ? ` · ${report.report_id}` : ''}
            </span>
            {!report && <span className="gsagt-meta__title">服务端未返回报告 ID，无法下载。</span>}
            {hasDiagnostic && (
              <span className="gs-agent__diagpill"><i aria-hidden="true" />含诊断数据</span>
            )}
            <span className="gsagt-meta__exports">
              <button type="button" className="gsagt-textlink" disabled={!report?.report_id} onClick={() => exportMessage(m, 'docx')}>
                Word
              </button>
              <span className="gsagt-dot">·</span>
              <button type="button" className="gsagt-textlink" disabled={!report?.report_id} onClick={() => exportMessage(m, 'xlsx')}>
                Excel
              </button>
              <span className="gsagt-dot">·</span>
              <button type="button" className="gsagt-textlink" disabled={!report?.report_id} onClick={() => exportMessage(m, 'csv')}>
                CSV
              </button>
            </span>
          </div>

          {m.streaming && !m.content && (
            <div className="gs-agent__loading">
              <Spin size="small" />
              <span>{status || '正在生成报告'}</span>
            </div>
          )}

          {hasDiagnostic && evidenceSummary && (
            <div className="gs-agent__note" role="note">
              <span>
                <strong>
                  {diagnosticIds.length
                    ? `${diagnosticIds.join('、')} 来自仅供诊断的运行。`
                    : '报告包含来自未达标或仅供诊断运行的数据。'}
                </strong>
                {evidenceSummary.diagnosticNotes.length
                  ? ` ${evidenceSummary.diagnosticNotes.join(' ')}`
                  : '这些数字可以用来分析原因，但不能作为「已达标」的结论。'}
              </span>
            </div>
          )}

          {evidenceSummary && !evidenceSummary.hasNumericEvidence && (
            <div className={`gs-agent__note${evidenceSummary.blockedByTarget ? '' : ' gs-agent__note--info'}`} role="note">
              <span>
                <strong>
                  {evidenceSummary.blockedByTarget
                    ? '未满足目标已确认约束，没有可报告的达标数值来源'
                    : '本次查证未得到可用于定量结论的数值来源'}
                </strong>
                {evidenceSummary.noDataReasons.length
                  ? ` ${evidenceSummary.noDataReasons.join('；')}`
                  : ' 请查看数据来源明细。'}
              </span>
            </div>
          )}

          {m.content && (
            <div className="gs-agent__answer">
              {report ? answerNodes : cleanText(m.content)}
              {m.streaming && <span className="chat-cursor">▋</span>}
            </div>
          )}

          {report && report.artifacts.length > 0 && renderArtifacts(m, report)}

          {report && report.tools.length > 0 && (
            <div className="gs-agent__tools">
              <button
                type="button"
                className="gs-agent__tools-toggle"
                aria-expanded={toolsExpanded}
                onClick={() => setToolsOpen((prev) => ({ ...prev, [m.id]: !toolsExpanded }))}
              >
                <span className="gs-agent__tools-check" aria-hidden="true"><IconCheck /></span>
                <span>查证 {report.tools.length} 步</span>
                <span className="gs-agent__chev" aria-hidden="true"><IconChevron /></span>
              </button>
              {toolsExpanded && (
                <ol className="gs-agent__tools-list">
                  {report.tools.map((tool, index) => (
                    <li key={index}>
                      {cleanText(tool.label || tool.name)}
                      {Object.keys(tool.args || {}).length > 0 && (
                        <span className="gs-agent__tools-args gs-mono">{cleanText(JSON.stringify(tool.args))}</span>
                      )}
                    </li>
                  ))}
                </ol>
              )}
            </div>
          )}

          {m.error && <Alert type="error" showIcon message={m.error} />}

          {report && (
            <span className="gs-agent__footnote">
              导出的 Word / Excel 会自动附上「数据来源与计算明细」，列出每条来源的运行 ID、结果 ID、来源文件、筛选条件和公式。
            </span>
          )}
        </div>
      </div>
    )
  }

  const runLike = selectedEntry ? runLikeFromEvidence(selectedEntry) : null
  const runView = runLike ? describeRunStatus(runLike) : null
  const selectedDiagnostic = selectedEntry ? isDiagnosticEvidence(selectedEntry) : false
  const scopeValue = selectedEntry ? String(selectedEntry.scope ?? selectedEntry.result_scope ?? '').toLowerCase() : ''
  const fallbackConclusive = Boolean(selectedEntry?.target_met === true || scopeValue === 'target_achieved')
  const useLabel = selectedDiagnostic
    ? '仅供诊断'
    : fallbackConclusive
      ? '可用于结论'
      : runView?.use?.label || '未确认'
  const useTone = selectedDiagnostic
    ? 'warn'
    : fallbackConclusive || runView?.use?.tone === 'ok'
      ? 'ok'
      : runView?.use?.tone === 'warn'
        ? 'warn'
        : 'muted'
  const targetLabel = runView?.target?.label
    || (selectedEntry?.target_status != null && selectedEntry.target_status !== ''
      ? formatDetail('target_status', selectedEntry.target_status)
      : '未提供')
  const targetTone = runView?.target?.tone || 'muted'
  const runLabelText = runView && runView.run.label !== '未知'
    ? runView.run.label
    : selectedEntry?.run_status != null && selectedEntry.run_status !== ''
      ? statusLabel('run_status', selectedEntry.run_status)
      : '未提供'
  const runId = selectedEntry
    ? String(selectedEntry.run_id || (Array.isArray(selectedEntry.run_ids) ? selectedEntry.run_ids.join(' · ') : '') || '')
    : ''
  const runLinkId = selectedEntry
    ? String(selectedEntry.run_id || (
      Array.isArray(selectedEntry.run_ids) && selectedEntry.run_ids.length === 1 ? selectedEntry.run_ids[0] : ''
    ) || '')
    : ''
  const resultId = selectedEntry
    ? String(selectedEntry.result_id || (Array.isArray(selectedEntry.result_ids) ? selectedEntry.result_ids.join('、') : '') || '')
    : ''
  const sourceFile = selectedEntry
    ? cleanText(selectedEntry.source_file || (Array.isArray(selectedEntry.source_files) ? selectedEntry.source_files.join('；') : '') || '')
    : ''
  const rawValue = selectedEntry
    ? selectedEntry.original_value ?? (
      Array.isArray(selectedEntry.operands) && selectedEntry.operands.length === 1 && selectedEntry.operands[0] && typeof selectedEntry.operands[0] === 'object'
        ? (selectedEntry.operands[0] as Record<string, unknown>).original_value
        : undefined
    )
    : undefined
  const valueText = selectedEntry
    ? selectedEntry.value != null && selectedEntry.value !== ''
      ? formatCell(selectedEntry.value)
      : selectedEntry.result != null && selectedEntry.result !== ''
        ? formatCell(selectedEntry.result)
        : '—'
    : '—'
  const unitText = selectedEntry ? cleanText(selectedEntry.unit ?? '') : ''
  const selectedLoading = Boolean(selectedKey && detailLoadingKey === selectedKey && !detailCache[selectedKey])

  const detailRows: { label: string; value: string; mono?: boolean; tone?: string }[] = selectedEntry
    ? [
      { label: '公式', value: formatDetail('formula', selectedEntry.formula ?? selectedEntry.operation ?? selectedEntry.formula_result) || '' },
      { label: '操作数', value: formatDetail('operands', selectedEntry.operands) || '' },
      { label: '原始值', value: formatDetail('original_value', rawValue) || '' },
      { label: '筛选', value: formatDetail('filters', selectedEntry.filters ?? selectedEntry.requested_filters) || '' },
      { label: '所属运行', value: cleanText(selectedEntry.run_name || selectedEntry.scenario_name || runId || '未提供') },
      { label: '运行 ID', value: runId || '—', mono: true },
      { label: '运行状态', value: runLabelText },
      { label: '目标', value: targetLabel, tone: targetTone },
      { label: '用途', value: useLabel },
      { label: '结果 ID', value: resultId || '—', mono: true },
      { label: '来源文件', value: sourceFile || '—', mono: true },
    ].filter((row) => Boolean(row.value))
    : []

  const copySelected = async () => {
    if (!selectedEntry) return
    const lines: string[] = [`数据来源 ${evidenceIdOf(selectedEntry)}`]
    if (selectedReport?.report_id) lines.push(`报告 ${selectedReport.report_id}`)
    Object.entries(selectedEntry).forEach(([field, value]) => {
      const text = formatDetail(field, value)
      if (text) lines.push(`${EVIDENCE_LABELS[field] || field}：${text}`)
    })
    const ok = await copyText(lines.join('\n'))
    if (ok) message.success('已复制来源明细')
    else message.error('复制失败，请手动选择内容。')
  }

  const enabledCorrections = corrections.filter((item) => item.enabled).length
  /** 输入区左下角的灰字（AgentV3 画板第 143 行）：说明回答会用到哪一次运行和几套校正数据 */
  const composerHint = enabledCorrections
    ? `回答会使用最近一次成功运行和 ${enabledCorrections} 套已启用的校正数据。`
    : '回答会使用最近一次成功运行。'

  const historyRail = (variant: 'rail' | 'drawer') => (
    <HistoryRail
      variant={variant}
      sessions={sessions}
      currentId={sessionId}
      state={railState}
      busy={busy}
      previews={previews}
      onNew={startNewSession}
      onSelect={(id) => {
        setHistoryOpen(false)
        void openSession(id)
      }}
      onRename={handleRename}
      onDelete={handleDelete}
    />
  )

  return (
    <div className="gs-agent">
      <header className="gs-agent__head">
        <div className="gs-agent__head-main">
          <span className="gs-agent__eyebrow"><IconLock />只读查证，不会修改情景或启动模型计算 · 局域网同事共用对话记录</span>
          <h1 className="gs-agent__title">AI 智能体</h1>
          <p className="gs-agent__desc">用自然语言询问模型输入和运行结果。回答里的每个数字都带来源编号，点开就能看到原值、公式和出处文件。</p>
        </div>
        <div className="gs-agent__head-actions">
          <button type="button" className="gsagt-history-btn" onClick={() => setHistoryOpen(true)}>
            历史对话（{sessions.length}）
          </button>
        </div>
      </header>

      <div className="gsagt-cols">
        <aside className="gs-card gsagt-history-rail" aria-label="历史对话">
          {historyRail('rail')}
        </aside>

        <section className="gs-card gs-card--lg gsagt-chat" aria-label="对话">
          <div className="gs-agent__stream gsagt-stream" ref={scrollRef}>
            {messages.length === 0 ? (
              <div className="gs-agent__empty">
                <p className="gs-agent__empty-title">试着问一个问题</p>
                <p className="gs-agent__empty-sub">回答会带来源编号，点开编号可以查看原值、公式和出处文件。</p>
                <div className="gs-agent__suggest">
                  {SUGGESTIONS.map((suggestion) => (
                    <button
                      key={suggestion}
                      type="button"
                      disabled={busy || !chatStatus?.configured}
                      onClick={() => send(suggestion)}
                    >
                      {suggestion}
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              messages.map(renderMessage)
            )}
          </div>

          <div className="gs-agent__composer">
            <div className="gs-agent__opts">
              <span className="gs-agent__opt">
                <span className="gs-agent__opt-label">数据口径</span>
                <span className="gs-agent__seg" role="group" aria-label="数据口径">
                  <button
                    type="button"
                    className="gs-agent__segbtn"
                    aria-pressed={basis === 'raw'}
                    disabled={busy}
                    onClick={() => setBasis('raw')}
                  >
                    模型原始值
                  </button>
                  <button
                    type="button"
                    className="gs-agent__segbtn"
                    aria-pressed={basis === 'corrected'}
                    disabled={busy}
                    onClick={() => setBasis('corrected')}
                  >
                    用校正值替换
                  </button>
                </span>
              </span>
              <span className="gs-agent__opt">
                <span className="gs-agent__opt-label">目标范围</span>
                <span className="gs-agent__seg" role="group" aria-label="目标范围">
                  <button
                    type="button"
                    className="gs-agent__segbtn"
                    aria-pressed={!requireTarget}
                    disabled={busy}
                    onClick={() => setRequireTarget(false)}
                  >
                    允许诊断结果
                  </button>
                  <button
                    type="button"
                    className="gs-agent__segbtn"
                    aria-pressed={requireTarget}
                    disabled={busy}
                    onClick={() => setRequireTarget(true)}
                  >
                    只用确认达标
                  </button>
                </span>
              </span>
              <span className="gs-agent__opt">
                <span className="gs-agent__opt-label">报告格式</span>
                <Select<string>
                  className="gs-agent__template"
                  aria-label="报告格式"
                  value={templateId}
                  onChange={setTemplateId}
                  disabled={busy || assetBusy}
                  popupMatchSelectWidth={false}
                  options={[
                    { value: '', label: '默认格式' },
                    ...templates.map((item) => ({ value: item.id, label: cleanText(item.name) })),
                  ]}
                />
              </span>
              {basis === 'corrected' && enabledCorrections === 0 && (
                <span className="gs-agent__opt-warn">还没有启用任何校正集，可在右侧「校正数据」里打开一个。</span>
              )}
            </div>

            <Input.TextArea
              className="gs-agent__ask"
              aria-label="输入问题"
              value={input}
              onChange={(event) => setInput(event.target.value)}
              onPressEnter={(event) => {
                if (!event.shiftKey && !event.nativeEvent.isComposing) {
                  event.preventDefault()
                  send()
                }
              }}
              autoSize={{ minRows: 2, maxRows: 6 }}
              placeholder="输入问题，例如：四川电力行业 2035 年的发电结构是怎样的？"
              maxLength={12000}
              disabled={busy}
            />

            <div className="gs-agent__sendrow">
              <span className="gs-agent__scopehint">{composerHint}</span>
              <span className="gs-agent__sendactions">
                {busy && (
                  <button type="button" className="gs-agent__stop" onClick={stop}>停止</button>
                )}
                <button
                  type="button"
                  className="gs-agent__send"
                  disabled={busy || !chatStatus?.configured || !input.trim()}
                  onClick={() => send()}
                >
                  发送<IconSend />
                </button>
              </span>
            </div>
          </div>
        </section>

        <aside className="gsagt-rail" aria-label="数据来源与资料">
          <section
            className={`gs-card gsagt-card${selectedDiagnostic ? ' is-warn' : ''}`}
            aria-labelledby="gs-agent-ev-title"
          >
            <div className="gsagt-card__head">
              <h2 id="gs-agent-ev-title" className="gsagt-card__title">
                数据来源
                {selectedEntry && <span className="gs-agent__ev-id gs-mono"> {evidenceIdOf(selectedEntry)}</span>}
              </h2>
              {selectedEntry && (
                <span className={`gs-agent__pill is-${useTone}`}>
                  <i aria-hidden="true" />
                  {useLabel}
                </span>
              )}
            </div>

            {selectedEntry ? (
              <>
                <div className="gs-agent__ev-block">
                  <span className="gs-agent__ev-label">{evidenceLabel(selectedEntry)}</span>
                  <span className="gs-agent__ev-value gs-num">
                    {valueText}
                    {unitText && <span className="gs-agent__ev-unit"> {unitText}</span>}
                  </span>
                </div>

                {selectedLoading && (
                  <div className="gs-agent__loading">
                    <Spin size="small" />
                    <span>正在读取来源明细…</span>
                  </div>
                )}

                {detailRows.length > 0 && (
                  <dl className="gsagt-dl">
                    {detailRows.map((row) => (
                      <div key={row.label} className="gsagt-dl__row">
                        <dt>{row.label}</dt>
                        <dd className={`${row.mono ? 'gs-mono' : ''}${row.tone && row.tone !== 'muted' ? ` is-${row.tone}` : ''}`}>
                          {row.value}
                        </dd>
                      </div>
                    ))}
                  </dl>
                )}

                <div className="gs-agent__actions">
                  {runLinkId ? (
                    <Link className="gs-agent__action" to={`/results?runId=${encodeURIComponent(runLinkId)}`}>在结果页打开</Link>
                  ) : (
                    <span className="gs-agent__action is-disabled">在结果页打开</span>
                  )}
                  <button type="button" className="gs-agent__action gs-agent__action--copy" onClick={copySelected}>复制明细</button>
                </div>
              </>
            ) : null}

            <span className="gs-agent__hint">点正文里的编号查看对应来源。</span>
          </section>

          <CorrectionCard
            items={corrections}
            busy={assetBusy}
            failed={assetsError}
            canManage={canConfigureAgent}
            onToggle={toggleCorrection}
            onPreview={(item) => setCorrectionPreview(item)}
            onDelete={deleteCorrection}
            onUploaded={loadAssets}
            onOpenLog={openCorrLog}
          />

          <TemplateCard
            items={templates}
            activeId={templateId}
            busy={assetBusy}
            failed={assetsError}
            canManage={canConfigureAgent}
            onPreview={(item) => setTemplatePreview(item)}
            onDelete={deleteTemplateAsset}
            onUploaded={loadAssets}
          />

          <section className="gs-card gsagt-card" aria-labelledby="gs-agent-model-title">
            <div className="gsagt-card__head">
              <h2 id="gs-agent-model-title" className="gsagt-card__title">模型服务</h2>
              {chatStatus ? (
                chatStatus.configured ? (
                  <span className="gs-agent__model-status is-on">
                    <i aria-hidden="true" />已连接 · <span className="gs-mono">{chatStatus.model}</span>
                  </span>
                ) : (
                  <span className="gs-agent__model-status"><i aria-hidden="true" />未配置</span>
                )
              ) : (
                <span className="gs-agent__model-status"><i aria-hidden="true" />读取中</span>
              )}
            </div>
            <p className="gsagt-model-text">
              {canConfigureAgent ? (
                <>
                  发送时，问题和查证用到的数据片段会提交给主机上配置的 AI 服务。
                  <Link to="/settings">在环境设置中修改</Link>
                </>
              ) : (
                'AI 服务由主机管理员在主机上配置，发送时问题和查证用到的数据片段会提交给该服务。'
              )}
            </p>
            {chatStatus && !chatStatus.configured && (
              <p className="gs-agent__model-warn">
                {canConfigureAgent
                  ? '请到「环境设置」的 AI 智能体部分填写接口地址、模型和 API Key，保存后即可使用。'
                  : 'AI 服务由主机管理员在主机上配置，尚未启用。'}
              </p>
            )}
            {loadError && (
              <p className="gs-agent__model-warn">无法读取对话状态，请刷新页面重试。</p>
            )}
          </section>
        </aside>
      </div>

      <Drawer
        open={historyOpen}
        onClose={() => setHistoryOpen(false)}
        placement="left"
        width={300}
        title="历史对话"
        rootClassName="gsagt-drawer"
        styles={{ body: { padding: '10px' } }}
      >
        {historyRail('drawer')}
      </Drawer>

      <CorrectionPreviewModal
        open={Boolean(correctionPreview)}
        item={correctionPreview}
        onClose={() => setCorrectionPreview(null)}
      />

      <TemplatePreviewModal
        open={Boolean(templatePreview)}
        item={templatePreview}
        onClose={() => setTemplatePreview(null)}
      />

      <Modal
        open={logModal}
        title="替换记录"
        onCancel={() => setLogModal(false)}
        footer={null}
        width={780}
      >
        <p className="gs-agent__modal-text">
          每次分析中应用的校正都会记录在此：模型原始值 → 校正值，以及校正集与来源文件。
        </p>
        <Input.TextArea
          value={corrLog}
          autoSize={{ minRows: 12, maxRows: 24 }}
          readOnly
          style={{ fontFamily: 'var(--gs-font-mono)', fontSize: 12 }}
        />
      </Modal>
    </div>
  )
}
