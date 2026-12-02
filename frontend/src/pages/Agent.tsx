import React, { useEffect, useRef, useState } from 'react'
import {
  Alert, Button, Card, Collapse, Empty, Input, Modal, Select, Space, Spin, Table, Tabs, Tag, Typography, Upload, message,
} from 'antd'
import {
  ClearOutlined, DownloadOutlined, MessageOutlined, SendOutlined, StopOutlined,
  UploadOutlined, FileTextOutlined, DeleteOutlined, DatabaseOutlined,
} from '@ant-design/icons'
import { Link } from 'react-router-dom'
import ReactECharts from 'echarts-for-react'
import { apiGet, apiStream, fmtSize } from '../api'
import { useProfiles } from '../context/ProfileContext'
import AssetDropzone from '../components/AssetDropzone'
import { CorrectionList, TemplateList, CorrectionItem, TemplateItem } from '../components/AgentAssetLists'

const { Title, Text, Paragraph } = Typography

type Basis = 'raw' | 'corrected'
type ReportRequest = { basis: Basis; template_id: string; require_target: boolean }
type ExportFormat = 'xlsx' | 'docx' | 'csv'
type Citation = { label: string; url: string; id?: string }
type TableArtifact = {
  type: 'table'; title: string; columns: string[]; rows: Record<string, unknown>[]; citation?: Citation
  total_rows?: number; total_columns?: number; total?: number; truncated?: boolean
}
type Artifact = TableArtifact | { type: 'chart'; title: string; option: any }
type ToolTrace = { name: string; label?: string; args?: Record<string, unknown> }
type Evidence = Record<string, unknown> & {
  id?: string; evidence_id?: string; operands?: unknown; formula?: unknown; result?: unknown
  unit?: unknown; filters?: unknown; run_status?: unknown; result_status?: unknown; target_status?: unknown
  source_file?: unknown; basis?: Basis; scope?: unknown; result_scope?: unknown; status?: unknown
  error?: unknown; error_code?: unknown; target_error?: unknown; result_note?: unknown; note?: unknown
  ok?: unknown; success?: unknown; value?: unknown; target_met?: unknown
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

const BASIS_LABELS: Record<Basis, string> = { raw: '原始数据', corrected: '校正数据' }

const EVIDENCE_LABELS: Record<string, string> = {
  id: '证据 ID', evidence_id: '证据 ID', operands: '操作数', formula: '公式', operation: '计算方式',
  result: '计算结果', formula_result: '计算结果', value: '数值', unit: '单位', operand_unit: '原始单位',
  filters: '筛选条件', section: '查询表', metric: '指标', year: '年份', years: '年份范围',
  original_value: '原始值', corrected_value: '校正值', corrections_applied: '应用校正数',
  run_id: '运行 ID', run_status: '运行状态', result_id: '结果 ID', result_status: '结果状态',
  target_status: '目标状态', target_status_source: '目标判定依据', allowed_uses: '允许用途',
  source_file: '来源文件', source_path: '来源路径', source_files: '来源文件', result_file: '结果文件',
  source_links: '来源链接', evidence_url: '证据接口',
  basis: '数据口径', status: '证据状态', scope: '证据范围', result_scope: '结果范围',
  target_error: '目标搜索错误', result_note: '诊断说明', error: '错误信息', error_code: '错误码', note: '说明',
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

function statusTagColor(field: string, value: unknown): string {
  const key = String(value ?? '').trim().toLowerCase()
  if (['1', 'confirmed', 'target_confirmed', 'achieved', 'target_met', 'target_satisfied', 'target_validated', 'target_achieved', 'success', 'available'].includes(key)) {
    return 'green'
  }
  if (['baseline', 'scenario_analysis'].includes(key)) {
    return 'blue'
  }
  if (['0', 'not_achieved', 'unmet', 'diagnostic', 'validation_only', 'unconfirmed'].includes(key)) {
    return 'orange'
  }
  if (['failed', 'error', 'unavailable', 'blocked'].includes(key)) {
    return 'red'
  }
  if (field === 'target_status' && ['success', 'complete', 'completed'].includes(key)) {
    return 'orange'
  }
  return 'default'
}

function evidenceValue(field: string, value: unknown) {
  if (value == null || value === '') return '未提供'
  if (typeof value === 'object') {
    return <pre style={{ margin: 0, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', fontSize: 12 }}>{JSON.stringify(value, null, 2)}</pre>
  }
  if (field === 'scope' || field === 'status' || field.endsWith('_status')) return statusLabel(field, value)
  if (value === 'raw' || value === 'corrected') return field === 'basis' ? BASIS_LABELS[value] : value
  return String(value)
}

function EvidenceDetails({ evidence }: { evidence: Evidence[] }) {
  return (
    <Collapse size="small" items={evidence.map((entry, index) => ({
      key: index,
      label: `证据 ${entry.id || entry.evidence_id || index + 1}${entry.scope ? ` · ${statusLabel('scope', entry.scope)}` : ''}`,
      children: (
        <dl style={{ margin: 0, display: 'grid', gridTemplateColumns: 'minmax(72px, auto) minmax(0, 1fr)', gap: '4px 12px', fontSize: 12 }}>
          {Object.entries(entry).map(([field, value]) => (
            <React.Fragment key={field}>
              <dt><Text type="secondary">{EVIDENCE_LABELS[field] || field}</Text></dt>
              <dd style={{ margin: 0, overflowWrap: 'anywhere' }}>{evidenceValue(field, value)}</dd>
            </React.Fragment>
          ))}
        </dl>
      ),
    }))} />
  )
}

function ReportScope({ evidence }: { evidence: Evidence[] }) {
  const fields = ['scope', 'result_scope', 'run_status', 'result_status', 'target_status'] as const
  const seen = new Set<string>()
  const statuses: { field: string; value: string | number }[] = []
  evidence.forEach((entry) => {
    fields.forEach((field) => {
      const value = entry[field]
      if ((typeof value === 'string' && value.trim() !== '') || typeof value === 'number') {
        const displayField = field === 'result_scope' ? 'scope' : field
        const key = `${displayField}:${value}`
        if (!seen.has(key)) {
          seen.add(key)
          statuses.push({ field: displayField, value })
        }
      }
    })
  })
  return (
    <Space wrap size={[4, 4]} role="status">
      {statuses.map(({ field, value }) => (
        <Tag key={`${field}:${value}`} color={statusTagColor(field, value)}>
          {EVIDENCE_LABELS[field]} · {statusLabel(field, value)}
        </Tag>
      ))}
      {!statuses.length && <Tag>未返回范围或状态证据</Tag>}
    </Space>
  )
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
    if (typeof entry.result_note === 'string' && entry.result_note.trim()) diagnosticNotes.add(entry.result_note.trim())
    if (typeof entry.target_error === 'string' && entry.target_error.trim()) diagnosticNotes.add(entry.target_error.trim())
    if (errorCode === 'target_required') blockedByTarget = true
    if (typeof entry.error === 'string' && entry.error.trim()) noDataReasons.add(entry.error.trim())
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

export default function Chat() {
  const { activeId } = useProfiles()
  return <ChatSession key={activeId || "base"} activeId={activeId} />
}

function ChatSession({ activeId }: { activeId: string }) {
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [input, setInput] = useState('')
  const [basis, setBasis] = useState<Basis>('raw')
  const [templateId, setTemplateId] = useState('')
  const [requireTarget, setRequireTarget] = useState(false)
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const [chatStatus, setChatStatus] = useState<{ configured: boolean; model: string } | null>(null)
  const [loadError, setLoadError] = useState(false)
  const [template, setTemplate] = useState<{ exists: boolean; name: string; content: string; size: number } | null>(null)
  const [templateModal, setTemplateModal] = useState(false)
  const [assetsOpen, setAssetsOpen] = useState(false)
  const [corrections, setCorrections] = useState<CorrectionItem[]>([])
  const [templates, setTemplates] = useState<TemplateItem[]>([])
  const [assetsError, setAssetsError] = useState(false)
  const [assetBusy, setAssetBusy] = useState(false)
  const [logModal, setLogModal] = useState(false)
  const [corrLog, setCorrLog] = useState('')
  const abortRef = useRef<AbortController | null>(null)
  const scrollRef = useRef<HTMLDivElement | null>(null)

  const loadAssets = async () => {
    try {
      const [c, t] = await Promise.all([
        apiGet<{ items: CorrectionItem[] }>('/api/agent/corrections'),
        apiGet<{ items: TemplateItem[] }>('/api/agent/templates'),
      ])
      setAssetsError(false)
      setCorrections(c.items || [])
      setTemplates(t.items || [])
      setTemplateId((id) => t.items?.some((item) => item.id === id) ? id : '')
    } catch {
      /* the libraries are optional; a failure must not break the chat */
      setAssetsError(true)
    }
  }

  const loadStatus = async () => {
    const [s, t] = await Promise.all([
      apiGet<{ configured: boolean; model: string }>('/api/chat/status'),
      apiGet<{ exists: boolean; name: string; content: string; size: number }>('/api/chat/template'),
    ])
    setChatStatus(s)
    setTemplate(t)
    setLoadError(false)
  }

  useEffect(() => {
    loadStatus().catch(() => setLoadError(true))
    loadAssets()
    return () => abortRef.current?.abort()
  }, [])

  useEffect(() => {
    const el = scrollRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [messages, status])

  const updateAssistant = (id: string, patch: Partial<ChatMessage>) => {
    setMessages((prev) => prev.map((m) => (m.id === id ? { ...m, ...patch } : m)))
  }

  const send = async (text?: string) => {
    const question = (text ?? input).trim()
    if (!question || busy || abortRef.current) return
    if (!chatStatus?.configured) {
      message.warning('请先在「设置与诊断」配置大模型地址和模型，并设置环境变量 GCAM_STUDIO_LLM_API_KEY。')
      return
    }
    const userMsg: ChatMessage = { id: nextId(), role: 'user', content: question }
    const assistantId = nextId()
    const request: ReportRequest = { basis, template_id: templateId, require_target: requireTarget }
    const assistantMsg: ChatMessage = { id: assistantId, role: 'assistant', content: '', streaming: true, request }
    const history = messages
      .filter((m) => m.content && (m.role === 'user' || m.report))
      .map((m) => ({ role: m.role, content: m.content }))
    setMessages((prev) => [...prev, userMsg, assistantMsg])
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
          const d = evt.data || {}
          if (evt.event === 'status') {
            setStatus(d.message || '正在分析')
          } else if (evt.event === 'delta') {
            acc += d.text || ''
            updateAssistant(assistantId, { content: acc })
          } else if (evt.event === 'error') {
            finished = true
            updateAssistant(assistantId, { error: d.message || '发生错误', streaming: false })
            setStatus('')
          } else if (evt.event === 'done') {
            finished = true
            const report: Report = {
              report_id: typeof d.report_id === 'string' ? d.report_id : '',
              answer: typeof d.answer === 'string' ? d.answer : '',
              artifacts: Array.isArray(d.artifacts) ? d.artifacts : [],
              evidence: Array.isArray(d.evidence) ? d.evidence : [],
              tools: Array.isArray(d.tools) ? d.tools : [],
              template_id: typeof d.template_id === 'string' ? d.template_id : undefined,
              basis: d.basis === 'raw' || d.basis === 'corrected' ? d.basis : undefined,
              require_target: typeof d.require_target === 'boolean' ? d.require_target : undefined,
            }
            updateAssistant(assistantId, { content: report.answer, report, streaming: false })
            setStatus('')
          }
        },
        controller.signal,
      )
      if (!finished) throw new Error('连接提前结束，请重试。')
    } catch (err: any) {
      if (err?.name !== 'AbortError') {
        updateAssistant(assistantId, { error: err?.message || '连接失败', streaming: false })
      } else {
        updateAssistant(assistantId, { content: acc, error: '已停止生成，报告未完成。', streaming: false })
      }
      setStatus('')
    } finally {
      abortRef.current = null
      setBusy(false)
    }
  }

  const stop = () => {
    abortRef.current?.abort()
    setStatus('')
  }

  const clear = () => {
    if (busy) return
    setMessages([])
  }

  const uploadTemplate = async (options: any) => {
    const file = options.file as File
    const formData = new FormData()
    formData.append('file', file)
    try {
      const res = await fetch('/api/chat/template', { method: 'POST', body: formData })
      const json = await res.json()
      if (!res.ok) throw new Error(json?.detail || '上传失败')
      message.success(`范例已上传：${json.data.chars} 字`)
      await loadStatus()
      setTemplateModal(true)
    } catch (err: any) {
      message.error(err?.message || '上传失败')
    }
    return false
  }

  const deleteTemplate = async () => {
    try {
      const res = await fetch('/api/chat/template', { method: 'DELETE' })
      if (!res.ok) throw new Error('删除失败')
      message.success('范例已删除')
      await loadStatus()
    } catch (err: any) {
      message.error(err?.message || '删除失败')
    }
  }

  const toggleCorrection = async (id: string, enabled: boolean) => {
    setAssetBusy(true)
    try {
      await fetch(`/api/agent/corrections/${id}/toggle`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
      })
      await loadAssets()
      message.success(enabled ? '已启用该校正集' : '已停用该校正集')
    } catch {
      message.error('操作失败')
    } finally {
      setAssetBusy(false)
    }
  }

  const deleteCorrection = async (id: string) => {
    setAssetBusy(true)
    try {
      const res = await fetch(`/api/agent/corrections/${id}`, { method: 'DELETE' })
      if (!res.ok) throw new Error('删除失败')
      await loadAssets()
      message.success('校正集已删除')
    } catch (err: any) {
      message.error(err?.message || '删除失败')
    } finally {
      setAssetBusy(false)
    }
  }

  const deleteTemplateAsset = async (id: string) => {
    setAssetBusy(true)
    try {
      const res = await fetch(`/api/agent/templates/${id}`, { method: 'DELETE' })
      if (!res.ok) throw new Error('删除失败')
      await loadAssets()
      message.success('模版已删除')
    } catch (err: any) {
      message.error(err?.message || '删除失败')
    } finally {
      setAssetBusy(false)
    }
  }

  const openCorrLog = async () => {
    try {
      const data = await apiGet<{ exists: boolean; text: string }>('/api/agent/corrections/log')
      setCorrLog(data.text || '暂无校正记录。')
      setLogModal(true)
    } catch {
      message.error('读取校正日志失败')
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
          const j = await res.json()
          if (j?.detail) detail = j.detail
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

  const renderArtifact = (a: Artifact, idx: number) => {
    if (a.type === 'table') {
      const rows = a.rows || []
      const columns = (a.columns || []).map((c) => ({
        title: c, dataIndex: c, key: c, width: 140,
        render: (value: unknown) => <span style={{ overflowWrap: 'anywhere' }}>{value == null ? '' : evidenceValue('', value)}</span>,
      }))
      const totalRows = a.total_rows ?? a.total
      const title = a.title.replace(/（前 \d+ 行(?: \/ 共 \d+ 行)?）/, '')
      return (
        <div key={idx} style={{ marginTop: 12 }}>
          <div style={{ fontSize: 13, fontWeight: 500, marginBottom: 6 }}>
            <FileTextOutlined /> {title}
          </div>
          <Text type="secondary" style={{ fontSize: 12 }}>
            报告预览包含 {rows.length}{totalRows != null ? ` / ${totalRows}` : ''} 行，
            {columns.length}{a.total_columns != null ? ` / ${a.total_columns}` : ''} 列。
            {a.truncated && '服务端标记为截取预览。'}
          </Text>
          {rows.length > 0 ? (
            <Table
              size="small"
              rowKey={(_, i) => String(i)}
              columns={columns}
              dataSource={rows}
              pagination={rows.length > 20 ? { pageSize: 20, size: 'small' } : false}
              scroll={{ x: 'max-content', y: 320 }}
            />
          ) : (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="该表格没有数据行" />
          )}
          {a.citation && (
            <div style={{ marginTop: 6 }}>
              <Text type="secondary" style={{ fontSize: 12 }}>来源：</Text>
              {a.citation.url.startsWith('/api/') ? (
                <a href={a.citation.url} target="_blank" rel="noreferrer">{a.citation.label}</a>
              ) : (
                <Link to={a.citation.url}>{a.citation.label}</Link>
              )}
            </div>
          )}
        </div>
      )
    }
    if (a.type === 'chart') {
      const hasSeries = Array.isArray(a.option?.series) && a.option.series.length > 0
      return (
        <div key={idx} style={{ marginTop: 12 }}>
          <div style={{ fontSize: 13, fontWeight: 500, marginBottom: 6 }}>{a.title}</div>
          {hasSeries ? (
            <ReactECharts option={a.option} style={{ height: 300 }} notMerge lazyUpdate />
          ) : (
            <Alert type="info" showIcon message="没有可绘制的数值序列。" />
          )}
        </div>
      )
    }
    return null
  }

  const renderMessage = (m: ChatMessage) => {
    if (m.role === 'user') {
      return (
        <div key={m.id} style={{ display: 'flex', justifyContent: 'flex-end', marginBottom: 16 }}>
          <div style={{
            maxWidth: '76%', background: '#1677ff', color: '#fff', padding: '10px 14px',
            borderRadius: '12px 12px 2px 12px', whiteSpace: 'pre-wrap', fontSize: 14, lineHeight: 1.6,
          }}>
            {m.content}
          </div>
        </div>
      )
    }
    const report = m.report
    const effectiveRequireTarget = report?.require_target ?? m.request?.require_target ?? false
    const evidenceSummary = report ? analyzeReportEvidence(report.evidence, effectiveRequireTarget) : null
    const items: React.ComponentProps<typeof Collapse>['items'] = []
    if (report?.tools.length) {
      items.push({
        key: 'tools',
        label: `数据查证过程（${report.tools.length} 步）`,
        children: (
          <ol style={{ margin: 0, paddingLeft: 20, fontSize: 12 }}>
            {report.tools.map((t, i) => (
              <li key={i}>
                <Text type="secondary">{t.label || t.name}</Text>
                {Object.keys(t.args || {}).length > 0 && (
                  <Text type="secondary" code style={{ marginLeft: 8, fontSize: 11 }}>
                    {JSON.stringify(t.args)}
                  </Text>
                )}
              </li>
            ))}
          </ol>
        ),
      })
    }
    return (
      <div key={m.id} style={{ display: 'flex', justifyContent: 'flex-start', marginBottom: 20 }}>
        <div style={{
          width: report?.artifacts.length ? '88%' : undefined, minWidth: 0, maxWidth: '88%', background: '#fff', border: '1px solid #f0f0f0', padding: '12px 16px',
          borderRadius: '12px 12px 12px 2px', fontSize: 14, lineHeight: 1.7,
        }}>
          {m.request && (
            <Space wrap size={[4, 4]} style={{ marginBottom: 6 }}>
              <Tag>请求 · {BASIS_LABELS[m.request.basis]}</Tag>
              <Tag>{m.request.require_target ? '要求目标已确认' : '允许诊断结果'}</Tag>
              {m.request.template_id && <Tag title={m.request.template_id}>模版 · {m.request.template_id}</Tag>}
            </Space>
          )}
          {m.streaming && !m.content && <Space><Spin size="small" /><Text type="secondary">正在生成报告</Text></Space>}
          {m.content && <div style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{m.content}{m.streaming && <span className="chat-cursor">▋</span>}</div>}
          {m.error && <Alert type="error" showIcon message={m.error} style={{ marginTop: 8 }} />}
          {report && (
            <div style={{ marginTop: 10 }}>
              <ReportScope evidence={report.evidence} />
              {evidenceSummary?.hasDiagnosticFailure && (
                <Alert
                  type="warning"
                  showIcon
                  style={{ marginTop: 8 }}
                  message="包含来自未达标或诊断运行的数据（仅供诊断分析，不能直接作为达标结论）"
                  description={evidenceSummary.diagnosticNotes.join(' ') || undefined}
                />
              )}
              {evidenceSummary && !evidenceSummary.hasNumericEvidence && (
                <Alert
                  type={evidenceSummary.blockedByTarget ? 'warning' : 'info'}
                  showIcon
                  style={{ marginTop: 8 }}
                  message={
                    evidenceSummary.blockedByTarget
                      ? '未满足目标已确认约束，无可报告的达标数值证据'
                      : '本次查证未得到可用于定量结论的数值证据'
                  }
                  description={evidenceSummary.noDataReasons.join('；') || '请查看下方查证依据与数据来源明细。'}
                />
              )}
              <div style={{ marginTop: 8 }}>
                {report.report_id ? (
                  <Space wrap size={6}>
                    <Text type="secondary" style={{ fontSize: 12 }}>报告 ID · <Text code>{report.report_id}</Text></Text>
                    <Button size="small" icon={<DownloadOutlined />} onClick={() => exportMessage(m, 'xlsx')}>Excel</Button>
                    <Button size="small" icon={<DownloadOutlined />} onClick={() => exportMessage(m, 'docx')}>Word</Button>
                    <Button size="small" icon={<DownloadOutlined />} onClick={() => exportMessage(m, 'csv')}>CSV</Button>
                  </Space>
                ) : <Text type="secondary">服务端未返回报告 ID，无法下载。</Text>}
              </div>
              <Tabs size="small" items={[
                {
                  key: 'evidence', label: `查证依据 (${report.evidence.length})`,
                  children: report.evidence.length
                    ? <EvidenceDetails evidence={report.evidence} />
                    : <Text type="secondary">服务端未返回查证依据。</Text>,
                },
                ...(report.artifacts.length ? [{
                  key: 'data', label: `数据与图表 (${report.artifacts.length})`,
                  children: <>{report.artifacts.map(renderArtifact)}</>,
                }] : []),
              ]} />
            </div>
          )}
          {!m.streaming && items.length > 0 && (
            <Collapse ghost size="small" style={{ marginTop: 8 }} items={items} />
          )}
        </div>
      </div>
    )
  }

  return (
    <div>
      <Title level={3} className="page-title">AI 智能体</Title>
      <p className="page-sub">
        用自然语言询问 GCAM-CHINA 的模型输入与运行结果。通过报告选项选择数据口径、目标范围与输出模版。
      </p>

      {loadError && <Alert type="error" showIcon message="无法读取对话状态，请刷新页面重试。" />}
      {chatStatus && !chatStatus.configured && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message="尚未配置大模型"
          description="请到「环境设置与诊断」填写接口地址和模型名，设置 GCAM_STUDIO_LLM_API_KEY 后重启 Studio。"
        />
      )}

      {chatStatus?.configured && (
        <Alert type="info" showIcon style={{ marginBottom: 12 }}
          message={`发送时，问题和查证所需的数据片段会传给已配置的服务（${chatStatus.model}）。`}
          description="输入按当前情景读取，导出的结果可跨情景对比。" />
      )}

      <Card
        size="small"
        style={{ marginBottom: 12 }}
        styles={{ body: { padding: assetsOpen ? 16 : 12 } }}
        title={
          <Space size={8}>
            <DatabaseOutlined />
            <span>分析资料库</span>
            <Tag color="blue">校正 {corrections.filter((c) => c.enabled).length}</Tag>
            <Tag color="cyan">模版 {templates.length}</Tag>
          </Space>
        }
        extra={
          <Space size={4}>
            <Button size="small" type="link" onClick={openCorrLog}>校正记录</Button>
            <Button size="small" onClick={() => setAssetsOpen((v) => !v)}>
              {assetsOpen ? '收起' : '展开'}
            </Button>
          </Space>
        }
      >
        {assetsOpen ? (
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(340px, 1fr))', gap: 20 }}>
            <div>
              <AssetDropzone
                title="真实数据校正上传"
                endpoint="/api/agent/corrections"
                buttonText="上传校正数据"
                onUploaded={loadAssets}
                description="上传实测数据（如统计年鉴、行业实绩），用于替换模型输出中的对应数值。"
                hint="仅影响 AI 智能体的分析与导出结果，不会修改 GCAM-CHINA 模型原数据，也不会在其他栏目覆写既有数据。"
              />
              <div style={{ marginTop: 12 }}>
                <Text strong style={{ fontSize: 12 }}>已上传的校正集</Text>
                <div style={{ marginTop: 6 }}>
                  <CorrectionList
                    items={corrections}
                    onToggle={toggleCorrection}
                    onDelete={deleteCorrection}
                    busy={assetBusy}
                  />
                </div>
              </div>
            </div>
            <div>
              <AssetDropzone
                title="参考输出模版上传"
                endpoint="/api/agent/templates"
                buttonText="上传输出模版"
                onUploaded={loadAssets}
                description="上传历史报告或表格模版，并在报告选项中选用。模版可用于参考结构，也可用于保留原表头填入数据。"
                hint="模版只提供输出形式，数值仍来自查证到的真实数据与校正值。"
              />
              <div style={{ marginTop: 12 }}>
                <Text strong style={{ fontSize: 12 }}>已上传的输出模版</Text>
                <div style={{ marginTop: 6 }}>
                  <TemplateList items={templates} onDelete={deleteTemplateAsset} busy={assetBusy} />
                </div>
              </div>
            </div>
          </div>
        ) : (
          <Text type="secondary" style={{ fontSize: 12 }}>
            {assetsError ? '读取校正集与模版列表失败（不影响继续提问），请稍后刷新重试。' : '上传校正值或报告模版，供生成报告时选用。'}
          </Text>
        )}
      </Card>
      <Card
        size="small"
        styles={{ body: { padding: 0 } }}
        extra={
          <Space size={4}>
            {!chatStatus?.configured && <Link to="/settings">配置模型</Link>}
            <Button size="small" icon={<FileTextOutlined />} onClick={() => setTemplateModal(true)}>
              回答范例 {template?.exists ? <Tag color="green" style={{ marginLeft: 4 }}>已设置</Tag> : null}
            </Button>
            <Button size="small" icon={<ClearOutlined />} onClick={clear} disabled={busy || messages.length === 0}>清空</Button>
          </Space>
        }
        title={<Space><MessageOutlined /><span>对话</span>{status && <Tag color="processing">{status}</Tag>}</Space>}
      >
        <div style={{ padding: '12px 16px', borderBottom: '1px solid #f0f0f0' }}>
          <Space wrap size={[12, 8]}>
            <Space>
              <label htmlFor="agent-basis">数据口径</label>
              <Select<Basis>
                id="agent-basis" value={basis} onChange={setBasis} disabled={busy} style={{ width: 120 }}
                options={Object.entries(BASIS_LABELS).map(([value, label]) => ({ value: value as Basis, label }))}
              />
            </Space>
            <Space>
              <label htmlFor="agent-target-scope">报告范围</label>
              <Select<'confirmed' | 'diagnostic'>
                id="agent-target-scope" value={requireTarget ? 'confirmed' : 'diagnostic'}
                onChange={(value) => setRequireTarget(value === 'confirmed')} disabled={busy} style={{ width: 158 }}
                options={[{ value: 'diagnostic', label: '允许诊断结果' }, { value: 'confirmed', label: '要求目标已确认' }]}
              />
            </Space>
            <Space>
              <label htmlFor="agent-report-template">报告模版</label>
              <Select<string>
                id="agent-report-template" value={templateId} onChange={setTemplateId}
                disabled={busy || assetBusy} style={{ width: 210 }}
                options={[{ value: '', label: '默认格式' }, ...templates.map((item) => ({ value: item.id, label: `${item.name} · ${item.id}` }))]}
              />
            </Space>
          </Space>
          {basis === 'corrected' && !corrections.some((item) => item.enabled) && (
            <div><Text type="secondary">资料库中未显示已启用的校正集。</Text></div>
          )}
        </div>
        <div
          ref={scrollRef}
          style={{ height: 'min(62vh, 620px)', overflowY: 'auto', padding: '16px 20px', background: '#fafbfc' }}
        >
          {messages.length === 0 ? (
            <div style={{ textAlign: 'center', marginTop: 60 }}>
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={<Text type="secondary">试着问一个问题，或点击下方的示例</Text>}
              />
              <div style={{ marginTop: 16, display: 'flex', gap: 8, flexWrap: 'wrap', justifyContent: 'center' }}>
                {SUGGESTIONS.map((s) => (
                  <Button key={s} size="small" disabled={busy || !chatStatus?.configured} onClick={() => send(s)}>
                    {s}
                  </Button>
                ))}
              </div>
            </div>
          ) : (
            messages.map(renderMessage)
          )}
        </div>
        <div style={{ padding: '12px 16px', borderTop: '1px solid #f0f0f0', background: '#fff' }}>
          <Space.Compact style={{ width: '100%' }}>
            <Input.TextArea
              aria-label="报告问题"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onPressEnter={(e) => { if (!e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); send() } }}
              autoSize={{ minRows: 2, maxRows: 6 }}
              placeholder="输入你的问题，例如：四川省电力行业的输入参数有哪些？"
              maxLength={12000}
              disabled={busy}
            />
          </Space.Compact>
          <div style={{ display: 'flex', justifyContent: 'space-between', marginTop: 8 }}>
            <Text type="secondary" style={{ fontSize: 12 }}>Enter 发送，Shift+Enter 换行</Text>
            <Space>
              {busy && <Button icon={<StopOutlined />} danger onClick={stop}>停止</Button>}
              <Button type="primary" icon={<SendOutlined />} loading={busy} disabled={!chatStatus?.configured || !input.trim()} onClick={() => send()}>
                发送
              </Button>
            </Space>
          </div>
        </div>
      </Card>

      <Modal
        open={logModal}
        title="真实数据校正记录"
        onCancel={() => setLogModal(false)}
        footer={null}
        width={780}
      >
        <Paragraph type="secondary">
          每次分析中应用的校正都会记录在此：模型原始值 → 校正值，以及校正集与来源文件。
        </Paragraph>
        <Input.TextArea
          value={corrLog}
          autoSize={{ minRows: 12, maxRows: 24 }}
          readOnly
          style={{ fontFamily: 'Consolas, Monaco, monospace', fontSize: 12 }}
        />
      </Modal>

      <Modal
        open={templateModal}
        title="回答范例模板"
        onCancel={() => setTemplateModal(false)}
        footer={null}
        width={720}
      >
        <Paragraph type="secondary">
          上传一份历史报告作为范例（.md / .txt / .docx），助手会模仿它的章节结构与用语风格来组织回答；数值仍来自当前查证的真实数据。
        </Paragraph>
        <Space style={{ marginBottom: 12 }}>
          <Upload accept=".md,.txt,.docx" showUploadList={false} customRequest={uploadTemplate}>
            <Button icon={<UploadOutlined />}>上传范例</Button>
          </Upload>
          {template?.exists && <Button danger icon={<DeleteOutlined />} onClick={deleteTemplate}>删除</Button>}
          {template?.exists && <Text type="secondary">{template.name} · {fmtSize(template.size || 0)}</Text>}
        </Space>
        <Input.TextArea
          value={template?.content || ''}
          autoSize={{ minRows: 8, maxRows: 20 }}
          placeholder="尚未上传范例。上传后可在此预览内容。"
          readOnly
        />
      </Modal>
    </div>
  )
}
