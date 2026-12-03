import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Drawer, Empty, Select, Table, message } from 'antd'
import ReactECharts from 'echarts-for-react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { apiGet, apiPost } from '../api'
import LogConsole from '../components/LogConsole'
import { StepHeader } from '../components/WorkflowChrome'
import { useProfiles } from '../context/ProfileContext'
import {
  EARLY_END_NO_DB_DETAIL,
  EARLY_END_NO_DB_TITLE,
  describeRunStatus,
  endedEarlyWithoutResults,
  exitReasonLabel,
  toneClass,
} from '../utils/runStatus'
import Compare from './Compare'
import type { Job, QueryItem, RunInfo } from '../types'

type ResultRun = RunInfo

type ResultRow = { id: string; name: string; path?: string; rows?: number; created_at?: string }
type ResultPreview = { columns: string[]; rows: Record<string, unknown>[]; total: number; offset: number }

const PREVIEW_LIMIT = 300
const CHART_LIMIT = 12

/** §10.1：多序列图表的固定分类色顺序 */
const CHART_COLORS = ['#257DE0', '#F47230', '#00B894', '#F2A600', '#EE7FAC', '#008A17', '#6A4CE2', '#EC4647']
const CHART_FONT = '"Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei", sans-serif'
const KEY_YEARS = ['2030', '2050', '2060', '2100']

type Tone = 'warn' | 'err' | 'info'

function Note({
  tone = 'info',
  title,
  description,
  children,
}: {
  tone?: Tone
  title?: React.ReactNode
  description?: React.ReactNode
  children?: React.ReactNode
}) {
  return (
    <div role="note" className={`gs-results__note gs-results__note--${tone}`}>
      <svg
        width="16"
        height="16"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden="true"
      >
        <path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3" />
        <path d="M12 9v4" />
        <path d="M12 17h.01" />
      </svg>
      <span>
        {title && <strong>{title}</strong>}
        {description && <span className="gs-results__note-sub">{description}</span>}
        {children}
      </span>
    </div>
  )
}

function DownloadIcon() {
  return (
    <svg
      width="15"
      height="15"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
      <path d="m7 10 5 5 5-5" />
      <path d="M12 15V3" />
    </svg>
  )
}

function PlayIcon() {
  return (
    <svg
      width="15"
      height="15"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <circle cx="12" cy="12" r="9" />
      <path d="m10 8 6 4-6 4V8Z" />
    </svg>
  )
}

function formatValue(value: number | null | undefined) {
  if (value == null || !Number.isFinite(value)) return '—'
  return value.toLocaleString('en-US', { maximumFractionDigits: 2 })
}

/** 链接指定、但不能用于分析的运行：提前结束的给出明确说明，其余沿用后端原因。 */
function excludedRunNote(run: ResultRun): string {
  if (endedEarlyWithoutResults(run)) {
    const reason = exitReasonLabel(run.exit_reason) || '已取消'
    return `${EARLY_END_NO_DB_TITLE}（${reason}）。${EARLY_END_NO_DB_DETAIL}`
  }
  return run.error || '该运行未完整求解或缺少有效 BaseX 结果数据库。'
}

function runLabelFor(run: ResultRun) {
  const status = describeRunStatus(run)
  const target = status.target
  const label = target ? target.label : status.run.label
  return {
    ...status,
    line: `${label}${status.diagnostic ? ' · 仅供诊断' : ''}`,
    lineTone: target ? target.tone : status.run.tone,
  }
}

function diagnosticExplanation(targetLabel: string | undefined) {
  if (targetLabel === '目标搜索失败') {
    return '模型已求解全部时段，但目标搜索失败，数字可以用来查原因，不能当作达标结果引用。'
  }
  if (targetLabel === '未达标试算') {
    return '模型已求解全部时段，但目标没有确认达成，数字可以用来查原因，不能当作达标结果引用。'
  }
  if (targetLabel === '快速验证 · 未确认') {
    return '本次为标准精度快速验证，目标没有确认，数字可以用来查原因，不能当作达标结果引用。'
  }
  return '模型已求解全部时段，但结果仅供诊断，数字可以用来查原因，不能当作达标结果引用。'
}

export default function Results() {
  const nav = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const { activeId, profiles } = useProfiles()

  const tab = searchParams.get('tab') === 'compare' ? 'compare' : 'query'
  const urlRunId = searchParams.get('runId') || ''

  const [runs, setRuns] = useState<ResultRun[]>([])
  const [runsLoaded, setRunsLoaded] = useState(false)
  const [runsError, setRunsError] = useState(false)
  const [excludedUrlRun, setExcludedUrlRun] = useState<ResultRun | null>(null)
  const [runId, setRunId] = useState(urlRunId)
  const [queries, setQueries] = useState<QueryItem[]>([])
  const [search, setSearch] = useState('')
  const [selected, setSelected] = useState<string[]>([])
  const [results, setResults] = useState<ResultRow[]>([])
  const [resultsError, setResultsError] = useState(false)
  const [preview, setPreview] = useState<ResultPreview | null>(null)
  const [previewId, setPreviewId] = useState('')
  const [previewError, setPreviewError] = useState(false)
  const [previewTab, setPreviewTab] = useState<'chart' | 'table'>('chart')
  const [regionFilter, setRegionFilter] = useState<string>('')
  const chartRef = useRef<ReactECharts | null>(null)
  const [jobId, setJobId] = useState('')
  const [drawer, setDrawer] = useState(false)
  const [running, setRunning] = useState(false)
  const [compareSeed, setCompareSeed] = useState<string[]>([])

  const currentRun = useRef(runId)
  currentRun.current = runId
  const previewGeneration = useRef(0)
  const handledSuccessJob = useRef('')

  const profileNameMap = useMemo(() => {
    const m = new Map<string, string>()
    profiles.forEach((p) => m.set(p.id, p.name))
    return m
  }, [profiles])

  const activeRun = runs.find((run) => run.run_id === runId)
  const activeRunStatus = activeRun ? describeRunStatus(activeRun) : null
  const activeRunLine = activeRun ? runLabelFor(activeRun) : null
  const activeResult = results.find((result) => result.id === previewId)

  const targetUnknown = useMemo(() => {
    if (!activeRun) return false
    const target = String(activeRun.target_status ?? '').toLowerCase()
    const outcome = String(activeRun.target_outcome ?? '').toLowerCase()
    const findPath = activeRun.find_path ?? activeRun.inputs?.find_path
    return target === 'unknown' || outcome === 'unknown' || (findPath == null && !target)
  }, [activeRun])

  const pickDefaultRunId = useCallback(
    (usableRuns: ResultRun[], preferredUrlId: string, curId: string) => {
      if (preferredUrlId && usableRuns.some((r) => r.run_id === preferredUrlId)) {
        return preferredUrlId
      }
      if (curId && usableRuns.some((r) => r.run_id === curId)) {
        return curId
      }
      const activeProfileRun = activeId ? usableRuns.find((r) => r.profile_id === activeId) : undefined
      return activeProfileRun?.run_id || usableRuns[0]?.run_id || ''
    },
    [activeId],
  )

  const load = useCallback(async () => {
    setRunsError(false)
    const [r, q] = await Promise.all([apiGet<ResultRun[]>('/api/runs'), apiGet<any>('/api/catalog/queries')])
    // A run may have failed in the policy target search while the model body
    // still solved every period. Its numbers are usable, but flagged.
    const usable = r.filter((x) => x.results_available ?? x.status === 'success')
    const urlMissing = urlRunId
      ? r.find((x) => x.run_id === urlRunId && !(x.results_available ?? x.status === 'success')) || null
      : null
    setExcludedUrlRun(urlMissing)
    setRuns(usable)
    setRunsLoaded(true)
    setQueries(q.flat)
    const nextRunId = pickDefaultRunId(usable, urlRunId, currentRun.current)
    if (nextRunId !== currentRun.current) {
      setRunId(nextRunId)
    }
  }, [pickDefaultRunId, urlRunId])

  useEffect(() => {
    load().catch(() => {
      setRunsError(true)
      setRunsLoaded(true)
    })
  }, [load])

  useEffect(() => {
    if (urlRunId && runs.some((r) => r.run_id === urlRunId) && urlRunId !== runId) {
      setRunId(urlRunId)
    }
  }, [urlRunId, runs, runId])

  const loadResults = useCallback(async (id = currentRun.current) => {
    if (!id) return []
    setResultsError(false)
    const data = await apiGet<ResultRow[]>(`/api/runs/${id}/results`)
    if (currentRun.current === id) setResults(data)
    return data
  }, [])

  useEffect(() => {
    setResults([])
    setResultsError(false)
    setPreview(null)
    setPreviewId('')
    setPreviewError(false)
    previewGeneration.current++
    if (runId) {
      loadResults(runId).catch(() => {
        setResultsError(true)
        message.error('无法读取该运行的查询结果')
      })
    }
  }, [runId, loadResults])

  const showPreview = useCallback(async (id: string) => {
    setPreviewId(id)
    setPreview(null)
    setPreviewError(false)
    const generation = ++previewGeneration.current
    const requestedRun = currentRun.current
    const isCurrent = () => generation === previewGeneration.current && currentRun.current === requestedRun
    try {
      const data = await apiGet<ResultPreview>(`/api/results/${id}/preview`, { limit: PREVIEW_LIMIT })
      if (isCurrent()) setPreview(data)
    } catch {
      if (isCurrent()) setPreviewError(true)
    }
  }, [])

  const onQueryJobFinished = useCallback(
    async (finishedJobId: string, status: string) => {
      if (status !== 'success') {
        setRunning(false)
        loadResults().catch(() => {})
        return
      }
      if (handledSuccessJob.current === finishedJobId) return
      handledSuccessJob.current = finishedJobId
      setRunning(false)
      message.success('查询完成，已自动加载最新结果预览')
      const fresh = await loadResults().catch(() => [])
      if (fresh.length) {
        await showPreview(fresh[0].id).catch(() => {})
      }
    },
    [loadResults, showPreview],
  )

  useEffect(() => {
    if (!jobId) return
    const t = setInterval(async () => {
      try {
        const j = await apiGet<Job>(`/api/jobs/${jobId}`)
        if (['success', 'failed', 'cancelled'].includes(j.status)) {
          clearInterval(t)
          await onQueryJobFinished(jobId, j.status)
        }
      } catch {}
    }, 2500)
    return () => clearInterval(t)
  }, [jobId, onQueryJobFinished])

  const filtered = useMemo(() => {
    if (!search.trim()) return queries
    const s = search.toLowerCase()
    return queries.filter((q) => q.title.toLowerCase().includes(s) || q.group.toLowerCase().includes(s))
  }, [queries, search])

  const queryGroups = useMemo(() => {
    const groups = new Map<string, QueryItem[]>()
    filtered.forEach((q) => {
      const key = q.group || '未分组'
      const list = groups.get(key) || []
      list.push(q)
      groups.set(key, list)
    })
    return Array.from(groups.entries())
  }, [filtered])

  const toggleQuery = (id: string) => {
    setSelected((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]))
  }

  const runQuery = async () => {
    if (!runId) return message.warning('请选择运行')
    if (!selected.length) return message.warning('请至少选择一条查询')
    setRunning(true)
    try {
      const job = await apiPost<Job>(`/api/runs/${runId}/query`, {
        query_ids: selected,
        name: `查询 ${selected.length} 条`,
      })
      handledSuccessJob.current = ''
      setJobId(job.id)
      setDrawer(true)
      message.success('查询任务已启动')
    } catch (error: any) {
      setRunning(false)
      const data = error?.response?.data
      if (data?.code === 'busy') {
        message.warning(data?.detail || '当前有任务正在进行，请稍后再试')
        return
      }
      message.error(data?.detail || '无法启动查询')
    }
  }

  const updateUrlParams = (patch: Record<string, string | null>) => {
    const next = new URLSearchParams(searchParams)
    Object.entries(patch).forEach(([k, v]) => {
      if (v) next.set(k, v)
      else next.delete(k)
    })
    setSearchParams(next, { replace: true })
  }

  const addToCompare = (id: string) => {
    setCompareSeed((prev) => Array.from(new Set([...prev, id])))
    updateUrlParams({ tab: 'compare' })
  }

  const previewColumns = (preview?.columns || []).map((c: string) => ({
    title: c,
    dataIndex: c,
    key: c,
    width: 130,
    render: (value: unknown) => <span style={{ overflowWrap: 'anywhere' }}>{String(value ?? '')}</span>,
  }))

  const chartState = useMemo(() => {
    const empty = {
      option: null as any,
      emptyReason: '该查询结果没有数据行，无法绘图。',
      keyYears: [] as string[],
      keyRows: [] as { name: string; color: string; values: (number | null)[] }[],
    }
    if (!preview?.rows?.length) return empty
    const cols: string[] = preview.columns || []
    const regionCol = cols.find((c) => c.toLowerCase() === 'region')
    const sourceRows =
      regionCol && regionFilter ? preview.rows.filter((row) => String(row[regionCol] ?? '') === regionFilter) : preview.rows
    if (!sourceRows.length) return { ...empty, emptyReason: '所选地区在预览数据中没有行。' }
    const years = cols.filter((c) => /^(19|20|21)\d{2}$/.test(c))
    if (!years.length) return { ...empty, emptyReason: '该结果没有年份列，无法绘图。' }
    const allDimensions = cols.filter((column) => !years.includes(column))
    // 只用各行取值不同的列命名序列；情景名、日期、单位等所有行都相同的列不进名字
    const varying = allDimensions.filter(
      (column) => new Set(sourceRows.map((row) => String(row[column] ?? ''))).size > 1,
    )
    const dimensions = varying.length ? varying : allDimensions
    const series = sourceRows.slice(0, CHART_LIMIT).map((row, index) => {
      const label = dimensions
        .map((column) => row[column])
        .filter((value) => value != null && value !== '')
        .join(' / ')
      return {
        name: label || `第 ${index + 1} 行`,
        type: 'line',
        smooth: false,
        showSymbol: false,
        lineStyle: { width: 2 },
        data: years.map((year) => {
          const value = row[year]
          if (typeof value !== 'number' && (typeof value !== 'string' || !value.trim())) return null
          const number = Number(value)
          return Number.isFinite(number) ? number : null
        }),
      }
    })
    const hasValues = series.some((item) => item.data.some((value) => value !== null))
    if (!hasValues) return { ...empty, emptyReason: '预览行的年份列均无有效数值，无法绘图。' }

    const yearIndex = new Map(years.map((year, index) => [year, index]))
    const keyYears = KEY_YEARS.filter((year) => yearIndex.has(year))
    const keyRows = series.map((item, index) => ({
      name: item.name,
      color: CHART_COLORS[index % CHART_COLORS.length],
      values: keyYears.map((year) => item.data[yearIndex.get(year)!] ?? null),
    }))

    return {
      option: {
        color: CHART_COLORS,
        textStyle: { fontFamily: CHART_FONT, color: '#3F4654' },
        tooltip: { trigger: 'axis', textStyle: { fontFamily: CHART_FONT } },
        legend: {
          icon: 'roundRect',
          itemWidth: 14,
          itemHeight: 3,
          type: 'scroll',
          top: 0,
          textStyle: { color: '#3F4654', fontFamily: CHART_FONT, fontSize: 12 },
        },
        grid: { left: 60, right: 24, top: 48, bottom: 32 },
        xAxis: {
          type: 'category',
          data: years,
          axisLine: { lineStyle: { color: '#CDD5DF' } },
          axisTick: { show: false },
          axisLabel: { color: '#5F6673', fontFamily: CHART_FONT, fontSize: 11 },
        },
        yAxis: {
          type: 'value',
          axisLine: { show: false },
          axisTick: { show: false },
          axisLabel: { color: '#5F6673', fontFamily: CHART_FONT, fontSize: 11 },
          splitLine: { lineStyle: { color: '#EDF1F5' } },
        },
        series,
      },
      emptyReason: '',
      keyYears,
      keyRows,
    }
  }, [preview, regionFilter])

  /** 预览数据里的地区列（有则提供地区筛选）与单位（有 Units 列时取唯一值） */
  const previewMeta = useMemo(() => {
    const cols: string[] = preview?.columns || []
    const rows = preview?.rows || []
    const regionCol = cols.find((c) => c.toLowerCase() === 'region')
    const unitCol = cols.find((c) => c.toLowerCase() === 'units' || c.toLowerCase() === 'unit')
    const regions = regionCol
      ? Array.from(new Set(rows.map((row) => String(row[regionCol] ?? '')).filter(Boolean))).sort()
      : []
    const units = unitCol ? Array.from(new Set(rows.map((row) => String(row[unitCol] ?? '')).filter(Boolean))) : []
    return { regions, unit: units.length === 1 ? units[0] : units.length > 1 ? units.join('、') : '' }
  }, [preview])

  useEffect(() => {
    setRegionFilter('')
  }, [previewId])

  const exportChartImage = () => {
    const instance = chartRef.current?.getEchartsInstance()
    if (!instance) return
    const url = instance.getDataURL({ type: 'png', pixelRatio: 2, backgroundColor: '#FFFFFF' })
    const link = document.createElement('a')
    link.href = url
    link.download = `${(activeResult?.name || 'chart').replace(/[\/:*?"<>|]+/g, '_')}.png`
    link.click()
  }

  const validationYear = activeRun?.calculated_through || activeRun?.stop_year || 2025

  const tabButton = (key: 'query' | 'compare', label: string) => (
    <button
      type="button"
      aria-pressed={tab === key}
      onClick={() => updateUrlParams({ tab: key })}
    >
      {label}
    </button>
  )

  return (
    <div className="gs-results">
      <StepHeader
        step={4}
        title="结果与对比"
        description="选运行、选指标，看图和数据；切到多运行对比可以横向比较。"
        extra={
          <div className="gs-results__seg" role="group" aria-label="查看方式">
            {tabButton('query', '单次运行')}
            {tabButton('compare', '多运行对比')}
          </div>
        }
      />

      {tab === 'compare' ? (
        <Compare embedded initialSelected={compareSeed} />
      ) : runsError ? (
        <section className="gs-card gs-results__card">
          <Note
            tone="err"
            title="无法读取运行列表"
            description="请确认后端服务正常运行后刷新重试。"
          />
          <div>
            <button
              type="button"
              className="gs-results__preset"
              onClick={() => load().catch(() => setRunsError(true))}
            >
              重试
            </button>
          </div>
        </section>
      ) : !runsLoaded ? (
        <section className="gs-card gs-results__card">
          <Note tone="info">正在读取运行列表…</Note>
        </section>
      ) : !runs.length ? (
        <div className="gs-results__main">
          {excludedUrlRun && (
            <Note
              tone="warn"
              title={`指定的运行 ${excludedUrlRun.run_id} 当前不可用于查询分析`}
              description={excludedRunNote(excludedUrlRun)}
            />
          )}
          <section className="gs-card gs-results__empty">
            <Empty description="暂无可用于分析的 GCAM 运行记录">
              <button type="button" className="gs-results__cta gs-results__cta--inline" onClick={() => nav('/runs')}>
                前往 ③ 检查与运行 →
              </button>
            </Empty>
          </section>
        </div>
      ) : (
        <div className="gs-results__cols">
          <aside className="gs-card gs-results__side" aria-label="选择运行与指标">
            <div className="gs-results__section">
              <div className="gs-results__section-head">
                <h2 className="gs-results__h2">运行</h2>
                <span className="gs-num gs-results__count">可用 {runs.length} 个</span>
              </div>
              <div className="gs-results__runs" role="radiogroup" aria-label="选择运行">
                {runs.map((run) => {
                  const info = runLabelFor(run)
                  const scenario = run.scenario_name || profileNameMap.get(run.profile_id) || run.run_id
                  return (
                    <label
                      key={run.run_id}
                      className={`gs-results__run${runId === run.run_id ? ' is-active' : ''}${
                        info.diagnostic ? ' is-diag' : ''
                      }`}
                    >
                      <input
                        type="radio"
                        name="results-run"
                        className="gs-results__radio"
                        checked={runId === run.run_id}
                        onChange={() => {
                          setRunId(run.run_id)
                          updateUrlParams({ runId: run.run_id })
                        }}
                      />
                      <span className="gs-results__run-body">
                        <span className="gs-results__run-name">{scenario}</span>
                        <span className="gs-mono gs-results__run-id">{run.run_id}</span>
                        <span className={`gs-status ${toneClass(info.lineTone)}`}>
                          <span className="gs-status__dot" />
                          {info.line}
                        </span>
                      </span>
                    </label>
                  )
                })}
              </div>
            </div>

            <div className="gs-results__divider" />

            <div className="gs-results__section">
              <h2 className="gs-results__h2">指标</h2>
              <div className="gs-results__search">
                <label htmlFor="results-search" className="gs-sr">
                  搜索指标
                </label>
                <svg
                  width="16"
                  height="16"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  aria-hidden="true"
                >
                  <circle cx="11" cy="11" r="8" />
                  <path d="m21 21-4.3-4.3" />
                </svg>
                <input
                  id="results-search"
                  type="search"
                  placeholder="搜索指标，如 发电量"
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                />
              </div>

              <div className="gs-results__qlist">
                {queryGroups.length ? (
                  queryGroups.map(([groupName, items]) => (
                    <div className="gs-results__qgroup" key={groupName}>
                      <span className="gs-results__qgroup-title">{groupName}</span>
                      {items.map((q) => (
                        <label
                          key={q.id}
                          className={`gs-results__q${selected.includes(q.id) ? ' is-active' : ''}`}
                        >
                          <span className="gs-results__q-text">{q.title}</span>
                          <input
                            type="checkbox"
                            className="gs-results__check"
                            checked={selected.includes(q.id)}
                            onChange={() => toggleQuery(q.id)}
                            aria-label={q.title}
                          />
                        </label>
                      ))}
                    </div>
                  ))
                ) : (
                  <span className="gs-help">没有匹配的指标</span>
                )}
              </div>

              <div className="gs-results__presets">
                <button
                  type="button"
                  className="gs-results__preset"
                  onClick={() =>
                    setSelected(queries.filter((q) => q.group.includes('GCAM China')).map((q) => q.id))
                  }
                >
                  中国核心包
                </button>
                <button
                  type="button"
                  className="gs-results__preset"
                  onClick={() =>
                    setSelected(queries.filter((q) => /elec|electricity/i.test(q.title)).map((q) => q.id))
                  }
                >
                  电力专题
                </button>
                <button
                  type="button"
                  className="gs-results__preset"
                  onClick={() =>
                    setSelected(queries.filter((q) => /socio|gdp|population/i.test(q.title)).map((q) => q.id))
                  }
                >
                  社会经济
                </button>
                <button type="button" className="gs-results__preset" onClick={() => setSelected(queries.map((q) => q.id))}>
                  全部
                </button>
                <button type="button" className="gs-results__preset" onClick={() => setSelected([])}>
                  清空
                </button>
                <button
                  type="button"
                  className="gs-results__preset"
                  onClick={() => {
                    load().catch(() => setRunsError(true))
                    loadResults().catch(() => setResultsError(true))
                  }}
                >
                  刷新
                </button>
              </div>

              <button
                type="button"
                className="gs-results__cta"
                onClick={runQuery}
                disabled={!runId || running}
              >
                <PlayIcon />
                {running ? '正在启动…' : '运行查询'}
              </button>
            </div>
          </aside>

          <div className="gs-results__main">
            {excludedUrlRun && (
              <Note
                tone="warn"
                title={`链接指定的运行 ${excludedUrlRun.run_id} 不可用于结果分析，已切换至其他可用运行`}
                description={excludedRunNote(excludedUrlRun)}
              />
            )}

            {activeRun && activeRunStatus?.diagnostic && (
              <Note tone="warn" title={`「${activeRun.scenario_name || activeRun.run_id}」仅供诊断。`}>
                {diagnosticExplanation(activeRunStatus.target?.label)}
                <Link to="/runs">查看运行日志</Link>
              </Note>
            )}

            {activeRun?.validation_only && (
              <Note tone="info">
                本次为标准精度快速验证，计算至 {validationYear} 年。新导出结果仅保留实际计算范围。
              </Note>
            )}

            {targetUnknown && (
              <Note tone="info">该历史运行缺少目标搜索配置记录，无法据此证明已满足气候目标。</Note>
            )}

            {(activeRun?.target_error || activeRun?.error) && (
              <Note tone="err">{activeRun.target_error || activeRun.error}</Note>
            )}

            {activeRun?.result_note && <Note tone="info">{activeRun.result_note}</Note>}

            <section className="gs-card gs-card--lg gs-results__chart" aria-labelledby="results-chart-title">
              <div className="gs-results__card-head">
                <div className="gs-results__titlebox">
                  <h2 id="results-chart-title" className="gs-results__title">
                    {activeResult?.name || '数据预览'}
                  </h2>
                  <span className="gs-results__sub">
                    {preview
                      ? `${previewMeta.unit ? `单位：${previewMeta.unit}` : '单位见结果表'} · 已加载 ${preview.rows.length} / ${preview.total} 行${
                          preview.rows.length < preview.total ? '，下载 CSV 或 Excel 查看完整结果。' : '。'
                        }`
                      : '选择左侧指标运行查询，或在上方结果集中查看预览。'}
                  </span>
                </div>
                <div className="gs-results__actions">
                  {previewTab === 'chart' && previewMeta.regions.length > 1 && (
                    <Select
                      size="middle"
                      value={regionFilter}
                      onChange={setRegionFilter}
                      style={{ minWidth: 120 }}
                      aria-label="地区"
                      options={[{ value: '', label: '全部地区' }, ...previewMeta.regions.map((r) => ({ value: r, label: r }))]}
                    />
                  )}
                  {previewId && (
                    <>
                      <a className="gs-results__btn" href={`/api/results/${previewId}/download`}>
                        <DownloadIcon />
                        导出 CSV
                      </a>
                      <a className="gs-results__btn" href={`/api/results/${previewId}/export.xlsx`}>
                        <DownloadIcon />
                        导出 XLSX
                      </a>
                      {previewTab === 'chart' && chartState.option && (
                        <button type="button" className="gs-results__btn" onClick={exportChartImage}>
                          导出图片
                        </button>
                      )}
                    </>
                  )}
                </div>
              </div>

                {preview && preview.rows.length > 0 && (
                  <div className="gs-results__seg gs-results__seg--sm gs-results__viewseg" role="group" aria-label="预览视图">
                    <button
                      type="button"
                      aria-pressed={previewTab === 'chart'}
                      onClick={() => setPreviewTab('chart')}
                    >
                      图表
                    </button>
                    <button
                      type="button"
                      aria-pressed={previewTab === 'table'}
                      onClick={() => setPreviewTab('table')}
                    >
                      表格
                    </button>
                  </div>
                )}
              {!previewId ? (
                <Note tone="info">
                  在左侧选择查询并运行，或点击上方结果表中的“查看预览”。
                </Note>
              ) : previewError ? (
                <Note tone="err" title="无法读取该结果的预览。" />
              ) : !preview ? (
                <Note tone="info" title="正在读取数据预览。" />
              ) : preview.rows.length === 0 ? (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="该查询结果没有数据行" />
              ) : previewTab === 'chart' ? (
                chartState.option ? (
                  <>
                    <ReactECharts ref={chartRef} option={chartState.option} notMerge style={{ height: 360 }} />
                    <span className="gs-help">
                      图表绘制{regionFilter ? `「${regionFilter}」` : '预览'}中的前 {chartState.option.series.length} 行，共 {preview.total} 行。
                    </span>
                  </>
                ) : (
                  <Note tone="info" title={chartState.emptyReason} />
                )
              ) : (
                <div className="gs-results__tbl">
                  <Table
                    size="small"
                    rowKey={(_, i) => String(i)}
                    dataSource={preview.rows}
                    columns={previewColumns}
                    scroll={{ x: 'max-content', y: 420 }}
                    pagination={{ pageSize: 30, showSizeChanger: false }}
                  />
                </div>
              )}
            </section>

            {previewTab === 'chart' && chartState.option && chartState.keyYears.length > 0 && (
              <section className="gs-card gs-results__card" aria-labelledby="results-keyyears-title">
                <div className="gs-results__card-headline">
                  <h2 id="results-keyyears-title" className="gs-results__card-title">
                    关键年份
                  </h2>
                  <span className="gs-results__sub">仅列出数据中存在的年份 · {previewMeta.unit ? `单位：${previewMeta.unit}` : '单位见结果表'}</span>
                </div>
                <div className="gs-tbl-wrap">
                  <table className="gs-tbl gs-results__keytbl">
                    <thead>
                      <tr>
                        <th scope="col">序列</th>
                        {chartState.keyYears.map((year) => (
                          <th scope="col" className="gs-num" key={year}>
                            {year}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {chartState.keyRows.map((row) => (
                        <tr key={row.name}>
                          <td>
                            <span className="gs-results__seriesname">
                              <span className="gs-results__swatch" style={{ background: row.color }} />
                              {row.name}
                            </span>
                          </td>
                          {row.values.map((value, index) => (
                            <td className="gs-num" key={`${row.name}-${chartState.keyYears[index]}`}>
                              {formatValue(value)}
                            </td>
                          ))}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            )}

            <section className="gs-card gs-results__card" aria-labelledby="results-list-title">
              <div className="gs-results__card-headline">
                <h2 id="results-list-title" className="gs-results__card-title">
                  已查询结果集
                </h2>
                <span className="gs-results__sub">
                  {results.length ? `${results.length} 份结果` : '还没有查询结果'}
                </span>
              </div>

              {resultsError && <Note tone="err" title="无法读取该运行的已查询结果列表。" />}

              <div className="gs-results__tbl">
                <Table
                  size="small"
                  rowKey="id"
                  dataSource={results}
                  pagination={{ pageSize: 6, showSizeChanger: false }}
                  locale={{ emptyText: '还没有查询结果，请在左侧选择指标并点击“运行查询”' }}
                  columns={[
                    { title: '名称', dataIndex: 'name' },
                    { title: '行数', dataIndex: 'rows', width: 90, align: 'right', className: 'gs-num' },
                    {
                      title: '时间',
                      dataIndex: 'created_at',
                      width: 165,
                      align: 'right',
                      render: (v) => String(v || '').replace('T', ' ').slice(0, 19),
                    },
                    {
                      title: '操作',
                      width: 260,
                      align: 'right',
                      render: (_, r) => (
                        <span className="gs-results__rowops">
                          <button type="button" className="gs-results__rowlink" onClick={() => showPreview(r.id)}>
                            查看预览
                          </button>
                          <span className="gs-results__rowsep">·</span>
                          <button type="button" className="gs-results__rowlink" onClick={() => addToCompare(r.id)}>
                            加入对比
                          </button>
                          <span className="gs-results__rowsep">·</span>
                          <a className="gs-results__rowlink" href={`/api/results/${r.id}/download`}>
                            CSV
                          </a>
                          <a className="gs-results__rowlink" href={`/api/results/${r.id}/export.xlsx`}>
                            XLSX
                          </a>
                        </span>
                      ),
                    },
                  ]}
                />
              </div>
            </section>
          </div>
        </div>
      )}

      <Drawer title="查询日志" open={drawer} onClose={() => setDrawer(false)} width={860}>
        <LogConsole
          jobId={jobId}
          height={540}
          onStatusChange={(nextStatus) => {
            if (jobId && ['success', 'failed', 'cancelled'].includes(nextStatus)) {
              void onQueryJobFinished(jobId, nextStatus)
            }
          }}
        />
      </Drawer>
    </div>
  )
}
