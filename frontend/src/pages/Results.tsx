import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Drawer,
  Dropdown,
  Empty,
  Input,
  Select,
  Space,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from 'antd'
import {
  DownOutlined,
  DownloadOutlined,
  PlayCircleOutlined,
  ReloadOutlined,
  SearchOutlined,
} from '@ant-design/icons'
import ReactECharts from 'echarts-for-react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { apiGet, apiPost } from '../api'
import LogConsole from '../components/LogConsole'
import { StepFooter, StepHeader } from '../components/WorkflowChrome'
import { useProfiles } from '../context/ProfileContext'
import Compare from './Compare'
import type { Job, QueryItem, RunInfo } from '../types'

const { Text } = Typography

type ResultRun = RunInfo

type ResultRow = { id: string; name: string; path?: string; rows?: number; created_at?: string }
type ResultPreview = { columns: string[]; rows: Record<string, unknown>[]; total: number; offset: number }

const RUN_STATUS_LABELS: Record<string, string> = {
  success: '完成', failed: '失败', cancelled: '已取消', running: '运行中', pending: '等待中',
  queued: '排队中', interrupted: '已中断', 'dry-run': '仅检查',
}

function describeRun(run: ResultRun) {
  const target = String(run.target_status ?? '').toLowerCase()
  const outcome = String(run.target_outcome ?? '').toLowerCase()
  const resultStatus = run.result_status?.toLowerCase()
  const scope = run.result_scope?.toLowerCase()
  const findPath = run.find_path ?? run.inputs?.find_path
  const diagnostic =
    scope === 'diagnostic' ||
    resultStatus === 'diagnostic' ||
    run.status !== 'success' ||
    ['0', 'failed', 'unmet', 'not_achieved'].includes(target) ||
    outcome === 'not_achieved' ||
    Boolean(run.target_error)
  let targetLabel = '目标未确认'
  let targetColor = 'gold'
  if (run.validation_only) {
    targetLabel = '快速验证 · 目标未确认'
    targetColor = 'orange'
  } else if (['0', 'unmet', 'not_achieved'].includes(target) || outcome === 'not_achieved') {
    targetLabel = '目标未达成'
    targetColor = 'orange'
  } else if (
    target === 'failed' ||
    (Boolean(run.target_error) && !['1', 'confirmed', 'achieved', 'target_met', 'target_achieved'].includes(target))
  ) {
    targetLabel = '目标搜索失败'
    targetColor = 'red'
  } else if (
    findPath === false ||
    ['no_target', 'not_required', 'not_requested', 'not_applicable'].includes(target) ||
    outcome === 'not_applicable'
  ) {
    targetLabel = '无目标'
    targetColor = 'default'
  } else if (
    (['1', 'confirmed', 'achieved', 'target_met', 'target_achieved'].includes(target) || outcome === 'achieved') &&
    !run.target_error &&
    run.status === 'success'
  ) {
    targetLabel = '目标已确认'
    targetColor = 'green'
  } else if (target === 'unknown' || outcome === 'unknown' || (findPath == null && !target)) {
    targetLabel = '目标未知（历史记录）'
    targetColor = 'default'
  }
  return {
    runLabel: RUN_STATUS_LABELS[run.status || ''] || run.status || '未提供',
    targetLabel,
    targetColor,
    diagnostic,
  }
}

const PREVIEW_LIMIT = 300
const CHART_LIMIT = 12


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
  const [group, setGroup] = useState('')
  const [search, setSearch] = useState('')
  const [selected, setSelected] = useState<string[]>([])
  const [results, setResults] = useState<ResultRow[]>([])
  const [resultsError, setResultsError] = useState(false)
  const [preview, setPreview] = useState<ResultPreview | null>(null)
  const [previewId, setPreviewId] = useState('')
  const [previewError, setPreviewError] = useState(false)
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
  const activeRunStatus = activeRun && describeRun(activeRun)
  const activeResult = results.find((result) => result.id === previewId)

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
    const urlMissing = urlRunId ? r.find((x) => x.run_id === urlRunId && !(x.results_available ?? x.status === 'success')) || null : null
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

  const groups = useMemo(() => Array.from(new Set(queries.map((q) => q.group))), [queries])

  const filtered = useMemo(() => {
    let list = queries
    if (group) list = list.filter((q) => q.group === group)
    if (search.trim()) {
      const s = search.toLowerCase()
      list = list.filter((q) => q.title.toLowerCase().includes(s) || q.group.toLowerCase().includes(s))
    }
    return list
  }, [queries, group, search])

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
      message.error(error?.response?.data?.detail || '无法启动查询')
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
    if (!preview?.rows?.length) return { option: null, emptyReason: '该查询结果没有数据行，无法绘图。' }
    const cols: string[] = preview.columns || []
    const years = cols.filter((c) => /^(19|20|21)\d{2}$/.test(c))
    if (!years.length) return { option: null, emptyReason: '该结果没有年份列，无法绘图。' }
    const dimensions = cols.filter((column) => !years.includes(column))
    const series = preview.rows.slice(0, CHART_LIMIT).map((row, index) => {
      const label = dimensions.map((column) => row[column]).filter((value) => value != null && value !== '').join(' / ')
      return {
        name: label ? `${index + 1}. ${label}` : `第 ${index + 1} 行`,
        type: 'line',
        smooth: true,
        data: years.map((year) => {
          const value = row[year]
          if (typeof value !== 'number' && (typeof value !== 'string' || !value.trim())) return null
          const number = Number(value)
          return Number.isFinite(number) ? number : null
        }),
      }
    })
    const hasValues = series.some((item) => item.data.some((value) => value !== null))
    if (!hasValues) return { option: null, emptyReason: '预览行的年份列均无有效数值，无法绘图。' }
    return {
      option: {
        tooltip: { trigger: 'axis' },
        legend: { type: 'scroll', top: 0 },
        grid: { left: 50, right: 20, top: 40, bottom: 30 },
        xAxis: { type: 'category', data: years },
        yAxis: { type: 'value' },
        series,
      },
      emptyReason: '',
    }
  }, [preview])

  return (
    <div>
      <StepHeader
        step={5}
        title="结果与对比"
        description="从 BaseX 数据库查询指标、生成折线图与明细表，支持多运行横向对比及按需导出 CSV / Excel。"
      />

      <Tabs
        activeKey={tab}
        onChange={(nextTab) => updateUrlParams({ tab: nextTab })}
        items={[
          {
            key: 'query',
            label: '单次运行查询与分析',
            children: runsError ? (
              <Card>
                <Alert
                  type="error"
                  showIcon
                  message="无法读取运行列表"
                  description="请确认后端服务正常运行后刷新重试。"
                  action={<Button size="small" onClick={() => load().catch(() => setRunsError(true))}>重试</Button>}
                />
              </Card>
            ) : runsLoaded && !runs.length ? (
              <Card>
                {excludedUrlRun && (
                  <Alert
                    type="warning"
                    showIcon
                    style={{ marginBottom: 16 }}
                    message={`指定的运行 ${excludedUrlRun.run_id} 当前不可用于查询分析`}
                    description={excludedUrlRun.error || '该运行未完整求解或缺少有效 BaseX 结果数据库。'}
                  />
                )}
                <Empty description="暂无可用于分析的 GCAM 运行记录">
                  <Button type="primary" onClick={() => nav('/runs')}>
                    前往 ④ 检查与运行 →
                  </Button>
                </Empty>
              </Card>
            ) : (
              <div>
                {excludedUrlRun && (
                  <Alert
                    type="warning"
                    showIcon
                    style={{ marginBottom: 16 }}
                    message={`链接指定的运行 ${excludedUrlRun.run_id} 不可用于结果分析，已切换至其他可用运行`}
                    description={excludedUrlRun.error || '该运行未完整求解或缺少有效 BaseX 结果数据库。'}
                  />
                )}
                <Card style={{ marginBottom: 16 }}>
                  <Space wrap>
                    <Text strong>选择运行：</Text>
                    <Select
                      style={{ width: 460 }}
                      value={runId || undefined}
                      placeholder="选择有可查询结果的运行"
                      aria-label="选择有可查询结果的运行"
                      onChange={(nextId) => {
                        setRunId(nextId)
                        updateUrlParams({ runId: nextId })
                      }}
                      options={runs.map((r) => {
                        const info = describeRun(r)
                        return {
                          value: r.run_id,
                          label: `${r.scenario_name || r.run_id} · ${profileNameMap.get(r.profile_id) || r.profile_id} · ${String(r.created_at || '').slice(0, 10)} · ${info.runLabel} · ${info.targetLabel}${info.diagnostic ? ' · 仅供诊断' : ''}`,
                        }
                      })}
                    />
                    <Button
                      icon={<ReloadOutlined />}
                      onClick={() => {
                        load().catch(() => setRunsError(true))
                        loadResults().catch(() => setResultsError(true))
                      }}
                    >
                      刷新
                    </Button>
                  </Space>
                </Card>

                {activeRun && activeRunStatus && (
                  <Alert
                    type={activeRunStatus.diagnostic ? 'warning' : 'info'}
                    showIcon
                    style={{ marginBottom: 16 }}
                    message={<Space wrap>
                      <Tag color={activeRun.status === 'success' ? 'green' : 'red'}>运行 · {activeRunStatus.runLabel}</Tag>
                      <Tag color={activeRunStatus.diagnostic ? 'orange' : 'blue'}>结果 · {activeRunStatus.diagnostic ? '可查询，仅供诊断' : '可查询'}</Tag>
                      <Tag color={activeRunStatus.targetColor}>{activeRunStatus.targetLabel}</Tag>
                    </Space>}
                    description={(
                      <Space direction="vertical" size={2}>
                        <Text type="secondary">运行 ID · <Text code>{activeRun.run_id}</Text></Text>
                        {(activeRun.target_status !== undefined || activeRun.result_status) && (
                          <Text type="secondary">
                            {activeRun.target_status !== undefined && `目标状态码 · ${activeRun.target_status}`}
                            {activeRun.target_status !== undefined && activeRun.result_status && '　'}
                            {activeRun.result_status && `结果状态码 · ${activeRun.result_status}`}
                          </Text>
                        )}
                        {activeRunStatus.targetLabel === '目标未知（历史记录）' && (
                          <Text type="secondary">该历史运行缺少目标搜索配置记录，无法据此证明已满足气候目标。</Text>
                        )}
                        {(activeRun.target_error || activeRun.error) && <Text>{activeRun.target_error || activeRun.error}</Text>}
                        {activeRun.result_note && <Text>{activeRun.result_note}</Text>}
                      </Space>
                    )}
                  />
                )}

                {activeRun?.validation_only && (
                  <Alert
                    type="info"
                    showIcon
                    style={{ marginBottom: 16 }}
                    message={`本次为标准精度快速验证，计算至 ${
                      activeRun.calculated_through || activeRun.stop_year || 2025
                    } 年。新导出结果仅保留实际计算范围。`}
                  />
                )}

                <div style={{ display: 'flex', gap: 16, alignItems: 'flex-start' }}>
                  <Card
                    title={`选择查询指标（${queries.length} 条可用）`}
                    style={{ width: 540, flex: '0 0 540px' }}
                    extra={<Tag color="blue">已选 {selected.length}</Tag>}
                  >
                    <Space style={{ marginBottom: 10 }} wrap>
                      <Input
                        prefix={<SearchOutlined />}
                        placeholder="搜索查询标题"
                        value={search}
                        onChange={(e) => setSearch(e.target.value)}
                        allowClear
                        style={{ width: 200 }}
                      />
                      <Select
                        style={{ width: 190 }}
                        value={group || undefined}
                        placeholder="全部查询组"
                        allowClear
                        onChange={setGroup}
                        options={groups.map((g) => ({ value: g, label: g }))}
                      />
                      <Button
                        size="small"
                        onClick={() => setSelected(queries.filter((q) => q.group.includes('GCAM China')).map((q) => q.id))}
                      >
                        中国核心包
                      </Button>
                      <Button
                        size="small"
                        onClick={() => setSelected(queries.filter((q) => /elec|electricity/i.test(q.title)).map((q) => q.id))}
                      >
                        电力专题
                      </Button>
                      <Button
                        size="small"
                        onClick={() => setSelected(queries.filter((q) => /socio|gdp|population/i.test(q.title)).map((q) => q.id))}
                      >
                        社会经济
                      </Button>
                      <Button size="small" onClick={() => setSelected(queries.map((q) => q.id))}>
                        全部
                      </Button>
                      <Button size="small" onClick={() => setSelected([])}>
                        清空
                      </Button>
                    </Space>
                    <Table
                      size="small"
                      rowKey="id"
                      dataSource={filtered}
                      rowSelection={{ selectedRowKeys: selected, onChange: (keys) => setSelected(keys as string[]) }}
                      pagination={{ pageSize: 8, showSizeChanger: false }}
                      columns={[
                        { title: '组', dataIndex: 'group', width: 160, ellipsis: true },
                        { title: '查询', dataIndex: 'title' },
                        { title: '类型', dataIndex: 'tag', width: 140, render: (v) => <Tag>{v}</Tag> },
                      ]}
                    />
                    <Button
                      type="primary"
                      block
                      icon={<PlayCircleOutlined />}
                      loading={running}
                      onClick={runQuery}
                      style={{ marginTop: 12 }}
                      disabled={!runId}
                    >
                      运行选中查询
                    </Button>
                  </Card>

                  <div style={{ flex: 1, minWidth: 0 }}>
                    <Card title="已查询结果集" style={{ marginBottom: 16 }}>
                      {resultsError && (
                        <Alert
                          type="error"
                          showIcon
                          style={{ marginBottom: 12 }}
                          message="无法读取该运行的已查询结果列表。"
                        />
                      )}
                      <Table
                        size="small"
                        rowKey="id"
                        dataSource={results}
                        pagination={{ pageSize: 6 }}
                        locale={{ emptyText: '还没有查询结果，请在左侧选择指标并点击“运行选中查询”' }}
                        columns={[
                          { title: '名称', dataIndex: 'name' },
                          { title: '行数', dataIndex: 'rows', width: 90 },
                          { title: '时间', dataIndex: 'created_at', width: 165, render: (v) => String(v || '').replace('T', ' ').slice(0, 19) },
                          {
                            title: '操作',
                            width: 240,
                            render: (_, r) => (
                              <Space>
                                <Button size="small" type="primary" onClick={() => showPreview(r.id)}>
                                  查看预览
                                </Button>
                                <Button size="small" onClick={() => addToCompare(r.id)}>
                                  加入对比
                                </Button>
                                <Dropdown
                                  menu={{
                                    items: [
                                      {
                                        key: 'csv',
                                        icon: <DownloadOutlined />,
                                        label: <a href={`/api/results/${r.id}/download`}>CSV</a>,
                                      },
                                      {
                                        key: 'xlsx',
                                        icon: <DownloadOutlined />,
                                        label: <a href={`/api/results/${r.id}/export.xlsx`}>Excel</a>,
                                      },
                                    ],
                                  }}
                                >
                                  <Button size="small" icon={<DownloadOutlined />}>
                                    下载 <DownOutlined />
                                  </Button>
                                </Dropdown>
                              </Space>
                            ),
                          },
                        ]}
                      />
                    </Card>

                    <Card
                      title="数据预览"
                      extra={
                        previewId ? (
                          <Space wrap>
                            <Button size="small" icon={<DownloadOutlined />} href={`/api/results/${previewId}/download`}>
                              下载 CSV
                            </Button>
                            <Button size="small" icon={<DownloadOutlined />} href={`/api/results/${previewId}/export.xlsx`}>
                              下载 Excel
                            </Button>
                            <Button size="small" type="primary" ghost onClick={() => addToCompare(previewId)}>
                              去多运行对比 →
                            </Button>
                          </Space>
                        ) : undefined
                      }
                    >
                      {previewId && (
                        <div style={{ marginBottom: 8, overflowWrap: 'anywhere' }}>
                          <Text type="secondary">结果 ID · <Text code>{previewId}</Text></Text>
                          {activeResult?.path && <div><Text type="secondary">来源文件 · {activeResult.path}</Text></div>}
                          {preview && (
                            <div><Text type="secondary">
                              已加载 {preview.rows.length} / {preview.total} 行。
                              {preview.rows.length < preview.total && '下载 CSV 或 Excel 查看完整结果。'}
                            </Text></div>
                          )}
                        </div>
                      )}
                      {preview ? (
                        preview.rows.length === 0 ? (
                          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="该查询结果没有数据行" />
                        ) : (
                          <Tabs
                            items={[
                              {
                                key: 'table',
                                label: '表格',
                                children: (
                                  <Table
                                    size="small"
                                    bordered
                                    rowKey={(_, i) => String(i)}
                                    dataSource={preview.rows}
                                    columns={previewColumns}
                                    scroll={{ x: 'max-content', y: 420 }}
                                    pagination={{ pageSize: 30, showSizeChanger: false }}
                                  />
                                ),
                              },
                              {
                                key: 'chart',
                                label: '图表',
                                children: chartState.option ? (
                                  <>
                                    <Text type="secondary">图表绘制预览中的前 {chartState.option.series.length} 行，共 {preview.total} 行。</Text>
                                    <ReactECharts option={chartState.option} style={{ height: 460 }} />
                                  </>
                                ) : (
                                  <Alert type="info" showIcon message={chartState.emptyReason} />
                                ),
                              },
                            ]}
                          />
                        )
                      ) : previewError ? (
                        <Alert type="error" showIcon message="无法读取该结果的预览。" />
                      ) : (
                        <Alert type="info" showIcon message={previewId ? '正在读取数据预览。' : '在左侧选择查询并运行，或点击上方结果表中的“查看预览”。'} />
                      )}
                    </Card>
                  </div>
                </div>
              </div>
            ),
          },
          {
            key: 'compare',
            label: '多运行横向对比',
            children: <Compare embedded initialSelected={compareSeed} />,
          },
        ]}
      />

      <StepFooter
        prev={{ label: '上一步：④ 检查与运行', onClick: () => nav('/runs') }}
        secondaryNext={{ label: '新建下一对比情景 ①', onClick: () => nav('/profiles') }}
        next={{ label: '回到工作台总览', onClick: () => nav('/') }}
      />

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
