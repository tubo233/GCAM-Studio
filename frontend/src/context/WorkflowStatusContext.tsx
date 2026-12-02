import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { apiGet } from '../api'
import { useProfiles } from './ProfileContext'
import { describeRunStatus } from '../utils/runStatus'
import type { Job, Profile, RunInfo } from '../types'

/** 侧栏与总览页共用的一份工作流状态（只在这里请求一次）。 */
export interface WorkflowStatus {
  health: any | null
  envReady: boolean
  jobs: Job[]
  activeJob: Job | undefined
  runs: RunInfo[]
  results: any[]
  runInputs: any | null
  inputChanges: any | null
  pendingChanges: number
  neverRun: boolean
  enabledPolicies: number
  sspLabel: string
  overlayChanges: number
  activeRuns: RunInfo[]
  resultCounts: { total: number; diagnostic: number }
  refresh: () => void
  /** 当前情景（与 ProfileContext 同源，方便共用步骤状态函数） */
  activeId: string
  active?: Profile
}

const DEFAULT: WorkflowStatus = {
  health: null,
  envReady: false,
  jobs: [],
  activeJob: undefined,
  runs: [],
  results: [],
  runInputs: null,
  inputChanges: null,
  pendingChanges: 0,
  neverRun: false,
  enabledPolicies: 0,
  sspLabel: '',
  overlayChanges: 0,
  activeRuns: [],
  resultCounts: { total: 0, diagnostic: 0 },
  refresh: () => {},
  activeId: '',
  active: undefined,
}

const Ctx = createContext<WorkflowStatus>(DEFAULT)

/** 从 run-inputs 的 socioeconomics 文件名里取 SSP 模板名（如 `SSP2`）。 */
function sspFromRunInputs(runInputs: any): string {
  const files = Array.isArray(runInputs?.socioeconomics) ? runInputs.socioeconomics : []
  for (const file of files) {
    const match = /^socioeconomics(?:_china)?_(ssp[1-5])\.xml$/i.exec(String(file).trim())
    if (match) return match[1].toUpperCase()
  }
  return ''
}

/** 工作流某一步的展示状态（侧栏与总览页共用，口径只在这里维护一次）。 */
export interface WorkflowStepView {
  num: number
  title: string
  to: string
  /** 判定“当前所在步骤”的路径前缀 */
  match: string[]
  /** 一行状态小字 */
  sub: React.ReactNode
  /** `sub` 的色调：`plain` / `ok` / `run` / `warn` / `err` / `muted` */
  subTone: string
  done: boolean
  /** 可选步骤不参与“下一步”判定 */
  optional: boolean
}

/** 四步流程的状态行；侧栏与总览页都从这里取，避免两处口径漂移。 */
export function describeWorkflowSteps(status: WorkflowStatus): WorkflowStepView[] {
  const hasProfile = !!status.activeId
  const latestRun = status.activeRuns[0]
  const latestStatus = latestRun ? describeRunStatus(latestRun) : null
  const { total, diagnostic } = status.resultCounts

  // ① 情景设定
  // run-inputs 还没读回来时不要显示「SSP · 0 项政策」这种像真数据的占位
  const step1Sub = !hasProfile
    ? '先选择情景'
    : status.runInputs
      ? `${status.sspLabel || 'SSP'} · ${status.enabledPolicies} 项政策启用`
      : '读取中…'

  // ② 参数与数据（永远不算完成）
  const step2Sub =
    status.overlayChanges > 0 ? `可选 · ${status.overlayChanges} 项覆盖改动` : '可选 · 未改动'

  // ③ 检查与运行
  const step3: { node: React.ReactNode; tone: string } = (() => {
    if (status.activeJob) {
      return {
        node: status.activeJob.status === 'queued' ? '排队中' : '正在运行',
        tone: 'run',
      }
    }
    if (status.pendingChanges > 0) {
      return { node: `${status.pendingChanges} 项改动待运行`, tone: 'warn' }
    }
    if (latestStatus) {
      return { node: `最近：${latestStatus.run.label}`, tone: latestStatus.run.tone }
    }
    return { node: '尚未运行', tone: 'muted' }
  })()

  // ④ 结果与对比
  const step4: { node: React.ReactNode; tone: string } = (() => {
    if (total <= 0) return { node: '暂无结果', tone: 'muted' }
    if (diagnostic > 0) {
      return {
        node: (
          <>
            {`${Math.max(0, total - diagnostic)} 份可对比 · `}
            <span className="gs-tone--warn">{`${diagnostic} 份仅供诊断`}</span>
          </>
        ),
        tone: 'plain',
      }
    }
    return { node: `${Math.max(0, total - diagnostic)} 份可对比`, tone: 'plain' }
  })()

  return [
    {
      num: 1,
      title: '情景设定',
      to: '/scenario',
      match: ['/scenario', '/model-config', '/policy'],
      sub: step1Sub,
      subTone: 'plain',
      done: hasProfile,
      optional: false,
    },
    {
      num: 2,
      title: '参数与数据',
      to: '/parameters',
      match: ['/parameters', '/parameter-table', '/data', '/xml'],
      sub: step2Sub,
      subTone: 'plain',
      done: false,
      optional: true,
    },
    {
      num: 3,
      title: '检查与运行',
      to: '/runs',
      match: ['/runs'],
      sub: step3.node,
      subTone: step3.tone,
      done: latestRun?.status === 'success' && status.pendingChanges === 0,
      optional: false,
    },
    {
      num: 4,
      title: '结果与对比',
      to: '/results',
      match: ['/results', '/compare'],
      sub: step4.node,
      subTone: step4.tone,
      done: total > 0,
      optional: false,
    },
  ]
}

/** 下一步要做的必选步骤（第一个既未完成也非可选的步骤）。 */
export function nextWorkflowStep(steps: WorkflowStepView[]): number | null {
  const next = steps.find((s) => !s.optional && !s.done)
  return next ? next.num : null
}

export function WorkflowStatusProvider({ children }: { children: React.ReactNode }) {
  const { activeId, active } = useProfiles()
  const { pathname } = useLocation()

  const [health, setHealth] = useState<any | null>(null)
  const [jobs, setJobs] = useState<Job[]>([])
  const [runs, setRuns] = useState<RunInfo[]>([])
  const [results, setResults] = useState<any[]>([])
  const [runInputs, setRunInputs] = useState<any | null>(null)
  const [inputChanges, setInputChanges] = useState<any | null>(null)
  /** refresh() 通过自增 nonce 触发所有请求重新执行 */
  const [nonce, setNonce] = useState(0)

  const refresh = useCallback(() => setNonce((n) => n + 1), [])

  // 启动时 + refresh() 时取一次
  useEffect(() => {
    apiGet('/api/health').then(setHealth).catch(() => {})
  }, [nonce])

  // 每 6 秒轮询任务列表（沿用原 AppLayout 的写法）
  useEffect(() => {
    let live = true
    const fetchJobs = () => {
      apiGet<Job[]>('/api/jobs')
        .then((list) => {
          if (live && Array.isArray(list)) setJobs(list)
        })
        .catch(() => {})
    }
    fetchJobs()
    const timer = setInterval(fetchJobs, 6000)
    return () => {
      live = false
      clearInterval(timer)
    }
  }, [nonce])

  /** “运行中/排队”任务集合：它一变就重新取运行与结果列表 */
  const activeJobKey = useMemo(
    () =>
      jobs
        .filter((j) => j.status === 'running' || j.status === 'queued')
        .map((j) => `${j.id}:${j.status}`)
        .sort()
        .join(','),
    [jobs],
  )

  // 启动时、任务集合变化时、以及每 30 秒取一次
  useEffect(() => {
    let live = true
    const fetchRuns = () => {
      Promise.all([
        apiGet<RunInfo[]>('/api/runs').catch(() => [] as RunInfo[]),
        apiGet<any[]>('/api/results').catch(() => [] as any[]),
      ])
        .then(([runList, resultList]) => {
          if (!live) return
          setRuns(Array.isArray(runList) ? runList : [])
          setResults(Array.isArray(resultList) ? resultList : [])
        })
        .catch(() => {})
    }
    fetchRuns()
    const timer = setInterval(fetchRuns, 30000)
    return () => {
      live = false
      clearInterval(timer)
    }
  }, [nonce, activeJobKey])

  // 当前情景或路由变化时重取情景级输入（在情景页保存后侧栏会跟着变）
  useEffect(() => {
    if (!activeId) {
      setRunInputs(null)
      setInputChanges(null)
      return
    }
    let live = true
    Promise.all([
      apiGet(`/api/profiles/${activeId}/run-inputs`).catch(() => null),
      apiGet(`/api/profiles/${activeId}/input-changes`).catch(() => null),
    ]).then(([ri, ch]) => {
      if (!live) return
      setRunInputs(ri)
      setInputChanges(ch)
    })
    return () => {
      live = false
    }
  }, [activeId, pathname, nonce])

  const activeJob = jobs.find((j) => j.status === 'running') || jobs.find((j) => j.status === 'queued')

  const envReady = !!(
    health?.gcam_root_exists &&
    (health?.java_ok ?? health?.java_exists) &&
    (health?.rscript_ok ?? health?.rscript_exists) &&
    health?.model_interface_exists
  )

  const neverRun = !!inputChanges && !inputChanges.recorded
  const pendingChanges = inputChanges?.recorded ? (inputChanges?.changes?.length ?? 0) : 0
  const enabledPolicies = Array.isArray(runInputs?.policies) ? runInputs.policies.length : 0
  const sspLabel = useMemo(() => sspFromRunInputs(runInputs), [runInputs])
  const overlayChanges = active?.overlay_files ?? 0

  const activeRuns = useMemo(() => runs.filter((r) => r.profile_id === activeId), [runs, activeId])

  const resultCounts = useMemo(() => {
    const runIdsWithResults = new Set(
      results.map((r) => r?.run_id).filter((id): id is string => typeof id === 'string' && !!id),
    )
    const queryable = activeRuns.filter((r) => r.results_available === true || runIdsWithResults.has(r.run_id))
    return {
      total: queryable.length,
      diagnostic: queryable.filter((r) => describeRunStatus(r).diagnostic).length,
    }
  }, [activeRuns, results])

  const value = useMemo<WorkflowStatus>(
    () => ({
      health,
      envReady,
      jobs,
      activeJob,
      runs,
      results,
      runInputs,
      inputChanges,
      pendingChanges,
      neverRun,
      enabledPolicies,
      sspLabel,
      overlayChanges,
      activeRuns,
      resultCounts,
      refresh,
      activeId,
      active,
    }),
    [
      health,
      envReady,
      jobs,
      activeJob,
      runs,
      results,
      runInputs,
      inputChanges,
      pendingChanges,
      neverRun,
      enabledPolicies,
      sspLabel,
      overlayChanges,
      activeRuns,
      resultCounts,
      refresh,
      activeId,
      active,
    ],
  )

  return <Ctx.Provider value={value}>{children}</Ctx.Provider>
}

export function useWorkflowStatus(): WorkflowStatus {
  return useContext(Ctx)
}
