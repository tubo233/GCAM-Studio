import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  Alert,
  Button,
  Checkbox,
  Drawer,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Switch,
  Table,
  Tooltip,
  message,
} from 'antd'
import {
  ArrowRightOutlined,
  CaretRightFilled,
  CheckCircleOutlined,
  CheckOutlined,
  CodeOutlined,
  ExclamationCircleOutlined,
  InfoCircleOutlined,
  QuestionCircleOutlined,
  UnorderedListOutlined,
  WarningOutlined,
} from '@ant-design/icons'
import { useLocation, useNavigate } from 'react-router-dom'
import InputChanges from '../components/InputChanges'
import PeriodProgress, { periodInfo } from '../components/PeriodProgress'
import { apiGet, apiPost } from '../api'
import { useProfiles } from '../context/ProfileContext'
import { useWorkflowStatus } from '../context/WorkflowStatusContext'
import LogConsole from '../components/LogConsole'
import { StepHeader } from '../components/WorkflowChrome'
import {
  EARLY_END_NO_DB_DETAIL,
  EARLY_END_NO_DB_TITLE,
  EARLY_STOP_NO_DB_NOTE,
  describeRunStatus,
  endedEarlyWithoutResults,
  exitReasonLabel,
  solverAlertDetail,
  solverAlertText,
  toneClass,
} from '../utils/runStatus'
import { fixToPath, issueFixes, splitIssueMessage } from '../utils/fixTargets'
import type { Job, PreflightFix, PreflightIssue, PreflightReport, RunInfo } from '../types'
import CcsStorageDetail, { ccsReminderText } from '../components/CcsStorageDetail'
import '../components/PreflightPanel.css'
import './RunsSolver.css'

type RunMode = 'full' | 'fast' | 'dry'

const SSP_NAMES: Record<string, string> = {
  SSP1: '可持续发展',
  SSP2: '中间路线',
  SSP3: '区域竞争',
  SSP4: '不平等',
  SSP5: '化石燃料驱动',
}

type RunInputs = {
  revision: string
  scenario_name: string
  socioeconomics: string[]
  policies: string[]
  commented_policies: string[]
  find_path: boolean
  target_file: string
  stop_year: string
  preflight?: PreflightReport
  errors?: string[]
  warnings?: string[]
}

function labelWarning(name: string, inputs: RunInputs) {
  const requested = name.match(/SSP([1-5])/i)?.[1]
  const global = inputs.socioeconomics.filter((s) => /^socioeconomics_(CORE|SSP[1-5])\.xml$/i.test(s))
  if (requested && global.length && !global.some((s) => s.toUpperCase() === `SOCIOECONOMICS_SSP${requested}.XML`))
    return `结果名含 SSP${requested}，当前全球社会经济输入为 ${global.join('、')}。`
  return ''
}

function socioLabel(files?: string[]) {
  const names = (files || []).map((file) => String(file).split(/[\\/]/).pop() || '')
  for (const name of names) {
    const match = /^socioeconomics(?:_china)?_(ssp[1-5]|core)\.xml$/i.exec(name)
    if (match) {
      const code = match[1].toUpperCase()
      if (code === 'CORE') return '参考基准'
      return `${code} ${SSP_NAMES[code] || ''}`.trim()
    }
  }
  return files?.length ? names.join('、') : '自定义 / 默认组件'
}

const pad2 = (n: number) => String(n).padStart(2, '0')

function parseDate(value?: string | null) {
  if (!value) return null
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : date
}

function formatWhen(value?: string) {
  const date = parseDate(value)
  if (!date) return ''
  return `${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ${pad2(date.getHours())}:${pad2(date.getMinutes())}`
}

function formatClock(value?: string) {
  const date = parseDate(value)
  return date ? `${pad2(date.getHours())}:${pad2(date.getMinutes())}` : ''
}

function relativeTime(value?: string) {
  const date = parseDate(value)
  if (!date) return ''
  const diff = Date.now() - date.getTime()
  if (diff < 0) return ''
  const minute = 60 * 1000
  if (diff < minute) return '刚刚'
  if (diff < 60 * minute) return `${Math.floor(diff / minute)} 分钟前`
  if (diff < 24 * 60 * minute) return `${Math.floor(diff / (60 * minute))} 小时前`
  return formatWhen(value)
}

function formatDuration(seconds?: number | null) {
  const value = Number(seconds)
  if (seconds == null || !Number.isFinite(value)) return '—'
  const total = Math.max(0, Math.round(value))
  if (total >= 3600) return `${Math.floor(total / 3600)} 时 ${Math.floor((total % 3600) / 60)} 分`
  if (total >= 60) return `${Math.round(total / 60)} 分钟`
  return `${total} 秒`
}

function elapsedSeconds(run: RunInfo) {
  const started = parseDate((run as any).model_started_at || run.created_at)
  if (!started) return undefined
  return Math.max(0, Math.floor((Date.now() - started.getTime()) / 1000))
}

function preflightBasis(report?: PreflightReport | null) {
  if (!report) return ''
  const source = report.source
  const kind =
    source?.kind === 'build' || source?.kind === 'stale-build'
      ? `XML 构建${source.build_id ? ` ${source.build_id}` : ''}${source.stale ? '（已过期）' : ''}`
      : source?.kind === 'baseline'
        ? '基线 XML'
        : source?.kind === 'draft'
          ? '编辑预览'
          : source?.kind === 'rebuild-preview'
            ? '强制重建预览'
            : '本次运行配置'
  const when = relativeTime(report.checked_at)
  return `${kind}${source?.message ? ` · ${source.message}` : ''}${when ? ` · ${when}` : ''}`
}

/** 处理建议的原文：后端可能放在 hint 或 detail 里。 */
function issueHint(issue: PreflightIssue) {
  const raw = issue as PreflightIssue & { hint?: string }
  return raw.hint || issue.detail || ''
}

/** 处理建议：默认只显示前两行，超出时给「展开 / 收起」（设计说明 §7）。 */
function IssueHint({ text }: { text: string }) {
  const [open, setOpen] = useState(false)
  const [clipped, setClipped] = useState(false)
  const ref = useRef<HTMLParagraphElement | null>(null)

  useEffect(() => {
    if (open) return
    const el = ref.current
    if (!el) return
    const measure = () => {
      if (el.scrollHeight - el.clientHeight > 1) setClipped(true)
    }
    measure()
    window.addEventListener('resize', measure)
    return () => window.removeEventListener('resize', measure)
  }, [open, text])

  if (!text) return null
  return (
    <>
      <p ref={ref} className={`pfx-hint${open ? '' : ' pfx-hint--clamp'}`}>
        {text}
      </p>
      {(clipped || open) && (
        <button
          type="button"
          className="pfx-hint__toggle"
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
        >
          {open ? '收起' : '展开'}
        </button>
      )}
    </>
  )
}

/** 「去修改」按钮行：主按钮对应 fixes[0]，其余 fixes 是次要文字按钮（§7）。 */
function IssueFixButtons({ issue }: { issue: PreflightIssue }) {
  const navigate = useNavigate()
  const fixes = issueFixes(issue)
  if (!fixes.length) return null
  const go = (fix: PreflightFix) => {
    const path = fixToPath(fix)
    if (path) navigate(path)
  }
  const [primary, ...others] = fixes
  return (
    <div className="pfx-actions">
      <button type="button" className="pfx-primary" onClick={() => go(primary)}>
        去修改：{primary.label} →
      </button>
      {others.map((fix, index) => (
        <button
          type="button"
          key={`${fix.view}-${index}`}
          className="pfx-link"
          onClick={() => go(fix)}
        >
          {fix.label}
        </button>
      ))}
    </div>
  )
}

/** 提醒项右侧的「去看看」：只在有跳转目标时出现。 */
function ReminderFixButton({ issue }: { issue: PreflightIssue }) {
  const navigate = useNavigate()
  const fix = issueFixes(issue)[0]
  const path = fix ? fixToPath(fix) : ''
  if (!path) return null
  return (
    <button type="button" className="pfx-look" onClick={() => navigate(path)}>
      去看看
    </button>
  )
}

function failureNote(run: RunInfo) {
  const raw = String(run.error || run.result_note || '').trim()
  if (!raw) return ''
  const first = raw.split(/[。\n]/)[0].trim()
  return first.length > 64 ? `${first.slice(0, 64)}…` : first
}

function runModeLabel(run: RunInfo) {
  if (run.status === 'dry-run') return '仅检查配置'
  if (run.validation_only) return '快速验证'
  return '完整运行'
}

function renderLogLine(line: string, index: number) {
  const match = /^\[?(\d{2}:\d{2}:\d{2})\]?\s*(.*)$/.exec(line)
  const active = /开始求解|正在求解/.test(line)
  return (
    <div key={index} className={`gs-runs__log-line${active ? ' gs-runs__log-line--active' : ''}`}>
      {match ? (
        <>
          <span className="gs-runs__log-time">{match[1]}</span>
          {'　'}
          {match[2]}
        </>
      ) : (
        line
      )}
    </div>
  )
}

/** 停止年下拉选项（GCAM-China 模型期，设计稿为下拉框） */
const STOP_YEAR_OPTIONS = [2100, 2090, 2080, 2070, 2060, 2050, 2040, 2035, 2030, 2025].map((y) => ({
  value: y,
  label: String(y),
}))

/** 「连续两期不收敛时自动停止」的说明按钮（单次运行与批量排队共用，B10）。 */
function StopOnNonconvergenceHelp() {
  return (
    <Tooltip
      overlayStyle={{ maxWidth: 320 }}
      title={
        <div className="gs-runs__tip">
          <strong>连续两期不收敛时自动停止</strong>
          <p>GCAM 某个计算期没有求解成功时，会带着这个问题继续往后算，后面的结果通常也不可信。</p>
          <p className="gs-runs__tip-sub">
            勾选后，同一次试算里连续两个计算期都没收敛，就自动停止这次运行，省下后面的时间。
          </p>
          <p className="gs-runs__tip-sub">不勾选也会在运行卡片上提示不收敛，只是不会自动停止。</p>
          <p className="gs-runs__tip-sub">
            {EARLY_STOP_NO_DB_NOTE}GCAM 只在正常算完时写入结果，已算完的年份也查不到。
          </p>
        </div>
      }
    >
      <button type="button" className="gs-runs__help" aria-label="连续两期不收敛时自动停止是什么">
        <QuestionCircleOutlined />
      </button>
    </Tooltip>
  )
}

export default function Runs() {
  const nav = useNavigate()
  const { activeId, active, profiles } = useProfiles()
  const { pendingChanges } = useWorkflowStatus()
  const [form] = Form.useForm()
  const [jobs, setJobs] = useState<Job[]>([])
  const [runs, setRuns] = useState<RunInfo[]>([])
  const location = useLocation()
  const [activeJob, setActiveJob] = useState<string>(location.state?.jobId || '')
  const [drawer, setDrawer] = useState(!!location.state?.jobId)
  const [drawerJobStatus, setDrawerJobStatus] = useState('')
  const [dryJobIds, setDryJobIds] = useState<Record<string, boolean>>({})
  const [runMode, setRunMode] = useState<RunMode>('full')
  const [starting, setStarting] = useState(false)
  const [preview, setPreview] = useState<{ id: string; inputs: RunInputs } | null>(null)
  const [previewError, setPreviewError] = useState('')
  const [liveTail, setLiveTail] = useState<string[]>([])
  const [histScope, setHistScope] = useState<'current' | 'all'>('current')
  const [histPage, setHistPage] = useState(1)
  const inputs = preview?.id === activeId ? preview.inputs : null
  const label = Form.useWatch('scenario_name', form)
  const rebuildRequested = Form.useWatch('rebuild', form)
  const warning = inputs ? labelWarning(label || inputs.scenario_name, inputs) : ''

  const profileNameMap = useMemo(() => {
    const m = new Map<string, string>()
    profiles.forEach((p) => m.set(p.id, p.name))
    return m
  }, [profiles])

  useEffect(() => {
    let current = true
    setPreview(null)
    setPreviewError('')
    form.resetFields()
    if (activeId) {
      apiGet<RunInputs>(`/api/profiles/${activeId}/run-inputs`)
        .then((res) => {
          if (current) setPreview({ id: activeId, inputs: res })
        })
        .catch((e) => {
          if (current) setPreviewError(e.response?.data?.detail || '配置加载失败')
        })
    }
    return () => {
      current = false
    }
  }, [activeId, form])

  useEffect(() => {
    if (inputs?.find_path && runMode === 'fast') {
      setRunMode('full')
    }
  }, [inputs?.find_path, runMode])

  const [batchOpen, setBatchOpen] = useState(false)
  const [batchForm] = Form.useForm()
  const [batchBusy, setBatchBusy] = useState(false)
  const [batchDryRun, setBatchDryRun] = useState(false)
  const [batchChecks, setBatchChecks] = useState<
    Record<string, { inputs?: RunInputs; error?: string }>
  >({})
  const batchProfileIds = Form.useWatch('profiles', batchForm) as string[] | undefined
  const batchIdsKey = (batchProfileIds || []).join(',')

  useEffect(() => {
    if (!batchOpen) return
    const ids = batchProfileIds || []
    const missing = ids.filter((id) => !batchChecks[id])
    if (!missing.length) return
    let live = true
    Promise.all(
      missing.map(async (id) => {
        try {
          return [id, { inputs: await apiGet<RunInputs>(`/api/profiles/${id}/run-inputs`) }] as const
        } catch (e: any) {
          return [id, { error: e.response?.data?.detail || '预检加载失败' }] as const
        }
      }),
    ).then((entries) => {
      if (!live) return
      setBatchChecks((prev) => {
        const next = { ...prev }
        entries.forEach(([id, value]) => {
          next[id] = value
        })
        return next
      })
    })
    return () => {
      live = false
    }
  }, [batchOpen, batchIdsKey, batchChecks])

  const load = async () => {
    const [j, r] = await Promise.all([apiGet<Job[]>('/api/jobs'), apiGet<RunInfo[]>('/api/runs')])
    setJobs(j)
    setRuns(r)
  }

  useEffect(() => {
    load()
    const t = setInterval(() => load().catch(() => {}), 4000)
    return () => clearInterval(t)
  }, [])

  useEffect(() => {
    setHistPage(1)
  }, [histScope, activeId])

  const start = async () => {
    if (!activeId || !inputs) return message.warning('请先选择情景（Profile）')
    const v = await form.validateFields()
    const isDry = runMode === 'dry'
    const isFast = runMode === 'fast'
    if (!isDry && inputs.preflight?.blocking && !rebuildRequested) {
      return message.error(inputs.preflight.errors?.[0]?.message || '输入预检未通过，已阻止正式运行')
    }
    setStarting(true)
    try {
      // Refresh unified preflight with the chosen fast_mode so deterministic
      // errors stop pre-submit while provisional rebuild previews warn clearly.
      if (!isDry) {
        const check = await apiGet<PreflightReport>(`/api/profiles/${activeId}/run-preflight`, {
          fast_mode: isFast,
        })
        setPreview((prev) =>
          prev && prev.id === activeId
            ? {
                ...prev,
                inputs: {
                  ...prev.inputs,
                  preflight: check,
                  errors: check.error_messages || prev.inputs.errors,
                  warnings: check.warning_messages || prev.inputs.warnings,
                },
              }
            : prev,
        )
        if (check.blocking && !rebuildRequested) {
          message.error(check.errors?.[0]?.message || '输入预检未通过，已阻止正式运行')
          return
        }
        if (!check.blocking && check.errors?.length) {
          const ok = await new Promise<boolean>((resolve) => {
            Modal.confirm({
              title: '预览预检发现问题（正式运行将在构建 XML 后再次强校验）',
              width: 620,
              okText: '继续提交校验',
              cancelText: '返回修改',
              content: (
                <Space direction="vertical" size={10} style={{ width: '100%', marginTop: 8 }}>
                  {check.errors.map((issue, idx) => (
                    <Alert
                      key={`${issue.code}-${idx}`}
                      type="warning"
                      showIcon
                      message={issue.message}
                      description={issue.detail}
                    />
                  ))}
                </Space>
              ),
              onOk: () => resolve(true),
              onCancel: () => resolve(false),
            })
          })
          if (!ok) {
            return
          }
        }
      }
      const job = await apiPost<Job>(`/api/profiles/${activeId}/run`, {
        scenario_name: v.scenario_name || undefined,
        config_revision: inputs.revision,
        dry_run: isDry,
        stop_year: runMode === 'full' && !inputs.find_path ? v.stop_year || undefined : undefined,
        rebuild: !!v.rebuild,
        fast_mode: isFast,
        stop_on_nonconvergence: isDry ? undefined : !!v.stop_on_nonconvergence,
      })
      if (isDry) setDryJobIds((prev) => ({ ...prev, [job.id]: true }))
      message.success(isDry ? '已加入仅检查队列（不会求解，将返回完整预检结果）' : '已加入运行队列')
      setActiveJob(job.id)
      setDrawerJobStatus(job.status || '')
      setDrawer(true)
      load()
    } catch (e: any) {
      if (e.response?.data?.code === 'busy') {
        message.warning(e.response?.data?.detail || '系统正忙，请稍后再试')
        return
      }
      const detail = e.response?.data?.detail || '提交失败'
      message.error(detail)
      if (e.response?.status === 409) {
        // The preview is stale; reload so the user sees the current inputs and
        // can review the new preflight report before submitting again.
        setPreview(null)
        const res = await apiGet<RunInputs>(`/api/profiles/${activeId}/run-inputs`)
        setPreview({ id: activeId, inputs: res })
      }
    } finally {
      setStarting(false)
    }
  }

  const startBatch = async () => {
    const v = await batchForm.validateFields()
    const ids: string[] = v.profiles || []
    if (!ids.length) return message.warning('请选择至少一个情景')
    if (!batchDryRun) {
      const pending = ids.filter((id) => !batchChecks[id])
      if (pending.length) return message.warning('正在加载各情景的输入预检，请稍候再提交')
      const checkErrors = ids.filter((id) => batchChecks[id]?.error)
      if (checkErrors.length) {
        return message.error(`以下情景的预检加载失败：${checkErrors.map((id) => profileNameMap.get(id) || id).join('、')}`)
      }
      const blocked = ids.filter((id) => batchChecks[id]?.inputs?.preflight?.blocking)
      if (blocked.length) {
        const names = blocked.map((id) => profileNameMap.get(id) || id).join('、')
        return message.error(`以下情景的输入预检未通过，不能提交正式运行：${names}`)
      }
    }
    setBatchBusy(true)
    let queued = 0
    let busyCount = 0
    const failures: string[] = []
    try {
      for (const id of ids) {
        try {
          const inputs =
            batchChecks[id]?.inputs ||
            (await apiGet<RunInputs>(`/api/profiles/${id}/run-inputs`))
          await apiPost(`/api/profiles/${id}/run`, {
            scenario_name: v.scenario_name || undefined,
            config_revision: inputs.revision,
            stop_year: v.stop_year || undefined,
            dry_run: batchDryRun,
            stop_on_nonconvergence: batchDryRun ? undefined : !!v.stop_on_nonconvergence,
          })
          queued += 1
        } catch (e: any) {
          if (e.response?.data?.code === 'busy') {
            busyCount += 1
            message.warning(e.response?.data?.detail || '系统正忙，请稍后再试')
            continue
          }
          failures.push(`${profileNameMap.get(id) || id}：${e.response?.data?.detail || '提交失败'}`)
        }
      }
      if (queued) {
        message.success(`已排队 ${queued} 个${batchDryRun ? '仅检查' : '运行'}${failures.length ? `，${failures.length} 个失败` : ''}`)
      }
      if (failures.length) {
        message.error(failures.join('；'))
      }
      if (queued || (!failures.length && !busyCount)) setBatchOpen(false)
      load()
    } finally {
      setBatchBusy(false)
    }
  }

  const cancel = async (id: string) => {
    try {
      await apiPost(`/api/jobs/${id}/cancel`)
      message.info('已请求取消')
      load()
    } catch (e: any) {
      if (e.response?.data?.code === 'busy') {
        message.warning(e.response?.data?.detail || '系统正忙，请稍后再试')
        return
      }
      message.error(e.response?.data?.detail || '取消失败')
    }
  }

  const showJob = (job: Job) => {
    setActiveJob(job.id)
    setDrawerJobStatus(job.status)
    setDrawer(true)
  }

  const liveRun =
    runs.find((run) => run.status === 'running') || runs.find((run) => run.status === 'queued')
  const liveJob = liveRun
    ? jobs.find(
        (job) =>
          job.kind === 'run' &&
          (job as any).profile_id === liveRun.profile_id &&
          (job.status === 'running' || job.status === 'queued'),
      )
    : undefined
  const liveInfo = periodInfo(liveRun)
  const liveFindPath = liveRun ? (liveRun.find_path ?? liveRun.inputs?.find_path) : undefined
  const liveStopYear = liveRun?.stop_year ?? liveRun?.calculated_through
  const liveName = liveRun ? profileNameMap.get(liveRun.profile_id) || liveRun.scenario_name || liveRun.profile_id : ''
  const liveRunName = liveRun?.scenario_name || liveRun?.run_id || ''
  const liveJobId = liveJob?.id
  const liveAlert = liveRun?.solver_alert || null

  const jobsRef = useRef<Job[]>([])
  jobsRef.current = jobs

  useEffect(() => {
    setLiveTail([])
    if (!liveJobId) return
    const job = jobsRef.current.find((item) => item.id === liveJobId)
    const after = Math.max(-1, Number((job as any)?.log_count ?? 0) - 4)
    const source = new EventSource(`/api/jobs/${liveJobId}/events?after=${after}`)
    let tail: string[] = []
    let timer: number | undefined
    const flush = () => {
      timer = undefined
      setLiveTail(tail.slice(-3))
    }
    source.onmessage = (event) => {
      try {
        const data = JSON.parse(event.data)
        if (typeof data.line === 'string' && data.line) {
          tail = [...tail, data.line].slice(-3)
          if (timer == null) timer = window.setTimeout(flush, 250)
        }
      } catch {}
    }
    source.addEventListener('done', () => source.close())
    return () => {
      if (timer != null) window.clearTimeout(timer)
      source.close()
    }
  }, [liveJobId])

  const confirmCancelLive = () => {
    if (!liveJob) return
    Modal.confirm({
      title: '取消这次运行？',
      content: '会终止当前的 GCAM 求解进程，已生成的文件会保留。',
      okText: '取消运行',
      okButtonProps: { danger: true },
      cancelText: '继续运行',
      onOk: () => cancel(liveJob.id),
    })
  }

  const openRunLog = (run: RunInfo) => {
    const job = jobs.find((item) => item.result?.run_id === run.run_id)
    if (job) {
      showJob(job)
      return
    }
    message.info('这次运行的日志已不在当前任务队列中')
  }

  const activeJobObj = jobs.find((j) => j.id === activeJob)
  const isRunJobSuccess =
    drawerJobStatus === 'success' &&
    (!activeJobObj || activeJobObj.kind === 'run') &&
    !dryJobIds[activeJob] &&
    activeJobObj?.result?.status !== 'dry-run'
  const completedRunId: string | undefined = activeJobObj?.result?.run_id

  const primaryBtnLabel =
    runMode === 'full' ? '开始完整运行' : runMode === 'fast' ? '开始快速验证' : '仅检查配置'

  const queueJobs = useMemo(
    () =>
      jobs
        .filter((job) => job.status === 'running' || job.status === 'queued')
        .slice()
        .sort((a, b) => {
          const rank = (job: Job) => (job.status === 'running' ? 0 : 1)
          if (rank(a) !== rank(b)) return rank(a) - rank(b)
          return String((a as any).created_at || '').localeCompare(String((b as any).created_at || ''))
        }),
    [jobs],
  )

  const scopedRuns =
    histScope === 'current' ? runs.filter((run) => run.profile_id === activeId) : runs
  const histPageCount = Math.max(1, Math.ceil(scopedRuns.length / 10))
  const histCurrent = Math.min(histPage, histPageCount)
  const pageRuns = scopedRuns.slice((histCurrent - 1) * 10, histCurrent * 10)

  const report = inputs?.preflight || null
  const pfErrors = report?.errors || []
  const pfWarnings = report?.warnings || []
  const pfBlocking = !!report?.blocking
  const pfReminders = pfBlocking ? [] : [...pfErrors, ...pfWarnings]

  const inputsBlocking = !!inputs?.preflight?.blocking
  const startDisabled =
    !inputs || (runMode !== 'dry' && inputsBlocking && !rebuildRequested)
  const blockReason = !inputs
    ? '正在读取运行输入…'
    : runMode !== 'dry' && inputsBlocking && !rebuildRequested
      ? '输入预检未通过，请先修复问题或改用「仅检查配置」'
      : ''
  const footHint =
    blockReason ||
    (runMode === 'dry'
      ? '只生成配置，不调用求解器，也不会替换对照基准。'
      : queueJobs.some((job) => job.status === 'running')
        ? '当前有任务在运行，本次会排在它之后自动开始。'
        : queueJobs.length
          ? '当前有任务在排队，本次会排在它们之后自动开始。'
          : '队列串行执行，避免多个 GCAM 进程同时占满内存。')

  const modes: { id: RunMode; title: string; badge?: string; desc: string; disabled: boolean }[] = [
    {
      id: 'full',
      title: '完整运行',
      badge: '推荐',
      desc: '全时段求解至 2100，生成正式结果数据库。',
      disabled: false,
    },
    {
      id: 'fast',
      title: '快速验证',
      desc: inputs?.find_path
        ? '标准精度试跑至 2025。已开启气候目标搜索，不能快速验证。'
        : '标准精度试跑至 2025，适合快速排查新政策或参数是否报错。',
      disabled: !!inputs?.find_path,
    },
    {
      id: 'dry',
      title: '仅检查配置',
      desc: '不求解，只生成本次实际启用的配置供核对。',
      disabled: false,
    },
  ]

  return (
    <div className="gs-page">
      <StepHeader
        step={3}
        title="检查与运行"
        description="核对改动、选择运行方式；正在运行的任务在这里看进度和日志。"
        extra={
          <button
            type="button"
            className="gs-runs__headbtn"
            onClick={() => {
              setBatchChecks({})
              setBatchDryRun(false)
              batchForm.resetFields()
              setBatchOpen(true)
            }}
          >
            <UnorderedListOutlined style={{ fontSize: 16 }} />
            多情景批量排队
          </button>
        }
      />

      {!activeId && (
        <Alert
          type="warning"
          showIcon
          message="请先在侧栏顶部选择情景，或到情景库新建一个"
          action={
            <Button type="primary" size="small" onClick={() => nav('/profiles')}>
              打开情景库
            </Button>
          }
        />
      )}

      {liveRun && (
        <section className="gs-card gs-card--lg gs-runs__live" aria-labelledby="runs-live-title">
          <div className="gs-runs__live-top">
            <div className="gs-runs__live-main">
              <span className="gs-runs__pill">
                <span className="gs-runs__pill-dot" />
                {liveRun.status === 'queued' ? '排队中' : '正在运行'}
              </span>
              <h2 id="runs-live-title" className="gs-runs__live-name">
                {liveName}
              </h2>
              <span className="gs-runs__live-sub">
                <span className="gs-mono">{liveRunName}</span> ·{' '}
                {liveRun.validation_only ? '快速验证' : '完整运行'}至 {liveStopYear ?? '—'} ·{' '}
                {liveFindPath ? '已开启' : '未开启'}气候目标搜索
                {liveRun.stop_on_nonconvergence ? ' · 不收敛自动停止' : ''}
              </span>
            </div>
            <div className="gs-runs__live-side">
              <div className="gs-runs__stat">
                <span className="gs-runs__stat-label">已用时间</span>
                <span className="gs-runs__stat-value gs-num">
                  {liveRun.status === 'queued' ? '—' : formatDuration(elapsedSeconds(liveRun))}
                </span>
              </div>
              <div className="gs-runs__stat">
                <span className="gs-runs__stat-label">求解进度</span>
                <span className="gs-runs__stat-value gs-num">
                  {liveInfo.total != null ? (
                    <>
                      {liveInfo.completed ?? 0}
                      <span className="gs-runs__stat-sub"> / {liveInfo.total} 期</span>
                    </>
                  ) : (
                    <span className="gs-runs__stat-sub">—</span>
                  )}
                </span>
              </div>
              <div className="gs-runs__live-actions">
                <button
                  type="button"
                  className="gs-runs__hbtn"
                  disabled={!liveJob}
                  onClick={() => {
                    if (liveJob) showJob(liveJob)
                  }}
                >
                  <CodeOutlined />
                  完整日志
                </button>
                <button
                  type="button"
                  className="gs-runs__hbtn gs-runs__hbtn--danger"
                  disabled={!liveJob}
                  onClick={confirmCancelLive}
                >
                  取消运行
                </button>
              </div>
            </div>
          </div>

          {liveAlert && (
            <div
              className={`gs-runs__solver${liveAlert.severity === 'critical' ? ' gs-runs__solver--err' : ''}`}
              role={liveAlert.severity === 'critical' ? 'alert' : 'status'}
            >
              {liveAlert.severity === 'critical' ? (
                <WarningOutlined className="gs-runs__solver-icon" aria-hidden="true" />
              ) : (
                <ExclamationCircleOutlined className="gs-runs__solver-icon" aria-hidden="true" />
              )}
              <div className="gs-runs__solver-body">
                <span className="gs-runs__solver-text">{solverAlertText(liveAlert)}</span>
                {solverAlertDetail(liveAlert) && (
                  <span className="gs-runs__solver-detail">{solverAlertDetail(liveAlert)}</span>
                )}
              </div>
              {liveAlert.severity === 'critical' &&
                (liveRun?.stop_on_nonconvergence ? (
                  <span className="gs-runs__solver-note">
                    已开启「连续两期不收敛时自动停止」，模型会自行停止这次运行。
                  </span>
                ) : (
                  <button
                    type="button"
                    className="gs-runs__solver-cancel"
                    disabled={!liveJob}
                    onClick={confirmCancelLive}
                  >
                    取消运行
                  </button>
                ))}
            </div>
          )}

          <PeriodProgress
            size="lg"
            completed={liveInfo.completed}
            total={liveInfo.total}
            currentYear={liveInfo.currentYear}
            years={liveInfo.years}
            progress={liveJob?.progress}
          />

          <div className="gs-runs__live-bottom">
            <div className="gs-runs__legend">
              <span>
                <span className="gs-runs__swatch gs-runs__swatch--ok" />
                已收敛
              </span>
              <span>
                <span className="gs-runs__swatch gs-runs__swatch--run" />
                正在求解
              </span>
              <span>
                <span className="gs-runs__swatch" />
                待求解
              </span>
            </div>
            {liveTail.length > 0 && (
              <div className="gs-runs__log" aria-label="最新日志">
                {liveTail.map((line, index) => renderLogLine(line, index))}
              </div>
            )}
          </div>
        </section>
      )}

      <div className="gs-runs__cols">
        <section className="gs-card gs-card--lg gs-runs__launch" aria-labelledby="runs-launch-title">
          <div className="gs-runs__launch-head">
            <h2 id="runs-launch-title" className="gs-runs__launch-title">
              启动新运行 · {active?.name || '未选择情景'}
            </h2>
            <p className="gs-runs__launch-desc">以下是本次实际会用到的输入。</p>
          </div>

          {previewError && (
            <Alert
              type="error"
              showIcon
              message={previewError}
              action={
                <Button size="small" onClick={() => nav('/scenario')}>
                  前往情景设定
                </Button>
              }
            />
          )}

          <dl className="gs-runs__dl">
            <div className="gs-runs__dl-cell">
              <dt className="gs-runs__dl-dt">社会经济路线</dt>
              <dd className="gs-runs__dl-dd">{inputs ? socioLabel(inputs.socioeconomics) : '—'}</dd>
            </div>
            <div className="gs-runs__dl-cell">
              <dt className="gs-runs__dl-dt">政策与约束</dt>
              <dd className="gs-runs__dl-dd">{inputs ? `${inputs.policies.length} 项启用` : '—'}</dd>
            </div>
            <div className="gs-runs__dl-cell">
              <dt className="gs-runs__dl-dt">气候目标搜索</dt>
              <dd className="gs-runs__dl-dd">
                {!inputs ? (
                  '—'
                ) : inputs.find_path ? (
                  <>
                    已开启 · <span className="gs-mono">{inputs.target_file || '未指定目标文件'}</span>
                  </>
                ) : (
                  '未开启'
                )}
              </dd>
            </div>
            <div className="gs-runs__dl-cell">
              <dt className="gs-runs__dl-dt">相比上次运行</dt>
              <dd className={`gs-runs__dl-dd${pendingChanges > 0 ? ' gs-runs__dl-dd--warn' : ''}`}>
                {pendingChanges} 项改动
              </dd>
            </div>
          </dl>

          <fieldset className="gs-runs__modes-fieldset">
            <legend className="gs-runs__modes-legend">运行方式</legend>
            <div className="gs-runs__modes">
              {modes.map((mode) => {
                const selected = runMode === mode.id
                return (
                  <button
                    type="button"
                    key={mode.id}
                    aria-pressed={selected}
                    disabled={mode.disabled}
                    className={`gs-runs__mode${selected ? ' gs-runs__mode--on' : ''}`}
                    onClick={() => {
                      if (!mode.disabled) setRunMode(mode.id)
                    }}
                  >
                    <span className="gs-runs__radio" aria-hidden="true" />
                    <span className="gs-runs__mode-body">
                      <span className="gs-runs__mode-title-row">
                        <span className="gs-runs__mode-title">{mode.title}</span>
                        {mode.badge && <span className="gs-runs__mode-badge">{mode.badge}</span>}
                      </span>
                      <span className="gs-runs__mode-desc">{mode.desc}</span>
                    </span>
                  </button>
                )
              })}
            </div>
          </fieldset>

          {warning && (
            <div className="gs-alert-warn" role="status">
              <WarningOutlined className="gs-alert-warn__icon" aria-hidden="true" />
              <span className="gs-alert-warn__body">{warning}</span>
            </div>
          )}

          <Form
            form={form}
            layout="vertical"
            initialValues={{ rebuild: false, stop_on_nonconvergence: false }}
            className="gs-runs__form"
          >
            <div className="gs-runs__fields">
              <Form.Item
                name="scenario_name"
                label="结果名称"
                className="gs-runs__field gs-runs__field--name"
              >
                <Input
                  className="gs-input-mono"
                  style={{ height: 40, borderRadius: 10 }}
                  placeholder={inputs?.scenario_name || '使用情景中的场景名'}
                />
              </Form.Item>
              <Form.Item
                name="stop_year"
                label="停止年"
                className="gs-runs__field gs-runs__field--year"
              >
                <Select
                  allowClear
                  options={STOP_YEAR_OPTIONS}
                  style={{ width: '100%', height: 40 }}
                  disabled={runMode !== 'full' || !!inputs?.find_path}
                  placeholder={
                    inputs?.find_path
                      ? '目标搜索按完整时段'
                      : runMode === 'fast'
                        ? '固定至 2025'
                        : inputs?.stop_year && inputs.stop_year !== '-1'
                          ? `配置：${inputs.stop_year}`
                          : '模型末年'
                  }
                />
              </Form.Item>
              <div className="gs-runs__rebuild gs-runs__rebuild--stop">
                <span className="gs-runs__opt">
                  <Form.Item name="rebuild" valuePropName="checked" noStyle>
                    <Checkbox>强制重建 XML</Checkbox>
                  </Form.Item>
                  <Tooltip
                    overlayStyle={{ maxWidth: 320 }}
                    title={
                      <div className="gs-runs__tip">
                        <strong>强制重建 XML</strong>
                        <p>
                          不复用之前生成好的输入文件，先用 gcamdata 按当前 CSV 数据重新生成全部
                          XML，再开始求解。
                        </p>
                        <p className="gs-runs__tip-sub">
                          适合：手动改过 gcamdata 源数据，或怀疑上次生成的文件不完整、已过期。
                        </p>
                        <p className="gs-runs__tip-sub">
                          平时不用勾：改了参数会自动重建。勾选后耗时明显更长；运行前检查会在重建完成后再做严格检查。
                        </p>
                      </div>
                    }
                  >
                    <button type="button" className="gs-runs__help" aria-label="强制重建 XML 是什么">
                      <QuestionCircleOutlined />
                    </button>
                  </Tooltip>
                </span>
                {runMode !== 'dry' && (
                  <span className="gs-runs__opt">
                    <Form.Item name="stop_on_nonconvergence" valuePropName="checked" noStyle>
                      <Checkbox>连续两期不收敛时自动停止</Checkbox>
                    </Form.Item>
                    <StopOnNonconvergenceHelp />
                    <span className="gs-runs__opt-note">{EARLY_STOP_NO_DB_NOTE}</span>
                  </span>
                )}
              </div>
            </div>
          </Form>

          <div
            className={`gs-runs__pf${pfBlocking ? ' gs-runs__pf--err' : ''}${!report ? ' gs-runs__pf--muted' : ''}${report && !pfBlocking && !pfReminders.length ? ' gs-runs__pf--ok' : ''}`}
            aria-labelledby="runs-preflight-title"
          >
            <div className="gs-runs__pf-head">
              <span id="runs-preflight-title" className="gs-runs__pf-title">
                {!report ? (
                  '运行前检查读取中…'
                ) : pfBlocking ? (
                  <>
                    <WarningOutlined className="gs-runs__pf-warn-icon" aria-hidden="true" />
                    运行前检查发现 {pfErrors.length} 个必须处理的问题
                  </>
                ) : (
                  <>
                    <CheckOutlined className="gs-runs__pf-check" aria-hidden="true" />
                    运行前检查通过
                    {pfReminders.length > 0 && (
                      <>
                        {' · '}
                        <span className="gs-runs__pf-remind">{pfReminders.length} 条提醒</span>
                      </>
                    )}
                  </>
                )}
              </span>
              {report && <span className="gs-runs__pf-basis">依据：{preflightBasis(report)}</span>}
            </div>

            {pfBlocking ? (
              <>
                <div className="pfx-issues" role="alert">
                  {pfErrors.map((issue, index) => {
                    const { title, detail } = splitIssueMessage(issue.message, issueHint(issue))
                    return (
                      <div key={`${issue.code}-${index}`}>
                        <p className="pfx-issue__text pfx-issue__text--title">{title}</p>
                        <IssueHint text={detail} />
                        <IssueFixButtons issue={issue} />
                      </div>
                    )
                  })}
                </div>
                {/* 画板 PreflightFix：必须处理的问题之下，照常列出提醒项和「去看看」 */}
                {pfWarnings.length > 0 && (
                  <ul className="pfx-list">
                    {pfWarnings.map((issue, index) => (
                      <li className="pfx-warn" key={`${issue.code}-${index}`}>
                        <span className="gs-runs__pf-dot" aria-hidden="true" />
                        <span className="pfx-warn__text">{ccsReminderText(issue, report?.ccs_storage)}</span>
                        <ReminderFixButton issue={issue} />
                      </li>
                    ))}
                  </ul>
                )}
              </>
            ) : pfReminders.length > 0 ? (
              <ul className="pfx-list">
                {pfReminders.map((issue, index) => (
                  <li className="pfx-warn" key={`${issue.code}-${index}`}>
                    <span className="gs-runs__pf-dot" aria-hidden="true" />
                    <span className="pfx-warn__text">{ccsReminderText(issue, report?.ccs_storage)}</span>
                    <ReminderFixButton issue={issue} />
                  </li>
                ))}
              </ul>
            ) : null}

            {report && (
              <CcsStorageDetail
                storage={report.ccs_storage}
                alert={[...pfErrors, ...pfWarnings].some((issue) => issue.code === 'ccs_storage_capacity_risk')}
              />
            )}

            <span className="gs-runs__pf-note">
              有「必须处理」的问题时，开始按钮会变灰并写明原因；「仅检查配置」始终可用。
            </span>
          </div>

          <div className="gs-runs__foot">
            <span className="gs-runs__hint">
              <InfoCircleOutlined aria-hidden="true" />
              {footHint}
            </span>
            <Button
              type="primary"
              className="gs-runs__cta"
              icon={<CaretRightFilled />}
              disabled={startDisabled}
              loading={starting}
              onClick={start}
              title={blockReason || undefined}
            >
              {primaryBtnLabel}
            </Button>
          </div>
        </section>

        <aside className="gs-runs__side" aria-label="改动与队列">
          {activeId && (
            <InputChanges
              key={activeId}
              pid={activeId}
              variant="aside"
              footer={
                <button
                  type="button"
                  className="gs-linkbtn gs-runs__changes-link"
                  onClick={() => nav('/scenario')}
                >
                  回到情景设定修改
                </button>
              }
            />
          )}

          <section className="gs-card gs-side-card" aria-labelledby="runs-queue-title">
            <h2 id="runs-queue-title" className="gs-side-title">
              任务队列
            </h2>
            {queueJobs.length ? (
              <ol className="gs-runs__queue">
                {queueJobs.map((job, index) => {
                  const running = job.status === 'running'
                  const title =
                    job.kind === 'run' && (job as any).profile_id
                      ? profileNameMap.get((job as any).profile_id) || job.title
                      : job.title
                  return (
                    <li key={job.id} className={`gs-runs__qitem${running ? ' gs-runs__qitem--run' : ''}`}>
                      <span className="gs-runs__qnum gs-num">{index + 1}</span>
                      <span className="gs-runs__qmain">
                        <span className="gs-runs__qtitle">{title}</span>
                        <span className="gs-runs__qsub">
                          {running
                            ? `运行中 · ${formatClock((job as any).started_at || (job as any).created_at)} 开始`
                            : '排队中'}
                        </span>
                      </span>
                      {!running && (
                        <button
                          type="button"
                          className="gs-linkbtn gs-runs__qremove"
                          onClick={() => cancel(job.id)}
                        >
                          移出
                        </button>
                      )}
                    </li>
                  )
                })}
              </ol>
            ) : (
              <p className="gs-runs__empty">队列是空的</p>
            )}
          </section>
        </aside>
      </div>

      <section className="gs-card gs-card--lg gs-runs__hist" aria-labelledby="runs-hist-title">
        <div className="gs-runs__hist-head">
          <h2 id="runs-hist-title" className="gs-runs__hist-title">
            运行历史
          </h2>
          <div className="gs-runs__seg" role="group" aria-label="筛选运行历史">
            <button
              type="button"
              aria-pressed={histScope === 'current'}
              className={`gs-runs__segbtn${histScope === 'current' ? ' gs-runs__segbtn--on' : ''}`}
              onClick={() => setHistScope('current')}
            >
              当前情景
            </button>
            <button
              type="button"
              aria-pressed={histScope === 'all'}
              className={`gs-runs__segbtn${histScope === 'all' ? ' gs-runs__segbtn--on' : ''}`}
              onClick={() => setHistScope('all')}
            >
              全部情景
            </button>
          </div>
        </div>
        <p className="gs-runs__hist-desc">
          「目标」看气候目标是否确认达成；「用途」决定结果能否写进结论。模型算完但目标没达成的运行也能做诊断查询，只是会一路带着「仅供诊断」标记，包括 AI 智能体报告。
        </p>

        {pageRuns.length ? (
          <div className="gs-tbl-wrap">
            <table className="gs-tbl">
              <thead>
                <tr>
                  <th scope="col">结果名称</th>
                  <th scope="col">方式</th>
                  <th scope="col">运行</th>
                  <th scope="col">目标</th>
                  <th scope="col">用途</th>
                  <th scope="col">求解至</th>
                  <th scope="col">耗时</th>
                  <th scope="col">开始时间</th>
                  <th scope="col">
                    <span className="gs-sr">操作</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {pageRuns.map((run) => {
                  const view = describeRunStatus(run)
                  const failNote =
                    run.status === 'failed' || run.status === 'error' ? failureNote(run) : ''
                  // 「退出原因」（B10）只覆盖自动停止 / 进程异常 / 运行出错三种；
                  // 其余（含 null、正常完成、用户取消）保持原来的失败原因文案。
                  const exitLabel =
                    run.exit_reason === 'nonconvergence_stop' ||
                    run.exit_reason === 'process_exit' ||
                    run.exit_reason === 'run_error'
                      ? exitReasonLabel(run.exit_reason)
                      : ''
                  // 自动停止时后端 error 的首句与退出原因同义，不再重复。
                  const exitDetail = run.exit_reason === 'nonconvergence_stop' ? '' : failNote
                  const note = exitLabel ? `${exitLabel}${exitDetail ? `：${exitDetail}` : ''}` : failNote
                  const alert = run.solver_alert || null
                  const canQuery = run.results_available ?? run.status === 'success'
                  const noDb = !canQuery && endedEarlyWithoutResults(run)
                  const isDryRun = run.status === 'dry-run'
                  const solvedTo = run.calculated_through ?? run.stop_year
                  return (
                    <tr key={run.run_id}>
                      <td>
                        <span className="gs-mono">{run.scenario_name || run.run_id}</span>
                      </td>
                      <td>{runModeLabel(run)}</td>
                      <td>
                        <span
                          className={
                            view.run.tone === 'err'
                              ? 'gs-tone--err gs-runs__cell-text'
                              : view.run.tone === 'run'
                                ? 'gs-tone--run gs-runs__cell-text'
                                : view.run.tone === 'muted'
                                  ? 'gs-tone--muted gs-runs__cell-text'
                                  : 'gs-runs__cell-text'
                          }
                        >
                          {view.run.label}
                          {note ? ` · ${note}` : ''}
                        </span>
                        {alert && (
                          <Tooltip
                            title={
                              <>
                                <div>{solverAlertText(alert)}</div>
                                {solverAlertDetail(alert) && <div>{solverAlertDetail(alert)}</div>}
                              </>
                            }
                          >
                            <span
                              className={`gs-chip ${alert.severity === 'critical' ? 'gs-chip--err' : 'gs-chip--warn'} gs-runs__alert-chip`}
                            >
                              不收敛
                            </span>
                          </Tooltip>
                        )}
                      </td>
                      <td>
                        {view.target ? (
                          <span className={`gs-status ${toneClass(view.target.tone)}`}>
                            <span className="gs-status__dot" />
                            {view.target.label}
                          </span>
                        ) : (
                          <span className="gs-tbl__muted">—</span>
                        )}
                      </td>
                      <td>
                        {view.use ? (
                          view.use.key === 'diagnostic' ? (
                            <Tooltip
                              title={
                                run.result_note ||
                                run.target_error ||
                                '模型已算完，但政策目标搜索未达标，结果仅供诊断'
                              }
                            >
                              <span className={`gs-chip gs-chip--${view.use.tone}`}>{view.use.label}</span>
                            </Tooltip>
                          ) : (
                            <span className={`gs-chip gs-chip--${view.use.tone}`}>{view.use.label}</span>
                          )
                        ) : (
                          <span className="gs-tbl__muted">—</span>
                        )}
                      </td>
                      <td className="gs-num">
                        {solvedTo != null ? (
                          solvedTo
                        ) : (
                          <span className="gs-tbl__muted">—</span>
                        )}
                      </td>
                      <td className="gs-num">{formatDuration(run.elapsed_sec)}</td>
                      <td className="gs-num gs-runs__when">{formatWhen(run.created_at) || '—'}</td>
                      <td>
                        <span className="gs-runs__ops">
                          {isDryRun ? (
                            <button type="button" className="gs-linkbtn" onClick={() => openRunLog(run)}>
                              检查报告
                            </button>
                          ) : (
                            <>
                              {canQuery && (
                                <button
                                  type="button"
                                  className="gs-linkbtn"
                                  onClick={() => nav(`/results?runId=${encodeURIComponent(run.run_id)}`)}
                                >
                                  {view.use?.key === 'diagnostic' ? '诊断查询' : '查看结果'}
                                </button>
                              )}
                              {noDb && (
                                <Tooltip
                                  overlayStyle={{ maxWidth: 320 }}
                                  title={
                                    <div className="gs-runs__tip">
                                      <strong>{EARLY_END_NO_DB_TITLE}</strong>
                                      <p className="gs-runs__tip-sub">{EARLY_END_NO_DB_DETAIL}</p>
                                    </div>
                                  }
                                >
                                  <span
                                    className="gs-runs__nodb"
                                    tabIndex={0}
                                    aria-label={`${EARLY_END_NO_DB_TITLE}。${EARLY_END_NO_DB_DETAIL}`}
                                  >
                                    无结果库
                                  </span>
                                </Tooltip>
                              )}
                              {(canQuery || noDb) && <span className="gs-runs__sep">|</span>}
                              <button
                                type="button"
                                className="gs-linkbtn gs-runs__link-muted"
                                onClick={() => openRunLog(run)}
                              >
                                日志
                              </button>
                            </>
                          )}
                        </span>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="gs-runs__empty">尚无运行记录</p>
        )}

        {histPageCount > 1 && (
          <div className="gs-runs__pager">
            <button
              type="button"
              className="gs-btn-default gs-runs__pagebtn"
              disabled={histCurrent <= 1}
              onClick={() => setHistPage(histCurrent - 1)}
            >
              上一页
            </button>
            <span className="gs-runs__pagetext gs-num">
              第 {histCurrent} / {histPageCount} 页
            </span>
            <button
              type="button"
              className="gs-btn-default gs-runs__pagebtn"
              disabled={histCurrent >= histPageCount}
              onClick={() => setHistPage(histCurrent + 1)}
            >
              下一页
            </button>
          </div>
        )}
      </section>

      <Modal
        title="多情景批量排队（串行运行）"
        open={batchOpen}
        onOk={startBatch}
        confirmLoading={batchBusy}
        onCancel={() => setBatchOpen(false)}
        okText="加入队列"
      >
        <Form form={batchForm} layout="vertical">
          <Form.Item name="profiles" label="选择情景（Profile）" rules={[{ required: true, message: '至少选择一个' }]}>
            <Select
              mode="multiple"
              optionFilterProp="label"
              options={profiles.map((p) => ({
                value: p.id,
                label: `${p.name}${p.overlay_files ? ` · ${p.overlay_files} 改动` : ''}`,
              }))}
            />
          </Form.Item>
          <Form.Item name="scenario_name" label="统一结果名称">
            <Input placeholder="留空使用各情景自身的场景名" />
          </Form.Item>
          <Form.Item name="stop_year" label="停止年（可选，快速试跑）">
            <InputNumber min={2021} max={2100} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item label="运行方式">
            <Space>
              <Switch checked={batchDryRun} onChange={setBatchDryRun} />
              <span>{batchDryRun ? '仅检查配置（不启动 R/GCAM）' : '正式运行（预检不通过的情景会被拦截）'}</span>
            </Space>
          </Form.Item>
          {!batchDryRun && (
            <Form.Item>
              <span className="gs-runs__opt">
                <Form.Item name="stop_on_nonconvergence" valuePropName="checked" noStyle>
                  <Checkbox>连续两期不收敛时自动停止</Checkbox>
                </Form.Item>
                <StopOnNonconvergenceHelp />
                <span className="gs-runs__opt-note">{EARLY_STOP_NO_DB_NOTE}</span>
              </span>
            </Form.Item>
          )}
        </Form>
        {!!batchProfileIds?.length && (
          <Table
            size="small"
            rowKey="id"
            pagination={false}
            dataSource={batchProfileIds.map((id) => ({ id }))}
            columns={[
              {
                title: '情景',
                dataIndex: 'id',
                render: (id: string) => profileNameMap.get(id) || id,
              },
              {
                title: '输入预检',
                render: (_, row) => {
                  const item = batchChecks[row.id]
                  if (!item)
                    return (
                      <span className="gs-status gs-status--muted">
                        <span className="gs-status__dot" />
                        预检中…
                      </span>
                    )
                  if (item.error) {
                    return (
                      <span className="gs-status gs-status--err">
                        <span className="gs-status__dot" />
                        {item.error}
                      </span>
                    )
                  }
                  const report = item.inputs?.preflight
                  if (!report)
                    return (
                      <span className="gs-status gs-status--muted">
                        <span className="gs-status__dot" />
                        无预检结果
                      </span>
                    )
                  if (report.blocking) {
                    return (
                      <span className="gs-status gs-status--err">
                        <span className="gs-status__dot" />
                        有 {report.error_count || report.errors.length} 个错误
                      </span>
                    )
                  }
                  if (report.errors?.length) {
                    return (
                      <span className="gs-status gs-status--warn">
                        <span className="gs-status__dot" />
                        有 {report.errors.length} 个待确认问题
                      </span>
                    )
                  }
                  if (report.warnings?.length) {
                    return (
                      <span className="gs-status gs-status--warn">
                        <span className="gs-status__dot" />
                        {report.warnings.length} 条提示
                      </span>
                    )
                  }
                  return (
                    <span className="gs-status gs-status--ok">
                      <span className="gs-status__dot" />
                      通过
                    </span>
                  )
                },
              },
              {
                title: '问题',
                render: (_, row) => {
                  const item = batchChecks[row.id]
                  const report = item?.inputs?.preflight
                  if (!report) return <span className="gs-tbl__muted">—</span>
                  const messages = [...(report.errors || []), ...(report.warnings || [])].map((i) => i.message)
                  if (!messages.length) return <span className="gs-tbl__muted">—</span>
                  return (
                    <div>
                      {messages.slice(0, 3).map((text, index) => (
                        <div
                          key={index}
                          className={index < (report.errors?.length || 0) ? 'gs-tone--err' : 'gs-tone--warn'}
                          style={{ fontSize: 12 }}
                        >
                          {text}
                        </div>
                      ))}
                      {messages.length > 3 && (
                        <div className="gs-tbl__muted" style={{ fontSize: 12 }}>
                          还有 {messages.length - 3} 条…
                        </div>
                      )}
                    </div>
                  )
                },
              },
            ]}
          />
        )}
      </Modal>

      <Drawer title="实时日志" open={drawer} onClose={() => setDrawer(false)} width={860}>
        {isRunJobSuccess && (
          <Alert
            type="success"
            showIcon
            icon={<CheckCircleOutlined />}
            style={{ marginBottom: 12 }}
            message="运行已完成！数据库已就绪，可立即查询指标与可视化对比。"
            action={
              <Button
                type="primary"
                size="small"
                icon={<ArrowRightOutlined />}
                iconPosition="end"
                onClick={() => {
                  setDrawer(false)
                  nav(completedRunId ? `/results?runId=${encodeURIComponent(completedRunId)}` : '/results')
                }}
              >
                运行已完成！前往 ④ 结果与对比 →
              </Button>
            }
          />
        )}
        <LogConsole
          jobId={drawer ? activeJob : undefined}
          height={540}
          onStatusChange={(nextStatus) => {
            setDrawerJobStatus(nextStatus)
            if (['success', 'failed', 'cancelled'].includes(nextStatus)) {
              load().catch(() => {})
            }
          }}
        />
      </Drawer>
    </div>
  )
}
