import React, { useEffect, useMemo } from 'react'
import { Button } from 'antd'
import { AimOutlined, ArrowRightOutlined, CheckOutlined, CloseOutlined, CodeOutlined, PlusOutlined } from '@ant-design/icons'
import { useNavigate } from 'react-router-dom'
import { useProfiles } from '../context/ProfileContext'
import { describeWorkflowSteps, nextWorkflowStep, useWorkflowStatus } from '../context/WorkflowStatusContext'
import { isLocalConsole } from '../localAccess'
import { describeRunStatus, toneClass } from '../utils/runStatus'
import PeriodProgress, { periodInfo } from '../components/PeriodProgress'
import type { Profile, RunInfo } from '../types'

const pad = (n: number) => String(n).padStart(2, '0')

/** 今天显示「今天 HH:mm」，否则「MM-DD HH:mm」。 */
/** 情景库卡片小字：SSP 路线 · 数据覆盖 · 运行次数（Profile 里没有政策数，故不显示） */
function profileMeta(p: Profile): string {
  const ssp = /ssp([1-5])/i.exec(p.base_config || '')
  const parts: string[] = []
  if (ssp) parts.push(`SSP${ssp[1]}`)
  parts.push(p.overlay_files ? `${p.overlay_files} 项覆盖` : '无覆盖')
  parts.push(p.runs ? `${p.runs} 次运行` : '未运行过')
  return parts.join(' · ')
}

function formatStamp(value?: string | null): string {
  if (!value) return '—'
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return '—'
  const now = new Date()
  const sameDay =
    d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate()
  const clock = `${pad(d.getHours())}:${pad(d.getMinutes())}`
  return sameDay ? `今天 ${clock}` : `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${clock}`
}

/** 秒 → 「1 时 52 分」/「12 分钟」/「38 秒」。 */
function formatDuration(sec?: number | null): string {
  const n = Number(sec)
  if (sec == null || !Number.isFinite(n)) return '—'
  const total = Math.max(0, Math.round(n))
  if (total < 60) return `${total} 秒`
  const minutes = Math.round(total / 60)
  if (minutes < 60) return `${minutes} 分钟`
  const hours = Math.floor(minutes / 60)
  const rest = minutes % 60
  return rest ? `${hours} 时 ${rest} 分` : `${hours} 时`
}

/** 步骤状态小字的色调 -> 类名（`plain` 不着色） */
function toneText(tone: string): string {
  return tone && tone !== 'plain' ? ` gs-tone--${tone}` : ''
}

/** 运行记录的状态色调：success 用 teal，其余尊重三层状态里的色。 */
function runTone(view: ReturnType<typeof describeRunStatus>, run: RunInfo): string {
  if (view.run.tone === 'plain' && run.status === 'success') return 'ok'
  return view.run.tone
}

const ENV_ROWS = [
  { key: 'gcam_root_exists', name: 'GCAM 模型目录' },
  { key: 'gcam_exe_exists', name: 'gcam.exe 求解器' },
  { key: 'java', name: 'Java（64 位）' },
  { key: 'rscript', name: 'Rscript 与 R 包' },
  { key: 'model_interface_exists', name: 'ModelInterface' },
] as const

export default function Dashboard() {
  const nav = useNavigate()
  const { profiles, setActiveId } = useProfiles()
  const status = useWorkflowStatus()
  const { refresh, activeId, active } = status
  const localConsole = isLocalConsole()

  // 进入页面时刷新一次（其余数据都由 WorkflowStatusContext 统一维护）
  useEffect(() => {
    refresh()
  }, [refresh])

  const health = status.health || {}
  const profileNameMap = useMemo(() => {
    const map = new Map<string, string>()
    profiles.forEach((p) => map.set(p.id, p.name))
    return map
  }, [profiles])

  const steps = useMemo(() => describeWorkflowSteps(status), [status])
  const nextNum = useMemo(() => nextWorkflowStep(steps), [steps])

  const findPath = !!status.runInputs?.find_path
  const hasProfiles = profiles.length > 0

  /* ===== 当前情景提示条 ===== */
  const reference = status.inputChanges?.reference
  const referenceStamp = reference
    ? `${formatStamp(reference.model_started_at || reference.created_at)} · ${reference.run_id}`
    : ''

  const banner: { kind: 'warn' | 'ok' | 'muted'; node: React.ReactNode } = (() => {
    if (!activeId) return { kind: 'muted', node: <span>先选择一个情景</span> }
    if (!status.inputChanges) return { kind: 'muted', node: <span>正在读取改动记录…</span> }
    if (status.pendingChanges > 0) {
      return {
        kind: 'warn',
        node: (
          <span className="gs-banner__text">
            <strong className="gs-banner__strong">{status.pendingChanges} 项改动尚未运行</strong>
            {referenceStamp && <span>相比上次运行（{referenceStamp}）</span>}
          </span>
        ),
      }
    }
    if (status.neverRun) return { kind: 'muted', node: <span>这个情景还没有运行过</span> }
    return { kind: 'ok', node: <span>与上次运行一致</span> }
  })()

  /* ===== 最近运行 ===== */
  const recentRuns = useMemo(() => status.runs.slice(0, 5), [status.runs])

  const runAction = (run: RunInfo) => {
    if (run.status === 'success' || run.results_available === true) {
      return { text: '查看结果', to: `/results?runId=${encodeURIComponent(run.run_id)}` }
    }
    if (run.status === 'running') return { text: '查看进度', to: '/runs' }
    return { text: '查看日志', to: '/runs' }
  }

  /* ===== 情景库（当前情景排第一） ===== */
  const libraryItems = useMemo(() => {
    const current = profiles.find((p) => p.id === activeId)
    const rest = profiles.filter((p) => p.id !== activeId)
    return (current ? [current, ...rest] : rest).slice(0, 3)
  }, [profiles, activeId])

  const profileState = (p: Profile): { text: string; tone: string } => {
    const running = status.runs.some((r) => r.profile_id === p.id && r.status === 'running')
    if (running) return { text: '正在运行', tone: 'run' }
    if (p.id === activeId) {
      if (status.pendingChanges > 0) return { text: `${status.pendingChanges} 项改动未运行`, tone: 'warn' }
      if (status.neverRun) return { text: '尚未运行', tone: 'muted' }
    }
    const latest = status.runs.find((r) => r.profile_id === p.id)
    if (!latest) return { text: '尚未运行', tone: 'muted' }
    const view = describeRunStatus(latest)
    return { text: view.run.label, tone: runTone(view, latest) }
  }

  /* ===== 正在运行 ===== */
  const activeJob = status.activeJob
  const activeJobRun = useMemo(() => {
    if (!activeJob) return undefined
    const pid = (activeJob as any).profile_id || activeId
    const running = status.runs.find((r) => r.status === 'running' && (!pid || r.profile_id === pid))
    if (running) return running
    if (!pid) return undefined
    return status.runs.find((r) => r.profile_id === pid)
  }, [activeJob, status.runs, activeId])

  const liveProgress = useMemo(() => periodInfo(activeJobRun), [activeJobRun])

  const jobPercent = useMemo(() => {
    const raw = Number(activeJob?.progress ?? 0)
    if (!Number.isFinite(raw) || raw <= 0) return 0
    const pct = raw <= 1 ? raw * 100 : raw
    return Math.max(0, Math.min(100, Math.round(pct)))
  }, [activeJob])

  const elapsedMinutes = useMemo(() => {
    const started = activeJobRun?.created_at
    if (!started) return undefined
    const t = new Date(started).getTime()
    if (Number.isNaN(t)) return undefined
    return Math.max(0, Math.round((Date.now() - t) / 60000))
  }, [activeJobRun])

  const liveTitle =
    (activeJobRun?.profile_id && profileNameMap.get(activeJobRun.profile_id)) ||
    active?.name ||
    activeJob?.title ||
    activeJob?.kind

  /* ===== 运行环境 ===== */
  const envValue = (key: (typeof ENV_ROWS)[number]['key']): boolean => {
    if (key === 'java') return !!(health.java_ok ?? health.java_exists)
    if (key === 'rscript') return !!(health.rscript_ok ?? health.rscript_exists)
    return !!health[key]
  }

  return (
    <div className="gs-page">
      <header className="gs-page__head">
        <div className="gs-page__head-main">
          <span className="gs-page__eyebrow">GCAM-China v8 · 31 省 + 6 电网 · 基准年 2021</span>
          <h1 className="gs-page__title">工作台总览</h1>
        </div>
        <Button icon={<PlusOutlined />} style={{ padding: '0 14px', fontSize: 13.5 }} onClick={() => nav('/profiles')}>
          新建情景
        </Button>
      </header>

      {/* 当前情景大卡片 */}
      <section className="gs-card gs-card--lg gs-panel--lg" aria-labelledby="current-profile-title">
        {!hasProfiles ? (
          <div className="gs-current__empty">
            <h2 id="current-profile-title" className="gs-current__name">
              还没有情景
            </h2>
            <p className="gs-current__empty-text">
              一个情景保存一套社会经济路线、政策组合与数据覆盖。先新建一个情景，再按下方 4 步完成情景设定、模型求解与结果分析。
            </p>
            <Button type="primary" onClick={() => nav('/profiles')}>
              新建情景 <ArrowRightOutlined />
            </Button>
          </div>
        ) : (
          <>
            <div className="gs-current__top">
              <div className="gs-current__main">
                <span className="gs-current__label">当前情景</span>
                <h2 id="current-profile-title" className="gs-current__name">
                  {active?.name || '尚未选择情景'}
                </h2>
                <div className="gs-current__chips">
                  {status.sspLabel && <span className="gs-chip">{status.sspLabel}</span>}
                  <span className="gs-chip">{status.enabledPolicies} 项政策启用</span>
                  <span className="gs-chip">{status.overlayChanges} 项数据覆盖</span>
                  {findPath && (
                    <span className="gs-chip gs-chip--ok gs-chip--icon">
                      <AimOutlined aria-hidden="true" />
                      气候目标搜索已开启
                    </span>
                  )}
                </div>
              </div>
              <div className="gs-current__actions">
                <Button size="large" style={{ padding: '0 16px', fontSize: 14 }} onClick={() => nav('/scenario')}>
                  编辑情景
                </Button>
                <Button type="primary" size="large" style={{ padding: '0 18px', fontSize: 14, fontWeight: 600 }} onClick={() => nav('/runs')}>
                  检查并运行 <ArrowRightOutlined />
                </Button>
              </div>
            </div>

            <div className={`gs-banner gs-banner--${banner.kind}`}>
              {banner.node}
              {banner.kind === 'warn' && (
                <button type="button" className="gs-linkbtn" onClick={() => nav('/runs')}>
                  查看改动
                </button>
              )}
            </div>

            <ol className="gs-flow" aria-label="工作流程进度">
              {steps.map((step) => {
                const isNext = step.num === nextNum
                return (
                  <li key={step.num} className="gs-flow__item">
                    <button
                      type="button"
                      className={`gs-flow__cell${isNext ? ' gs-flow__cell--next' : ''}`}
                      aria-current={isNext ? 'step' : undefined}
                      onClick={() => nav(step.to)}
                    >
                      <span className={`gs-flow__bar${isNext ? ' gs-flow__bar--next' : ''}`} aria-hidden="true">
                        <span
                          className="gs-flow__bar-fill"
                          style={{ width: step.done ? '100%' : isNext ? '35%' : '0%' }}
                        />
                      </span>
                      <span className="gs-flow__row">
                        <span
                          className={`gs-flow__num${step.done ? ' gs-flow__num--done' : isNext ? ' gs-flow__num--next' : ''}`}
                          aria-hidden="true"
                        >
                          {step.done ? <CheckOutlined style={{ fontSize: 12 }} /> : step.num}
                        </span>
                        <span className="gs-flow__title">{step.title}</span>
                        {step.optional && !isNext && (
                          <span className="gs-flow__tag gs-flow__tag--optional">可选</span>
                        )}
                        {isNext && <span className="gs-flow__tag gs-flow__tag--next">下一步</span>}
                      </span>
                      <span className={`gs-flow__sub${toneText(step.subTone)}`}>{step.sub}</span>
                    </button>
                  </li>
                )
              })}
            </ol>
          </>
        )}
      </section>

      <div className="gs-overview">
        <div className="gs-overview__main">
          {/* 最近运行 */}
          <section className="gs-card gs-panel" aria-labelledby="recent-runs-title">
            <div className="gs-panel__head">
              <h2 id="recent-runs-title" className="gs-panel__title">
                最近运行
              </h2>
              <button type="button" className="gs-linkbtn" onClick={() => nav('/runs')}>
                全部运行记录
              </button>
            </div>
            {recentRuns.length === 0 ? (
              <div className="gs-help">还没有运行记录，可在 ③ 检查与运行 启动首次运行</div>
            ) : (
              <div className="gs-tbl-wrap">
                <table className="gs-tbl">
                  <thead>
                    <tr>
                      <th scope="col">结果名称</th>
                      <th scope="col">情景</th>
                      <th scope="col">状态</th>
                      <th scope="col">耗时</th>
                      <th scope="col">开始</th>
                      <th scope="col">
                        <span className="gs-sr">操作</span>
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {recentRuns.map((run) => {
                      const view = describeRunStatus(run)
                      const label =
                        run.status === 'running' && run.current_year != null
                          ? `${view.run.label} · ${run.current_year} 年`
                          : view.run.label
                      const action = runAction(run)
                      return (
                        <tr key={run.run_id}>
                          <td>
                            <span className="gs-mono">{run.scenario_name || run.run_id}</span>
                          </td>
                          <td>{profileNameMap.get(run.profile_id) || run.profile_id}</td>
                          <td>
                            <span className={`gs-status ${toneClass(runTone(view, run))}`.trim()}>
                              <span className="gs-status__dot" aria-hidden="true" />
                              {label}
                            </span>
                          </td>
                          <td className="gs-num">{formatDuration(run.elapsed_sec)}</td>
                          <td className="gs-num gs-tbl__muted">{formatStamp(run.created_at)}</td>
                          <td>
                            <button type="button" className="gs-linkbtn" onClick={() => nav(action.to)}>
                              {action.text}
                            </button>
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          {/* 情景库 */}
          <section className="gs-card gs-panel" aria-labelledby="library-title">
            <div className="gs-panel__head">
              <h2 id="library-title" className="gs-panel__title">
                情景库
              </h2>
              <button type="button" className="gs-linkbtn" onClick={() => nav('/profiles')}>
                管理情景库
              </button>
            </div>
            {libraryItems.length === 0 ? (
              <div className="gs-help">还没有情景，先去情景库创建一个。</div>
            ) : (
              <div className="gs-lib">
                {libraryItems.map((p) => {
                  const state = profileState(p)
                  const isActive = p.id === activeId
                  return (
                    <button
                      key={p.id}
                      type="button"
                      className={`gs-lib__card${isActive ? ' gs-lib__card--active' : ''}`}
                      aria-current={isActive ? 'true' : undefined}
                      onClick={() => {
                        setActiveId(p.id)
                        nav('/scenario')
                      }}
                    >
                      <span className="gs-lib__top">
                        <span className="gs-lib__name">{p.name}</span>
                        {isActive && <span className="gs-lib__current">当前</span>}
                      </span>
                      <span className="gs-lib__meta">
                        {profileMeta(p)}
                      </span>
                      <span className={`gs-status ${toneClass(state.tone)}`.trim()}>
                        <span className="gs-status__dot" aria-hidden="true" />
                        {state.text}
                      </span>
                    </button>
                  )
                })}
              </div>
            )}
          </section>
        </div>

        <div className="gs-overview__side">
          {/* 正在运行 */}
          {activeJob && (
            <section className="gs-card gs-panel--side" aria-labelledby="live-run-title">
              <div className="gs-live">
                <div className="gs-live__top">
                  <span className="gs-live__state">
                    <span className="gs-live__dot" aria-hidden="true" />
                    {activeJob.status === 'queued' ? '排队中' : '正在运行'}
                  </span>
                  {elapsedMinutes != null && (
                    <span className="gs-live__elapsed gs-num">已用 {elapsedMinutes} 分钟</span>
                  )}
                </div>
                <div className="gs-live__headline">
                  <h2 id="live-run-title" className="gs-live__name">
                    {liveTitle}
                  </h2>
                  {activeJobRun?.stop_year != null && (
                    <span className="gs-live__stop">完整运行至 {activeJobRun.stop_year}</span>
                  )}
                </div>
                {(liveProgress.completed != null || liveProgress.currentYear != null) && (
                  <div className="gs-live__stats">
                    {liveProgress.total != null ? (
                      <span className="gs-live__big gs-num">
                        {liveProgress.completed ?? 0}
                        <span className="gs-live__big-sub"> / {liveProgress.total} 期</span>
                      </span>
                    ) : (
                      liveProgress.completed != null && (
                        <span className="gs-live__big gs-num">已完成 {liveProgress.completed} 期</span>
                      )
                    )}
                    {liveProgress.currentYear != null && (
                      <span className="gs-live__year">正在求解 {liveProgress.currentYear} 年</span>
                    )}
                  </div>
                )}
                <PeriodProgress
                  completed={liveProgress.completed}
                  total={liveProgress.total}
                  currentYear={liveProgress.currentYear}
                  progress={jobPercent}
                  startYear={liveProgress.years?.[0]}
                  endYear={liveProgress.years?.[liveProgress.years.length - 1]}
                />
                <Button block icon={<CodeOutlined />} onClick={() => nav('/runs')}>
                  查看实时日志
                </Button>
              </div>
            </section>
          )}

          {/* 运行环境 */}
          <section
            className={`gs-card gs-panel--side${localConsole ? ' gs-panel--clickable' : ''}`}
            aria-labelledby="env-title"
            role={localConsole ? 'button' : undefined}
            tabIndex={localConsole ? 0 : undefined}
            onClick={localConsole ? () => nav('/settings') : undefined}
            onKeyDown={
              localConsole
                ? (e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault()
                      nav('/settings')
                    }
                  }
                : undefined
            }
          >
            <div className="gs-panel__head" style={{ marginBottom: 0 }}>
              <h2 id="env-title" className="gs-panel__title">
                运行环境
              </h2>
              <span className={`gs-chip ${status.envReady ? 'gs-chip--ok' : 'gs-chip--err'}`}>
                {status.envReady ? '全部就绪' : '需要处理'}
              </span>
            </div>
            <div className="gs-env">
              {ENV_ROWS.map((row) => {
                const ok = envValue(row.key)
                return (
                  <div key={row.key} className="gs-env__row">
                    <span className="gs-env__icon" aria-hidden="true">
                      {ok ? (
                        <CheckOutlined style={{ fontSize: 15, color: 'var(--gs-accent)' }} />
                      ) : (
                        <CloseOutlined style={{ fontSize: 15, color: 'var(--gs-err)' }} />
                      )}
                    </span>
                    <span className="gs-env__name">{row.name}</span>
                    <span className={`gs-env__state${ok ? '' : ' gs-env__state--err'}`}>
                      {ok ? '正常' : '缺失'}
                    </span>
                  </div>
                )
              })}
            </div>
            <span className="gs-env__path gs-mono">{health.gcam_root || '—'}</span>
          </section>
        </div>
      </div>
    </div>
  )
}
