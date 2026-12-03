import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Empty, Table, message } from 'antd'
import ReactECharts from 'echarts-for-react'
import { apiGet } from '../api'
import { useProfiles } from '../context/ProfileContext'
import { describeRunStatus, toneClass } from '../utils/runStatus'
import type { RunInfo } from '../types'

/** §10.1：多序列图表的固定分类色顺序 */
const CHART_COLORS = ['#257DE0', '#F47230', '#00B894', '#F2A600', '#EE7FAC', '#008A17', '#6A4CE2', '#EC4647']
const CHART_FONT = '"Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei", sans-serif'

function RunCheckbox({
  checked,
  indeterminate,
  disabled,
  label,
  onChange,
}: {
  checked: boolean
  indeterminate: boolean
  disabled?: boolean
  label: string
  onChange: () => void
}) {
  const ref = useRef<HTMLInputElement>(null)
  useEffect(() => {
    if (ref.current) ref.current.indeterminate = indeterminate
  }, [indeterminate])
  return (
    <input
      ref={ref}
      type="checkbox"
      className="gs-results__check"
      checked={checked}
      disabled={disabled}
      onChange={onChange}
      aria-label={label}
    />
  )
}

function CompareNote({ children }: { children: React.ReactNode }) {
  return (
    <div role="note" className="gs-results__note gs-results__note--warn">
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
      <span>{children}</span>
    </div>
  )
}

function runLine(run: RunInfo) {
  const status = describeRunStatus(run)
  const target = status.target
  return {
    ...status,
    line: `${target ? target.label : status.run.label}${status.diagnostic ? ' · 仅供诊断' : ''}`,
    lineTone: target ? target.tone : status.run.tone,
  }
}

export default function Compare({
  embedded = false,
  initialSelected,
}: {
  embedded?: boolean
  initialSelected?: string[]
} = {}) {
  const { profiles } = useProfiles()
  const [results, setResults] = useState<any[]>([])
  const [runs, setRuns] = useState<RunInfo[]>([])
  const [selected, setSelected] = useState<string[]>(initialSelected || [])
  const [groupBy, setGroupBy] = useState('total')
  const [section, setSection] = useState('')
  const [sections, setSections] = useState<string[]>([])
  const [rows, setRows] = useState<any[]>([])
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    if (!initialSelected?.length) return
    setSelected((prev) => Array.from(new Set([...prev, ...initialSelected])))
  }, [initialSelected])

  const load = async () => {
    const [list, runList] = await Promise.all([apiGet<any[]>('/api/results'), apiGet<RunInfo[]>('/api/runs')])
    setResults(list)
    setRuns(runList)
  }

  useEffect(() => {
    load()
  }, [])

  const runMap = useMemo(() => {
    const m = new Map<string, RunInfo>()
    runs.forEach((r) => m.set(r.run_id, r))
    return m
  }, [runs])

  const profileNameMap = useMemo(() => {
    const m = new Map<string, string>()
    profiles.forEach((p) => m.set(p.id, p.name))
    return m
  }, [profiles])

  const resultsByRun = useMemo(() => {
    const m = new Map<string, string[]>()
    results.forEach((r) => {
      const list = m.get(r.run_id) || []
      list.push(r.id)
      m.set(r.run_id, list)
    })
    return m
  }, [results])

  const resultRunId = useMemo(() => {
    const m = new Map<string, string>()
    results.forEach((r) => m.set(r.id, r.run_id))
    return m
  }, [results])

  const resultDiagnostic = useMemo(() => {
    const m = new Map<string, boolean>()
    results.forEach((r) => {
      const run = runMap.get(r.run_id)
      m.set(r.id, run ? describeRunStatus(run).diagnostic : false)
    })
    return m
  }, [results, runMap])

  const selectedRunIds = useMemo(() => {
    const ids = new Set<string>()
    selected.forEach((id) => {
      const runId = resultRunId.get(id)
      if (runId) ids.add(runId)
    })
    return Array.from(ids)
  }, [selected, resultRunId])

  const diagnosticRunCount = useMemo(
    () =>
      selectedRunIds.filter((id) => {
        const run = runMap.get(id)
        return !!run && describeRunStatus(run).diagnostic
      }).length,
    [selectedRunIds, runMap],
  )

  const toggleRun = (ids: string[]) => {
    if (!ids.length) return
    const allSelected = ids.every((id) => selected.includes(id))
    setSelected((prev) =>
      allSelected ? prev.filter((id) => !ids.includes(id)) : Array.from(new Set([...prev, ...ids])),
    )
  }

  const runCompare = async (sec = section, gb = groupBy) => {
    if (selected.length < 2) return message.warning('请至少选择两个结果')
    setLoading(true)
    try {
      const r = await apiGet<any>('/api/compare/results', { ids: selected.join(','), section: sec, group_by: gb })
      setSections(r.sections || [])
      const nextSection = sec || (r.sections || [])[0] || ''
      if (nextSection !== sec) {
        setSection(nextSection)
        const r2 = await apiGet<any>('/api/compare/results', {
          ids: selected.join(','),
          section: nextSection,
          group_by: gb,
        })
        setRows(r2.rows || [])
      } else {
        setRows(r.rows || [])
      }
    } finally {
      setLoading(false)
    }
  }

  const chartOption = useMemo(() => {
    if (!rows.length) return null
    const byName = new Map<string, Map<number, number>>()
    rows.forEach((r) => {
      const base = groupBy === 'total' ? r.name : `${r.name} · ${r.group}`
      const label = `${base}${resultDiagnostic.get(r.result_id) ? '（仅供诊断）' : ''}`
      const cur = byName.get(label) || new Map<number, number>()
      cur.set(r.year, (cur.get(r.year) || 0) + r.value)
      byName.set(label, cur)
    })
    const years = Array.from(new Set(rows.map((r) => r.year))).sort((a, b) => a - b)
    let entries = Array.from(byName.entries())
    if (entries.length > 16) entries = entries.slice(0, 16)
    return {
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
        data: years.map(String),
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
      series: entries.map(([name, vals]) => ({
        name,
        type: 'line',
        smooth: false,
        showSymbol: false,
        lineStyle: { width: 2 },
        data: years.map((y) => vals.get(y) ?? null),
      })),
    }
  }, [rows, groupBy, resultDiagnostic])

  const content = (
    <div className="gs-results__cols">
      <aside className="gs-card gs-results__side" aria-label="选择运行与结果">
        <div className="gs-results__section">
          <div className="gs-results__section-head">
            <h2 className="gs-results__h2">运行</h2>
            <span className="gs-num gs-results__count">已选 {selectedRunIds.length} 个</span>
          </div>
          <div className="gs-results__runs">
            {runs.length ? (
              runs.map((run) => {
                const info = runLine(run)
                const ids = resultsByRun.get(run.run_id) || []
                const checked = ids.length > 0 && ids.every((id) => selected.includes(id))
                const indeterminate = ids.some((id) => selected.includes(id)) && !checked
                const scenario = run.scenario_name || profileNameMap.get(run.profile_id) || run.run_id
                return (
                  <label
                    key={run.run_id}
                    className={`gs-results__run${checked ? ' is-active' : ''}${
                      info.diagnostic ? ' is-diag' : ''
                    }${ids.length ? '' : ' is-disabled'}`}
                  >
                    <RunCheckbox
                      checked={checked}
                      indeterminate={indeterminate}
                      disabled={!ids.length}
                      label={scenario}
                      onChange={() => toggleRun(ids)}
                    />
                    <span className="gs-results__run-body">
                      <span className="gs-results__run-name">{scenario}</span>
                      <span className="gs-mono gs-results__run-id">{run.run_id}</span>
                      <span className={`gs-status ${toneClass(info.lineTone)}`}>
                        <span className="gs-status__dot" />
                        {info.line}
                      </span>
                      {!ids.length && <span className="gs-help">尚无查询结果</span>}
                    </span>
                  </label>
                )
              })
            ) : (
              <span className="gs-help">暂无运行记录</span>
            )}
          </div>
        </div>

        <div className="gs-results__divider" />

        <div className="gs-results__section">
          <div className="gs-results__section-head">
            <h2 className="gs-results__h2">结果</h2>
            <span className="gs-results__count gs-num">已选 {selected.length} 份</span>
          </div>

          <div className="gs-results__runs">
            {results.length ? (
              results.map((r) => {
                const run = runMap.get(r.run_id)
                const when = String(r.created_at || '').replace('T', ' ').slice(0, 16)
                return (
                  <label
                    key={r.id}
                    className={`gs-results__run${selected.includes(r.id) ? ' is-active' : ''}`}
                  >
                    <input
                      type="checkbox"
                      className="gs-results__check"
                      checked={selected.includes(r.id)}
                      onChange={() => {
                        setSelected((prev) =>
                          prev.includes(r.id) ? prev.filter((id) => id !== r.id) : [...prev, r.id],
                        )
                      }}
                      aria-label={r.name}
                    />
                    <span className="gs-results__run-body">
                      <span className="gs-results__run-name">{r.name}</span>
                      <span className="gs-mono gs-results__run-id">
                        {run?.scenario_name || r.run_id || '—'}
                      </span>
                      <span className="gs-help">
                        {r.rows ?? 0} 行{when ? ` · ${when}` : ''}
                      </span>
                    </span>
                  </label>
                )
              })
            ) : (
              <span className="gs-help">尚无已查询结果，请先在“单次运行”中运行查询</span>
            )}
          </div>

          <div className="gs-results__controls">
            <label className="gs-results__field">
              <span className="gs-results__field-label">聚合方式</span>
              <select
                className="gs-results__select"
                value={groupBy}
                onChange={(e) => {
                  const value = e.target.value
                  setGroupBy(value)
                  if (selected.length >= 2) runCompare(section, value)
                }}
              >
                <option value="total">全部合计</option>
                <option value="region">按区域</option>
                <option value="sector">按部门/燃料</option>
              </select>
            </label>
            <label className="gs-results__field gs-results__field--wide">
              <span className="gs-results__field-label">查询 Section</span>
              <select
                className="gs-results__select"
                value={section || undefined}
                onChange={(e) => {
                  const value = e.target.value
                  setSection(value)
                  if (selected.length >= 2) runCompare(value, groupBy)
                }}
              >
                {!section && <option value="">生成对比后可选或切换查询</option>}
                {sections.map((s) => (
                  <option value={s} key={s}>
                    {s}
                  </option>
                ))}
              </select>
            </label>
            <div className="gs-results__controls-action">
              <button
                type="button"
                className="gs-results__cta gs-results__cta--inline"
                onClick={() => runCompare()}
                disabled={loading}
              >
                {loading ? '正在对比…' : '生成对比'}
              </button>
              <button type="button" className="gs-results__preset" onClick={load}>
                刷新
              </button>
            </div>
          </div>
        </div>
      </aside>

      <div className="gs-results__main">
        {diagnosticRunCount > 0 && (
          <CompareNote>
            <strong>对比里有 {diagnosticRunCount} 个仅供诊断的运行，图例中已标注。</strong>
          </CompareNote>
        )}

        <section className="gs-card gs-card--lg gs-results__chart" aria-labelledby="compare-chart-title">
          <div className="gs-results__card-head">
            <div className="gs-results__titlebox">
              <h2 id="compare-chart-title" className="gs-results__title">
                对比图表
              </h2>
              <span className="gs-results__sub">
                {rows.length ? `${rows.length.toLocaleString()} 行数据 · 按年份对齐` : '选择两个以上结果并点击“生成对比”'}
              </span>
            </div>
          </div>
          {chartOption ? (
            <ReactECharts option={chartOption} style={{ height: 360 }} />
          ) : (
            <Empty description="选择两个以上结果并点击“生成对比”" />
          )}
        </section>

        <section className="gs-card gs-results__card" aria-labelledby="compare-data-title">
          <div className="gs-results__card-headline">
            <h2 id="compare-data-title" className="gs-results__card-title">
              对比数据（{rows.length.toLocaleString()} 行）
            </h2>
          </div>
          <div className="gs-results__tbl">
            <Table
              size="small"
              rowKey={(r, i) => `${r.result_id}-${r.section}-${r.group}-${r.year}-${i}`}
              dataSource={rows}
              pagination={{ pageSize: 30 }}
              columns={[
                { title: '结果', dataIndex: 'name', width: 220, ellipsis: true },
                { title: 'Section', dataIndex: 'section', width: 260, ellipsis: true },
                { title: '分组', dataIndex: 'group', width: 160, ellipsis: true },
                { title: '年份', dataIndex: 'year', width: 90, align: 'right', className: 'gs-num' },
                {
                  title: '值',
                  dataIndex: 'value',
                  align: 'right',
                  className: 'gs-num',
                  render: (v) => Number(v).toPrecision(6),
                },
              ]}
            />
          </div>
        </section>
      </div>
    </div>
  )

  if (embedded) return content

  return (
    <div className="gs-results">
      <h1 className="page-title">跨运行对比</h1>
      <p className="page-sub">
        选择两次或多次运行的查询结果，按年份对齐比较。建议选择同名查询（同一 section），否则单位可能不同。
      </p>
      {content}
    </div>
  )
}
