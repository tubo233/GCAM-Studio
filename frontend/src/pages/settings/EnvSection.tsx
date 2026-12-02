import React, { useEffect, useRef, useState } from 'react'
import { message } from 'antd'
import { apiGet, apiPost, fmtSize } from '../../api'
import type { EnvDetect, EnvDownloadArtifact, EnvJob, EnvToolCandidate, EnvVcRuntime } from '../../types'
import PathBrowser from './PathBrowser'
import {
  CheckMark,
  Note,
  Status,
  UNSUPPORTED_TEXT,
  errorText,
  fmtSpeed,
  isBusy,
  isUnsupported,
  phaseLabel,
  samePath,
  sourceLabel,
  type InlineNoteState,
  type NoteTone,
} from './shared'

type ComponentKey = 'gcam' | 'java' | 'r'

type PickerState = {
  mode: 'folder' | 'file'
  title: string
  initial: string
  onSelect: (path: string) => void
}

interface Props {
  settings: any
  health: any
  detect: EnvDetect | null
  detectUnsupported: boolean
  detectError: string
  canEdit: boolean
  onPutSettings: (patch: any) => Promise<any>
  onReloadDetect: () => void
  onAfterJob: () => void
}

const COMPONENT_LABELS: Record<string, string> = { gcam: 'GCAM-China', java: 'Java', r: 'R' }

const FAILED_REASONS: Record<string, string> = {
  binary_unavailable: '没有匹配的 Windows 二进制包',
  version_mismatch: '锁定版本与可用版本不一致',
  install_failed: '安装失败',
}

function candidateTitle(candidate: EnvToolCandidate): string {
  const parts = [
    candidate.version || '',
    candidate.bits ? `${candidate.bits} 位` : '',
    candidate.vendor || '',
  ].filter(Boolean)
  return parts.length ? parts.join(' · ') : '版本未知'
}

function componentOfJob(job: EnvJob): string {
  const direct = job?.download?.component
  if (direct) return direct
  const title = String(job?.title ?? '')
  if (/java/i.test(title)) return 'java'
  if (/gcam/i.test(title)) return 'gcam'
  if (/rscript|(^|\s)R(\s|$)|R 4/i.test(title)) return 'r'
  return ''
}

function JobProgress({ job, component }: { job: EnvJob; component?: string }) {
  const resolved = component || componentOfJob(job)
  const label = COMPONENT_LABELS[resolved] || '组件'
  const download = job.download || {}
  const active = job.status === 'running' || job.status === 'queued'
  const progress = typeof job.progress === 'number' ? job.progress : 0
  const percent = Math.round(Math.max(0, Math.min(1, progress)) * 100)
  const result = job.result || {}
  const partial = result?.outcome === 'partial'
  const failed = Array.isArray(result?.packages?.failed) ? result.packages.failed : []
  const logs = Array.isArray(job.logs) ? job.logs.slice(-6) : []
  const sizeText = (() => {
    const received = download.bytes_received
    const total = download.bytes_total
    if (received == null && total == null) return ''
    if (received != null && total != null) return `${fmtSize(received)} / ${fmtSize(total)}`
    if (received != null) return `已下载 ${fmtSize(received)}`
    return `总大小 ${fmtSize(total as number)}`
  })()
  const speed = fmtSpeed(download.speed_bps)

  if (active) {
    return (
      <div className="gs-set-progress" aria-live="polite">
        <div className="gs-set-progress__head">
          <Status tone="run">
            {resolved ? `${label} · ${phaseLabel(download.phase) || '准备中'}` : phaseLabel(download.phase) || '准备中'}
          </Status>
          <span className="gs-set-progress__percent gs-num">{percent}%</span>
        </div>
        <div className="gs-set-progress__track">
          <span className="gs-set-progress__bar" style={{ width: `${percent}%` }} />
        </div>
        {(sizeText || speed) && (
          <div className="gs-set-progress__meta gs-num">
            {sizeText}
            {sizeText && speed ? ' · ' : ''}
            {speed}
          </div>
        )}
        {download.source_id && (
          <div className="gs-set-progress__meta">当前来源：{sourceLabel(download.source_id)}</div>
        )}
        {logs.length > 0 && (
          <div className="gs-set-logs gs-mono">
            {logs.map((line, index) => (
              <span key={`${index}-${line}`}>{line}</span>
            ))}
          </div>
        )}
        <CancelRow job={job} />
      </div>
    )
  }

  return (
    <div className="gs-set-progress gs-set-progress--done" aria-live="polite">
      {job.status === 'success' && !partial && (
        <Note tone="ok">
          {`${label} 已就绪。`}
          {result?.activated ? '已切换为当前使用。' : ''}
        </Note>
      )}
      {job.status === 'success' && partial && (
        <Note tone="warn">
          <div>R 已安装，部分依赖未就绪</div>
          {failed.length > 0 && (
            <ul className="gs-set-failed-list">
              {failed.map((item: any, index: number) => (
                <li key={`${item?.name || index}`}>
                  {item?.name || '依赖包'}
                  {item?.version ? ` ${item.version}` : ''}：
                  {FAILED_REASONS[String(item?.reason || '')] || item?.reason || '安装失败'}
                </li>
              ))}
            </ul>
          )}
        </Note>
      )}
      {job.status === 'failed' && (
        <Note tone="err">
          <div>{job.error || `${label} 下载安装失败。`}</div>
          {(job.error_code || download.error_code) && (
            <div className="gs-set-progress__code gs-mono">{job.error_code || download.error_code}</div>
          )}
        </Note>
      )}
      {job.status === 'cancelled' && <Note tone="muted">任务已取消。</Note>}
    </div>
  )
}

function CancelRow({ job }: { job: EnvJob }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<InlineNoteState>(null)

  const cancel = async () => {
    setBusy(true)
    setError(null)
    try {
      await apiPost(`/api/jobs/${job.id}/cancel`)
    } catch (err) {
      setError({
        text: errorText(err, '取消任务失败'),
        tone: isBusy(err) ? 'warn' : isUnsupported(err) ? 'muted' : 'err',
      })
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="gs-set-progress__actions">
      <button type="button" className="gs-set-btn" onClick={cancel} disabled={busy}>
        {busy ? '正在取消…' : '取消'}
      </button>
      {error && <Note tone={error.tone}>{error.text}</Note>}
    </div>
  )
}

function VcItem({ runtime }: { runtime?: EnvVcRuntime }) {
  const status = runtime?.status
  const state = status === 'installed' ? 'ok' : status === 'missing' ? 'err' : 'muted'
  const suffix =
    status === 'installed'
      ? ''
      : status === 'missing'
        ? '缺失'
        : `无法确认${runtime?.message ? `（${runtime.message}）` : ''}`
  return (
    <span className={`gs-set-check gs-set-check--${state}`}>
      <CheckMark state={state} />
      <span>VC++ 2015+ 运行库（64 位）</span>
      {suffix && <span className={`gs-set-check__state gs-set-check__state--${state}`}>{` · ${suffix}`}</span>}
    </span>
  )
}

function CheckItem({ label, ok }: { label: string; ok?: boolean }) {
  const state = ok === true ? 'ok' : ok === false ? 'err' : 'muted'
  const suffix = ok === false ? '缺失' : ok === undefined ? '无法确认' : ''
  return (
    <span className={`gs-set-check gs-set-check--${state}`}>
      <CheckMark state={state} />
      <span>{label}</span>
      {suffix && <span className={`gs-set-check__state gs-set-check__state--${state}`}>{` · ${suffix}`}</span>}
    </span>
  )
}

export default function EnvSection({
  settings,
  health,
  detect,
  detectUnsupported,
  detectError,
  canEdit,
  onPutSettings,
  onReloadDetect,
  onAfterJob,
}: Props) {
  const [picker, setPicker] = useState<PickerState | null>(null)
  const [gcamOpen, setGcamOpen] = useState(true)
  const [javaOpen, setJavaOpen] = useState(true)
  const [rOpen, setROpen] = useState(false)
  const [javaDownloadOpen, setJavaDownloadOpen] = useState(false)
  const [rDownloadOpen, setRDownloadOpen] = useState(false)
  const [targets, setTargets] = useState<Record<string, string>>({ gcam: '', java: '', r: '' })
  const [activate, setActivate] = useState({ gcam: false, java: false, r: false })
  const [restorePackages, setRestorePackages] = useState(true)
  const [busy, setBusy] = useState<string | null>(null)
  const [pathBusy, setPathBusy] = useState<string | null>(null)
  const [errors, setErrors] = useState<Record<string, InlineNoteState>>({})
  const [jobs, setJobs] = useState<Record<string, EnvJob>>({})
  const [jobComponents, setJobComponents] = useState<Record<string, string>>({})
  const doneRef = useRef<Set<string>>(new Set())

  const downloads = detect?.downloads ?? []
  const artifactOf = (component: string) => downloads.find((item) => item.component === component)

  const rMissing = !!health && health.rscript_ok === false
  const rOk = health?.rscript_ok === true

  useEffect(() => {
    setTargets((prev) => {
      const next = { ...prev }
      downloads.forEach((item) => {
        if (!next[item.component]) next[item.component] = item.default_target_dir || ''
      })
      return next
    })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [detect])

  useEffect(() => {
    if (rMissing) setROpen(true)
  }, [rMissing])

  // 接上页面打开前已经在跑的下载任务。
  useEffect(() => {
    let live = true
    apiGet<EnvJob[]>('/api/jobs')
      .then((list) => {
        if (!live || !Array.isArray(list)) return
        const running = list.filter(
          (job) => job.kind === 'env_download' && (job.status === 'running' || job.status === 'queued'),
        )
        if (!running.length) return
        setJobs((prev) => {
          const next = { ...prev }
          running.forEach((job) => {
            next[job.id] = job
          })
          return next
        })
        setJobComponents((prev) => {
          const next = { ...prev }
          running.forEach((job) => {
            next[job.id] = componentOfJob(job)
          })
          return next
        })
        if (running.some((job) => componentOfJob(job) === 'gcam')) setGcamOpen(true)
        if (running.some((job) => componentOfJob(job) === 'java')) {
          setJavaOpen(true)
          setJavaDownloadOpen(true)
        }
        if (running.some((job) => componentOfJob(job) === 'r')) {
          setROpen(true)
          setRDownloadOpen(true)
        }
      })
      .catch(() => {})
    return () => {
      live = false
    }
  }, [])

  const activeIds = Object.values(jobs)
    .filter((job) => job.status === 'running' || job.status === 'queued')
    .map((job) => job.id)
    .sort()
  const activeKey = activeIds.join(',')

  useEffect(() => {
    if (!activeKey) return
    let live = true
    const tick = async () => {
      const details = await Promise.all(
        activeKey
          .split(',')
          .filter(Boolean)
          .map((id) => apiGet<EnvJob>(`/api/jobs/${id}`, { include_logs: true }).catch(() => null)),
      )
      if (!live) return
      let finished = false
      details.forEach((job) => {
        if (!job?.id) return
        if (['success', 'failed', 'cancelled'].includes(String(job.status)) && !doneRef.current.has(job.id)) {
          doneRef.current.add(job.id)
          finished = true
        }
      })
      setJobs((prev) => {
        const next = { ...prev }
        details.forEach((job) => {
          if (job?.id) next[job.id] = job
        })
        return next
      })
      if (finished) onAfterJob()
    }
    void tick()
    const timer = setInterval(tick, 1500)
    return () => {
      live = false
      clearInterval(timer)
    }
    // 任务集合变化时重启轮询；onAfterJob 由父级保持稳定。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeKey])

  const jobIdKey = Object.keys(jobs).join(',')
  useEffect(() => {
    const components = Object.values(jobs).map((job) => jobComponents[job.id] || componentOfJob(job))
    if (components.includes('gcam')) setGcamOpen(true)
    if (components.includes('java')) {
      setJavaOpen(true)
      setJavaDownloadOpen(true)
    }
    if (components.includes('r')) {
      setROpen(true)
      setRDownloadOpen(true)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jobIdKey])

  const jobsFor = (component: string) =>
    Object.values(jobs).filter((job) => (jobComponents[job.id] || componentOfJob(job)) === component)

  const setError = (key: string, value: InlineNoteState) =>
    setErrors((prev) => ({ ...prev, [key]: value }))

  const changePath = async (component: ComponentKey, path: string) => {
    const key = component === 'gcam' ? 'gcam_root' : component === 'java' ? 'java' : 'rscript'
    setPathBusy(component)
    setError(component, null)
    try {
      await onPutSettings({ [key]: path })
      onReloadDetect()
      message.success(
        component === 'gcam' ? '已切换模型目录' : component === 'java' ? '已切换 Java' : '已切换 R',
      )
    } catch (err) {
      setError(component, {
        text: errorText(err, '保存路径失败'),
        tone: isBusy(err) ? 'warn' : isUnsupported(err) ? 'muted' : 'err',
      })
    } finally {
      setPathBusy(null)
    }
  }

  const selectCandidate = (component: 'java' | 'r', candidate: EnvToolCandidate) => {
    if (!canEdit || candidate.usable === false) return
    const current = component === 'java' ? settings?.java : settings?.rscript
    if (candidate.selected || samePath(candidate.path, current)) return
    void changePath(component, candidate.path)
  }

  const startDownload = async (component: ComponentKey) => {
    const artifact = artifactOf(component)
    if (!artifact) return
    const body: Record<string, any> = {
      artifact_id: artifact.artifact_id,
      activate: activate[component],
    }
    const target = (targets[component] || '').trim()
    if (target) body.target_dir = target
    if (component === 'r') body.restore_packages = restorePackages

    setBusy(component)
    setError(component, null)
    try {
      const job = await apiPost<EnvJob>('/api/env/download', body)
      if (job?.id) {
        doneRef.current.delete(job.id)
        setJobComponents((prev) => ({ ...prev, [job.id]: component }))
        setJobs((prev) => ({ ...prev, [job.id]: job }))
      }
    } catch (err) {
      setError(component, {
        text: isUnsupported(err) ? UNSUPPORTED_TEXT : errorText(err, '提交下载任务失败'),
        tone: isUnsupported(err) ? 'muted' : isBusy(err) ? 'warn' : 'err',
      })
    } finally {
      setBusy(null)
    }
  }

  const openFolder = (title: string, initial: string, onSelect: (path: string) => void) => {
    setPicker({ mode: 'folder', title, initial, onSelect })
  }

  const openFile = (title: string, initial: string, onSelect: (path: string) => void) => {
    setPicker({ mode: 'file', title, initial, onSelect })
  }

  const renderCandidates = (component: 'java' | 'r', list: EnvToolCandidate[], current: string) => {
    if (!list.length) {
      return (
        <span className="gs-set-help">
          {`没有自动找到 ${component === 'java' ? 'Java' : 'R'}，可以手动选择${component === 'java' ? ' java.exe' : ' Rscript.exe'}。`}
        </span>
      )
    }
    return (
      <div className="gs-set-radio-list" role="radiogroup" aria-label={component === 'java' ? '选择 Java' : '选择 R'}>
        {list.map((candidate) => {
          const selected = candidate.selected === true || samePath(candidate.path, current)
          const usable = candidate.usable !== false
          return (
            <label
              key={candidate.path}
              className={`gs-set-radio${selected ? ' gs-set-radio--on' : ''}${usable ? '' : ' gs-set-radio--off'}`}
            >
              <input
                type="radio"
                className="gs-set-radio__input"
                name={`gs-set-${component}`}
                checked={selected}
                disabled={!usable || !canEdit || !!pathBusy}
                onChange={() => selectCandidate(component, candidate)}
              />
              <span className="gs-set-radio__main">
                <span className={`gs-set-radio__title${selected ? ' gs-set-radio__title--on' : ''}`}>
                  {candidateTitle(candidate)}
                </span>
                <span className="gs-set-radio__path gs-mono">{candidate.path}</span>
                {!!candidate.sources?.length && (
                  <span className="gs-set-radio__sources">
                    来源：{candidate.sources.map((source) => sourceLabel(source)).join('、')}
                  </span>
                )}
              </span>
              {usable ? (
                <span className={`gs-set-radio__status${selected ? ' gs-set-radio__status--on' : ' gs-set-radio__status--ok'}`}>
                  {selected ? '使用中' : '可用'}
                </span>
              ) : (
                <span className="gs-set-radio__status gs-set-radio__status--off" title={candidate.message || ''}>
                  {candidate.message ? `不可用 · ${candidate.message}` : '不可用'}
                </span>
              )}
            </label>
          )
        })}
      </div>
    )
  }

  const downloadNote = (artifact: EnvDownloadArtifact) => {
    const parts: string[] = []
    if (artifact.archive_bytes != null) parts.push(`约 ${fmtSize(artifact.archive_bytes)} 下载`)
    if (artifact.unpacked_bytes_estimate != null) parts.push(`解压后约 ${fmtSize(artifact.unpacked_bytes_estimate)}`)
    return `${parts.length ? `${parts.join('，')}；` : ''}原来的模型目录不会删除。`
  }

  const renderDownloadForm = (component: ComponentKey) => {
    const artifact = artifactOf(component)
    const missingText =
      component === 'gcam'
        ? '暂时没有可校验的下载包，请手动选择已解压的模型目录。'
        : component === 'java'
          ? '暂时没有可校验的安装包，请手动选择已安装的 Java。'
          : '暂时没有可校验的安装包，请手动选择已安装的 R。'
    if (!artifact) {
      return <Note tone="muted">{detectUnsupported ? UNSUPPORTED_TEXT : missingText}</Note>
    }
    if (!artifact.available) {
      return <Note tone="muted">{artifact.reason || missingText}</Note>
    }

    const targetLabel = component === 'gcam' ? '解压到' : '安装目录'
    const version = artifact.version || ''
    const downloading = jobsFor(component).some(
      (job) => job.status === 'running' || job.status === 'queued',
    )

    return (
      <>
        {component !== 'gcam' && (
          <div className="gs-set-download-title">
            {component === 'java' ? `下载 Microsoft JDK ${version}` : `下载 R ${version}`}
          </div>
        )}
        <div className="gs-set-field-row">
          {component !== 'java' && (
            <div className="gs-set-field-col gs-set-field-col--ver">
              <label className="gs-set-label">版本</label>
              <select className="gs-set-field" value={version} disabled>
                <option value={version}>{version || '—'}</option>
              </select>
            </div>
          )}
          <div className={`gs-set-field-col ${component === 'java' ? 'gs-set-field-col--full' : 'gs-set-field-col--grow'}`}>
            <label className="gs-set-label">{targetLabel}</label>
            <div className="gs-set-inline">
              <input
                className="gs-set-field gs-set-field--mono"
                value={targets[component] || ''}
                disabled={!canEdit}
                onChange={(event) =>
                  setTargets((prev) => ({ ...prev, [component]: event.target.value }))
                }
              />
              <button
                type="button"
                className="gs-set-btn gs-set-btn--lg"
                disabled={!canEdit}
                onClick={() =>
                  openFolder(
                    component === 'gcam' ? '选择模型解压目录' : component === 'java' ? '选择 Java 安装目录' : '选择 R 安装目录',
                    targets[component] || '',
                    (path) => setTargets((prev) => ({ ...prev, [component]: path })),
                  )
                }
              >
                浏览…
              </button>
            </div>
          </div>
        </div>

        {component === 'gcam' && (
          <label className="gs-set-check-line">
            <input
              type="checkbox"
              checked={activate.gcam}
              disabled={!canEdit}
              onChange={(event) => setActivate((prev) => ({ ...prev, gcam: event.target.checked }))}
            />
            解压完成后，把模型目录切换到这里
          </label>
        )}
        {component === 'java' && (
          <label className="gs-set-check-line">
            <input
              type="checkbox"
              checked={activate.java}
              disabled={!canEdit}
              onChange={(event) => setActivate((prev) => ({ ...prev, java: event.target.checked }))}
            />
            安装后切换到这个 Java
          </label>
        )}
        {component === 'r' && (
          <>
            <label className="gs-set-check-line">
              <input
                type="checkbox"
                checked={restorePackages}
                disabled={!canEdit}
                onChange={(event) => setRestorePackages(event.target.checked)}
              />
              安装后按 renv.lock 补装依赖包
            </label>
            <label className="gs-set-check-line">
              <input
                type="checkbox"
                checked={activate.r}
                disabled={!canEdit}
                onChange={(event) => setActivate((prev) => ({ ...prev, r: event.target.checked }))}
              />
              安装后切换到这个 R
            </label>
          </>
        )}

        <div className="gs-set-download-foot">
          <span className="gs-set-download-note">
            {component === 'gcam'
              ? downloadNote(artifact)
              : component === 'r'
                ? '下载后校验 SHA-256，安装完成后按 renv.lock 补齐依赖包。'
                : '下载后校验 SHA-256。'}
          </span>
          <button
            type="button"
            className="gs-set-btn gs-set-btn--primary"
            disabled={!canEdit || busy === component || downloading}
            onClick={() => startDownload(component)}
          >
            {downloading
              ? '正在下载…'
              : busy === component
                ? '正在提交…'
                : component === 'gcam'
                  ? '下载并解压'
                  : '下载并安装'}
          </button>
        </div>
      </>
    )
  }

  const renderJobs = (component: string) => {
    const list = jobsFor(component)
    if (!list.length) return null
    return (
      <div className="gs-set-jobs">
        {list.map((job) => (
          <JobProgress key={job.id} job={job} component={component} />
        ))}
      </div>
    )
  }

  const gcamUsable = detect ? detect.gcam?.usable : health?.gcam_root_exists
  const gcamTone: NoteTone = gcamUsable === true ? 'ok' : gcamUsable === false ? 'err' : 'muted'
  const gcamLabel = gcamUsable === true ? '可用' : gcamUsable === false ? '不可用' : '无法确认'
  const gcamPath = settings?.gcam_root || detect?.gcam?.root || ''
  const gcamChecks = detect?.gcam?.checks
  const gcamExeOk = detect?.gcam ? gcamChecks?.exe : health?.gcam_exe_exists
  const gcamBaselineOk = detect?.gcam ? gcamChecks?.baseline_xml : undefined
  const gcamModelInterfaceOk = detect?.gcam ? gcamChecks?.model_interface : health?.model_interface_exists

  const javaOk = health?.java_ok === true
  const javaTone: NoteTone = health ? (javaOk ? 'ok' : 'err') : 'muted'
  const javaLabel = health ? (javaOk ? '已就绪' : '不可用') : '无法确认'
  const javaMeta = [health?.java_message, '需要 64 位 Java 8 或更高版本'].filter(Boolean).join(' · ')
  const javaPath = settings?.java || ''

  const rTone: NoteTone = health ? (rOk ? 'ok' : 'warn') : 'muted'
  const rLabel = health ? (rOk ? '已就绪' : '未检测到') : '无法确认'
  const rVersionStatus = health?.r_version_status
  const rStatusTone: NoteTone =
    rVersionStatus === 'compatible' ? 'ok' : rVersionStatus === 'warning' ? 'warn' : 'muted'
  const rStatusLabel =
    rVersionStatus === 'compatible'
      ? '版本匹配'
      : rVersionStatus === 'warning'
        ? '主次版本不同，可以使用，但重建数据时可能有差异'
        : '无法判断'
  const rVersionLine = `当前 R ${health?.r_version || '未检测到'}，推荐 ${health?.r_recommended || detect?.r_recommended || '4.4.0'}（依据 renv.lock）`
  const rPath = settings?.rscript || ''
  const packages = detect?.packages
  const packagesText = packages
    ? `依赖包：${[
        packages.locked != null ? `${packages.locked} 个锁定` : '',
        packages.checked === false ? '未检查' : packages.missing != null ? `缺 ${packages.missing} 个` : '已检查',
      ]
        .filter(Boolean)
        .join(' · ')}`
    : ''

  const javaArtifact = artifactOf('java')
  const rArtifact = artifactOf('r')
  const rBlockOpen = rOpen || rMissing || jobsFor('r').length > 0

  return (
    <section id="env" aria-labelledby="gs-set-env-title" className="gs-card gs-card--lg gs-set-section gs-set-section--env">
      <div className="gs-set-section__head">
        <h2 id="gs-set-env-title" className="gs-set-section__title">运行环境</h2>
        <span className="gs-set-section__hint">推荐版本与这台电脑当前使用的版本一致</span>
      </div>

      {detectUnsupported && <Note tone="muted">{UNSUPPORTED_TEXT}</Note>}
      {detectError && <Note tone="err">{detectError}</Note>}

      {/* GCAM-China */}
      <div className="gs-set-row">
        <div className="gs-set-row__head">
          <span className="gs-set-icon">GCAM</span>
          <div className="gs-set-row__body">
            <div className="gs-set-row__title">
              <span>GCAM-China 模型</span>
              <Status tone={gcamTone}>{gcamLabel}</Status>
            </div>
            <span className="gs-set-row__path gs-mono">{gcamPath || '未设置模型目录'}</span>
          </div>
          <div className="gs-set-actions">
            <button
              type="button"
              className="gs-set-btn"
              disabled={!canEdit || pathBusy === 'gcam'}
              onClick={() =>
                openFolder('选择 GCAM-China 模型根目录', gcamPath, (path) => void changePath('gcam', path))
              }
            >
              选择目录…
            </button>
            <button
              type="button"
              className="gs-set-btn"
              aria-expanded={gcamOpen}
              onClick={() => setGcamOpen((open) => !open)}
            >
              下载 GCAM-China
            </button>
          </div>
        </div>

        {errors.gcam && <Note tone={errors.gcam.tone}>{errors.gcam.text}</Note>}

        {gcamOpen && <div className="gs-set-panel">{renderDownloadForm('gcam')}</div>}
        {renderJobs('gcam')}

        {health && (
          <div className="gs-set-checks">
            <CheckItem label="gcam.exe" ok={gcamExeOk} />
            <CheckItem label="基线 XML" ok={gcamBaselineOk} />
            <CheckItem label="ModelInterface.jar" ok={gcamModelInterfaceOk} />
            <VcItem runtime={detect?.vc_runtime} />
          </div>
        )}
      </div>

      {/* Java */}
      <div className="gs-set-row">
        <div className="gs-set-row__head">
          <span className="gs-set-icon">Java</span>
          <div className="gs-set-row__body">
            <div className="gs-set-row__title">
              <span>Java（64 位 JDK）</span>
              <Status tone={javaTone}>{javaLabel}</Status>
            </div>
            <span className="gs-set-row__meta">{javaMeta}</span>
            <span className="gs-set-row__path gs-mono">{javaPath || '未设置 java.exe'}</span>
          </div>
          <div className="gs-set-actions">
            <button
              type="button"
              className="gs-set-btn"
              aria-expanded={javaOpen}
              onClick={() => setJavaOpen((open) => !open)}
            >
              {detect?.java?.length ? `自动检测 · 找到 ${detect.java.length} 个` : '自动检测'}
            </button>
            <button
              type="button"
              className="gs-set-btn"
              disabled={!canEdit || pathBusy === 'java'}
              onClick={() =>
                openFile('选择 java.exe', javaPath, (path) => void changePath('java', path))
              }
            >
              选择路径
            </button>
          </div>
        </div>

        {errors.java && <Note tone={errors.java.tone}>{errors.java.text}</Note>}

        {javaOpen && (
          <div className="gs-set-expanded">
            {detectUnsupported ? (
              <Note tone="muted">{UNSUPPORTED_TEXT}</Note>
            ) : (
              <>
                {renderCandidates('java', detect?.java ?? [], settings?.java || '')}
                <span className="gs-set-help">
                  检测范围：JAVA_HOME、PATH、注册表，以及 Program Files 等常用目录。
                </span>
                <div className="gs-set-expanded__actions">
                  <button
                    type="button"
                    className="gs-set-linkbtn"
                    disabled={!canEdit || pathBusy === 'java'}
                    onClick={() =>
                      openFile('选择 java.exe', javaPath, (path) => void changePath('java', path))
                    }
                  >
                    手动选择 java.exe…
                  </button>
                  {javaArtifact ? (
                    javaArtifact.available ? (
                      <button
                        type="button"
                        className="gs-set-linkbtn"
                        onClick={() => setJavaDownloadOpen((open) => !open)}
                      >
                        {javaDownloadOpen
                          ? '收起下载'
                          : `下载 Microsoft JDK ${javaArtifact.version || ''}…`}
                      </button>
                    ) : (
                      <span className="gs-set-help">
                        {javaArtifact.reason || '暂时没有可校验的安装包，请手动选择已安装的 Java。'}
                      </span>
                    )
                  ) : detect && !detectUnsupported ? (
                    <span className="gs-set-help">暂时没有可校验的安装包，请手动选择已安装的 Java。</span>
                  ) : null}
                </div>
                {javaDownloadOpen && (
                  <div className="gs-set-download-sub">{renderDownloadForm('java')}</div>
                )}
              </>
            )}
          </div>
        )}
        {renderJobs('java')}
      </div>

      {/* R */}
      <div className="gs-set-row gs-set-row--last">
        <div className="gs-set-row__head">
          <span className={`gs-set-icon${rMissing ? ' gs-set-icon--warn' : ''}`}>R</span>
          <div className="gs-set-row__body">
            <div className="gs-set-row__title">
              <span>R 与 gcamdata 依赖包</span>
              <Status tone={rTone}>{rLabel}</Status>
            </div>
            <span className="gs-set-row__meta">{rVersionLine}</span>
            {health && <Status tone={rStatusTone}>{rStatusLabel}</Status>}
            {health?.rscript_message && !rOk && (
              <span className="gs-set-row__meta">{health.rscript_message}</span>
            )}
            <span className="gs-set-row__path gs-mono">{rPath || '未设置 Rscript.exe'}</span>
            {packagesText && <span className="gs-set-row__meta">{packagesText}</span>}
            <span className="gs-set-row__note">
              只在修改人口、GDP、技术参数等需要重新生成 XML 时用到；只改政策可以不装。
            </span>
          </div>
          <div className="gs-set-actions">
            <button
              type="button"
              className="gs-set-btn"
              aria-expanded={rBlockOpen}
              onClick={() => setROpen((open) => !open)}
            >
              {detect?.r?.length ? `自动检测 · 找到 ${detect.r.length} 个` : '自动检测'}
            </button>
            <button
              type="button"
              className="gs-set-btn"
              disabled={!canEdit || pathBusy === 'r'}
              onClick={() =>
                openFile('选择 Rscript.exe', rPath, (path) => void changePath('r', path))
              }
            >
              选择路径
            </button>
          </div>
        </div>

        {errors.r && <Note tone={errors.r.tone}>{errors.r.text}</Note>}

        {rBlockOpen && (
          <div className="gs-set-expanded">
            {detectUnsupported ? (
              <Note tone="muted">{UNSUPPORTED_TEXT}</Note>
            ) : (
              <>
                {renderCandidates('r', detect?.r ?? [], settings?.rscript || '')}
                <div className="gs-set-expanded__actions">
                  <button
                    type="button"
                    className="gs-set-linkbtn"
                    disabled={!canEdit || pathBusy === 'r'}
                    onClick={() =>
                      openFile('选择 Rscript.exe', rPath, (path) => void changePath('r', path))
                    }
                  >
                    手动选择 Rscript.exe…
                  </button>
                  {rArtifact ? (
                    rArtifact.available ? (
                      !rMissing && (
                        <button
                          type="button"
                          className="gs-set-linkbtn"
                          onClick={() => setRDownloadOpen((open) => !open)}
                        >
                          {rDownloadOpen ? '收起下载' : `下载 R ${rArtifact.version || ''}…`}
                        </button>
                      )
                    ) : (
                      <span className="gs-set-help">
                        {rArtifact.reason || '暂时没有可校验的安装包，请手动选择已安装的 R。'}
                      </span>
                    )
                  ) : null}
                </div>
                {(rDownloadOpen || rMissing) && (
                  <div className={`gs-set-panel${rMissing ? ' gs-set-panel--missing' : ''}`}>
                    {rMissing && (
                      <span className="gs-set-download-lead">
                        <strong>没有找到 R。</strong>
                        可以选择已安装的 Rscript.exe，或者直接下载安装：
                      </span>
                    )}
                    {renderDownloadForm('r')}
                  </div>
                )}
              </>
            )}
          </div>
        )}
        {renderJobs('r')}
      </div>

      {picker && (
        <PathBrowser
          key={`${picker.mode}:${picker.title}:${picker.initial}`}
          mode={picker.mode}
          title={picker.title}
          initial={picker.initial}
          onCancel={() => setPicker(null)}
          onSelect={(path) => {
            picker.onSelect(path)
            setPicker(null)
          }}
        />
      )}
    </section>
  )
}
