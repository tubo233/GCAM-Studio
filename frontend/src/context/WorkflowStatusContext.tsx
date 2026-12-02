import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { apiGet } from '../api'
import { useProfiles } from './ProfileContext'
import { describeRunStatus } from '../utils/runStatus'
import type { Job, RunInfo } from '../types'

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
    ],
  )

  return <Ctx.Provider value={value}>{children}</Ctx.Provider>
}

export function useWorkflowStatus(): WorkflowStatus {
  return useContext(Ctx)
}
