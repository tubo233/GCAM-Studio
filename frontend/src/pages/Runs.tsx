import React, { useEffect, useMemo, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Descriptions,
  Drawer,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd'
import {
  ArrowRightOutlined,
  CheckCircleOutlined,
  PlayCircleOutlined,
  ReloadOutlined,
  StopOutlined,
  ThunderboltOutlined,
  ToolOutlined,
  UnorderedListOutlined,
} from '@ant-design/icons'
import { useLocation, useNavigate } from 'react-router-dom'
import InputChanges from '../components/InputChanges'
import PreflightPanel from '../components/PreflightPanel'
import { apiGet, apiPost } from '../api'
import { useProfiles } from '../context/ProfileContext'
import LogConsole from '../components/LogConsole'
import { StepFooter, StepHeader } from '../components/WorkflowChrome'
import type { Job, PreflightReport, RunInfo } from '../types'

const { Text } = Typography

type RunMode = 'full' | 'fast' | 'dry'

const stageNames: Record<string, string> = {
  build: '生成 XML',
  configure: '准备配置',
  solve: '模型求解',
  output: '写入结果库',
  complete: '完成',
}

const JOB_STATUS: Record<string, { label: string; color: string }> = {
  queued: { label: '排队中', color: 'default' },
  running: { label: '运行中', color: 'blue' },
  success: { label: '已完成', color: 'green' },
  failed: { label: '失败', color: 'red' },
  cancelled: { label: '已取消', color: 'orange' },
}

const RUN_STATUS: Record<string, { label: string; color: string }> = {
  success: { label: '成功', color: 'green' },
  running: { label: '运行中', color: 'blue' },
  queued: { label: '排队中', color: 'default' },
  failed: { label: '失败', color: 'red' },
  cancelled: { label: '已取消', color: 'orange' },
  interrupted: { label: '已中断', color: 'orange' },
  'dry-run': { label: '仅检查', color: 'default' },
}

const JOB_KIND: Record<string, string> = {
  run: '模型运行',
  build: '生成 XML',
  query: '结果查询',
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

function describeTargetStatus(run: RunInfo): { label: string; color: string; diagnostic: boolean } | null {
  if (run.validation_only) {
    return { label: '快速验证 · 目标未确认', color: 'orange', diagnostic: false }
  }
  const status = run.status || ''
  if (['running', 'queued', 'dry-run', 'cancelled', 'interrupted'].includes(status)) {
    return null
  }
  const target = String(run.target_status ?? '').toLowerCase()
  const outcome = String(run.target_outcome ?? '').toLowerCase()
  const findPath = run.find_path ?? run.inputs?.find_path
  if (['0', 'unmet', 'not_achieved'].includes(target) || outcome === 'not_achieved') {
    return { label: '目标未达成', color: 'orange', diagnostic: true }
  }
  if (
    target === 'failed' ||
    (Boolean(run.target_error) && !['1', 'confirmed', 'achieved', 'target_met', 'target_achieved'].includes(target))
  ) {
    return { label: '目标搜索失败', color: 'red', diagnostic: true }
  }
  if (
    findPath === false ||
    ['no_target', 'not_required', 'not_requested', 'not_applicable'].includes(target) ||
    outcome === 'not_applicable'
  ) {
    return { label: '无目标', color: 'default', diagnostic: false }
  }
  if (
    (['1', 'confirmed', 'achieved', 'target_met', 'target_achieved'].includes(target) || outcome === 'achieved') &&
    !run.target_error &&
    status === 'success'
  ) {
    return { label: '目标已确认', color: 'green', diagnostic: false }
  }
  if (target === 'unknown' || outcome === 'unknown' || (findPath == null && !target)) {
    return { label: '目标未知（历史记录）', color: 'default', diagnostic: false }
  }
  return { label: '目标未确认', color: 'gold', diagnostic: status !== 'success' }
}

export default function Runs() {
  const nav = useNavigate()
  const { activeId, active, profiles } = useProfiles()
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
      })
      if (isDry) setDryJobIds((prev) => ({ ...prev, [job.id]: true }))
      message.success(isDry ? '已加入仅检查队列（不会求解，将返回完整预检结果）' : '已加入运行队列')
      setActiveJob(job.id)
      setDrawerJobStatus(job.status || '')
      setDrawer(true)
      load()
    } catch (e: any) {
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
          })
          queued += 1
        } catch (e: any) {
          failures.push(`${profileNameMap.get(id) || id}：${e.response?.data?.detail || '提交失败'}`)
        }
      }
      if (queued) {
        message.success(`已排队 ${queued} 个${batchDryRun ? '仅检查' : '运行'}${failures.length ? `，${failures.length} 个失败` : ''}`)
      }
      if (failures.length) {
        message.error(failures.join('；'))
      }
      if (queued || !failures.length) setBatchOpen(false)
      load()
    } finally {
      setBatchBusy(false)
    }
  }

  const cancel = async (id: string) => {
    await apiPost(`/api/jobs/${id}/cancel`)
    message.info('已请求取消')
    load()
  }

  const showJob = (job: Job) => {
    setActiveJob(job.id)
    setDrawerJobStatus(job.status)
    setDrawer(true)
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

  return (
    <div>
      <StepHeader
        step={4}
        title="检查与运行"
        description="核对当前情景与相比上次运行的全部改动，选择运行模式并跟踪 GCAM 求解进度。"
      />

      {!activeId && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message="请先在第 ① 步选择或新建一个情景（Profile）"
          action={
            <Button type="primary" size="small" onClick={() => nav('/profiles')}>
              前往 ① 选择情景
            </Button>
          }
        />
      )}

      {/* 卡片 1：运行前核对 */}
      <Card
        title={`1. 运行前核对 · ${active?.name || '未选择情景'}`}
        style={{ marginBottom: 16 }}
        extra={
          <Space>
            <Button size="small" onClick={() => nav('/scenario')}>
              修改配置 ②
            </Button>
            <Button size="small" onClick={() => nav('/parameters')}>
              调整参数 ③
            </Button>
          </Space>
        }
      >
        {previewError && (
          <Alert
            type="error"
            showIcon
            style={{ marginBottom: 12 }}
            message={previewError}
            action={
              <Button size="small" onClick={() => nav('/scenario')}>
                前往 ② 修改配置
              </Button>
            }
          />
        )}
        {inputs && (
          <Descriptions size="small" bordered column={{ xs: 1, sm: 2 }} style={{ marginBottom: 12 }}>
            <Descriptions.Item label="当前 Profile">{active?.name || activeId}</Descriptions.Item>
            <Descriptions.Item label="场景名">{inputs.scenario_name || '—'}</Descriptions.Item>
            <Descriptions.Item label="社会经济输入" span={2}>
              {inputs.socioeconomics.join('、') || '自定义 / 默认组件'}
            </Descriptions.Item>
            <Descriptions.Item label="已启用政策组件" span={2}>
              <Space wrap size={4}>
                {inputs.policies.length ? (
                  inputs.policies.map((p) => (
                    <Tag color="blue" key={p}>
                      {p}
                    </Tag>
                  ))
                ) : (
                  <Text type="secondary">无（纯基准情景）</Text>
                )}
                {!!inputs.commented_policies.length && (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    （已注释：{inputs.commented_policies.join('、')}）
                  </Text>
                )}
              </Space>
            </Descriptions.Item>
            <Descriptions.Item label="目标搜索状态" span={2}>
              {inputs.find_path ? (
                <Tag color="purple">已开启全时段目标搜索 · {inputs.target_file || '未指定目标文件'}</Tag>
              ) : (
                <Tag>未开启（按预设政策运行）</Tag>
              )}
            </Descriptions.Item>
          </Descriptions>
        )}
        {inputs?.preflight && (
          <div style={{ marginBottom: 12 }}>
            <PreflightPanel report={inputs.preflight} />
          </div>
        )}
        {activeId && (
          <InputChanges key={activeId} pid={activeId} defaultExpanded={true} title="运行前差异核对（相比上次运行）" />
        )}
      </Card>

      {/* 卡片 2：运行模式与启动 */}
      <Card title="2. 运行模式与启动" style={{ marginBottom: 16 }}>
        <div className="run-mode-grid">
          <div
            role="radio"
            aria-checked={runMode === 'full'}
            tabIndex={0}
            className={`run-mode-card${runMode === 'full' ? ' active' : ''}`}
            onClick={() => setRunMode('full')}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault()
                setRunMode('full')
              }
            }}
          >
            <Space style={{ marginBottom: 6 }}>
              <PlayCircleOutlined style={{ color: '#1668dc' }} />
              <Text strong>1. 完整运行（推荐）</Text>
            </Space>
            <div className="muted">求解全部模型时段并生成 BaseX 结果数据库，用于正式分析与跨情景对比。</div>
          </div>

          <div
            role="radio"
            aria-checked={runMode === 'fast'}
            aria-disabled={!!inputs?.find_path}
            tabIndex={inputs?.find_path ? -1 : 0}
            className={`run-mode-card${runMode === 'fast' ? ' active' : ''}${inputs?.find_path ? ' disabled' : ''}`}
            onClick={() => {
              if (!inputs?.find_path) setRunMode('fast')
            }}
            onKeyDown={(e) => {
              if (!inputs?.find_path && (e.key === 'Enter' || e.key === ' ')) {
                e.preventDefault()
                setRunMode('fast')
              }
            }}
          >
            <Space style={{ marginBottom: 6 }}>
              <ThunderboltOutlined style={{ color: inputs?.find_path ? '#94a3b8' : '#d97706' }} />
              <Text strong>2. 快速验证（至 2025）</Text>
            </Space>
            <div className="muted">
              {inputs?.find_path
                ? '已启用目标搜索，需按完整时段求解'
                : '标准精度求解至 2025 年或更早，适合快速排查新政策或参数是否报错。'}
            </div>
          </div>

          <div
            role="radio"
            aria-checked={runMode === 'dry'}
            tabIndex={0}
            className={`run-mode-card${runMode === 'dry' ? ' active' : ''}`}
            onClick={() => setRunMode('dry')}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault()
                setRunMode('dry')
              }
            }}
          >
            <Space style={{ marginBottom: 6 }}>
              <ToolOutlined style={{ color: '#475569' }} />
              <Text strong>3. 仅检查配置（不求解）</Text>
            </Space>
            <div className="muted">仅准备配置与重建必要 XML，不启动 gcam.exe 求解，用于验证路径与文件完整性。</div>
          </div>
        </div>

        {warning && <Alert type="warning" showIcon message={warning} style={{ marginBottom: 12 }} />}

        <Form form={form} layout="inline" initialValues={{ rebuild: false }}>
          <Form.Item name="scenario_name" label="结果名称">
            <Input style={{ width: 220 }} placeholder={inputs?.scenario_name || '使用情景中的场景名'} />
          </Form.Item>
          <Form.Item name="stop_year" label="停止年">
            <InputNumber
              min={2021}
              max={2100}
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
              style={{ width: 165 }}
            />
          </Form.Item>
          <Form.Item name="rebuild" label="强制重建 XML" valuePropName="checked">
            <Switch />
          </Form.Item>
          <Form.Item>
            <Space wrap>
              <Button
                type="primary"
                icon={<PlayCircleOutlined />}
                disabled={
                  !inputs ||
                  (runMode !== 'dry' && !!inputs.preflight?.blocking && !rebuildRequested)
                }
                loading={starting}
                onClick={start}
                title={
                  inputs?.preflight?.blocking && runMode !== 'dry' && !rebuildRequested
                    ? '输入预检未通过，请先修复问题或改用「仅检查配置」'
                    : undefined
                }
              >
                {primaryBtnLabel}
              </Button>
              <Button
                icon={<UnorderedListOutlined />}
                onClick={() => {
                  setBatchChecks({})
                  setBatchDryRun(false)
                  batchForm.resetFields()
                  setBatchOpen(true)
                }}
              >
                多情景批量排队
              </Button>
            </Space>
          </Form.Item>
        </Form>
        <div className="muted" style={{ marginTop: 8 }}>
          修改 CSV 后会自动触发 R 重建派生 XML；队列串行执行，避免多个 GCAM 进程同时占满内存。
        </div>
      </Card>

      {/* 卡片 3：任务队列 */}
      <Card
        title="3. 任务队列"
        extra={
          <Button size="small" icon={<ReloadOutlined />} onClick={load}>
            刷新
          </Button>
        }
        style={{ marginBottom: 16 }}
      >
        <Table
          size="small"
          rowKey="id"
          dataSource={jobs}
          pagination={{ pageSize: 8 }}
          locale={{ emptyText: '当前没有后台任务' }}
          columns={[
            { title: '任务', dataIndex: 'title' },
            {
              title: '类型',
              dataIndex: 'kind',
              width: 100,
              render: (v) => <Tag>{JOB_KIND[v] || v}</Tag>,
            },
            {
              title: '状态',
              dataIndex: 'status',
              width: 110,
              render: (v) => {
                const st = JOB_STATUS[v] || { label: v, color: 'default' }
                return <Tag color={st.color}>{st.label}</Tag>
              },
            },
            { title: '日志行数', dataIndex: 'log_count', width: 90 },
            {
              title: '操作',
              width: 180,
              render: (_, r) => (
                <Space>
                  <Button size="small" onClick={() => showJob(r)}>
                    查看日志
                  </Button>
                  {['queued', 'running'].includes(r.status) && (
                    <Button size="small" danger icon={<StopOutlined />} onClick={() => cancel(r.id)}>
                      取消
                    </Button>
                  )}
                </Space>
              ),
            },
          ]}
        />
      </Card>

      {/* 卡片 4：运行历史 */}
      <Card title="4. 运行历史">
        <Table
          size="small"
          rowKey="run_id"
          dataSource={runs}
          pagination={{ pageSize: 10 }}
          locale={{ emptyText: '尚无运行记录' }}
          columns={[
            { title: 'Run ID', dataIndex: 'run_id', width: 185 },
            {
              title: '所属情景',
              dataIndex: 'profile_id',
              render: (pid) => profileNameMap.get(pid) || pid,
            },
            { title: '场景', dataIndex: 'scenario_name' },
            {
              title: '状态',
              dataIndex: 'status',
              render: (v, r) => {
                const st = RUN_STATUS[v || ''] || { label: v || '未知', color: 'default' }
                const targetInfo = describeTargetStatus(r)
                return (
                  <Space direction="vertical" size={0}>
                    <Space size={4} wrap>
                      <Tag color={st.color}>{st.label}</Tag>
                      {targetInfo && <Tag color={targetInfo.color}>{targetInfo.label}</Tag>}
                    </Space>
                    {r.input_errors?.map((w) => (
                      <Text type="danger" key={w} style={{ fontSize: 11 }}>
                        {w}
                      </Text>
                    ))}
                    {r.input_warnings?.map((w) => (
                      <Text type="warning" key={w} style={{ fontSize: 11 }}>
                        {w}
                      </Text>
                    ))}
                    {r.result_note && r.status !== 'success' && (
                      <Text type="warning" style={{ fontSize: 11 }}>
                        {r.result_note}
                      </Text>
                    )}
                    {r.error && (
                      <Text type="danger" style={{ fontSize: 11 }}>
                        {r.error}
                      </Text>
                    )}
                  </Space>
                )
              },
            },
            { title: '阶段', dataIndex: 'stage', render: (v: string) => stageNames[v] || '—' },
            { title: '耗时', dataIndex: 'elapsed_sec', render: (v) => (v ? `${Math.round(v)} s` : '-') },
            {
              title: '创建时间',
              dataIndex: 'created_at',
              render: (v) => (v ? String(v).replace('T', ' ').slice(0, 19) : '-'),
            },
            {
              title: '操作',
              width: 190,
              render: (_, r) => {
                const canAnalyze = r.results_available ?? r.status === 'success'
                const targetInfo = describeTargetStatus(r)
                return canAnalyze ? (
                  <Space size={6} wrap>
                    <Button
                      type="primary"
                      size="small"
                      onClick={() => nav(`/results?runId=${encodeURIComponent(r.run_id)}`)}
                    >
                      分析结果 →
                    </Button>
                    {r.status !== 'success' && (
                      <Tooltip title={r.result_note || r.target_error || '模型已算完，但政策目标搜索未达标，结果仅供诊断'}>
                        <Tag color="orange">{targetInfo?.label === '目标搜索失败' ? '仅供诊断 · 搜索失败' : '仅供诊断'}</Tag>
                      </Tooltip>
                    )}
                  </Space>
                ) : (
                  <Text type="secondary">—</Text>
                )
              },
            },
          ]}
        />
      </Card>

      <StepFooter
        prev={{ label: '上一步：③ 参数与数据', onClick: () => nav('/parameters') }}
        next={{ label: '下一步：⑤ 结果与对比', onClick: () => nav('/results') }}
      />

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
              <Text>{batchDryRun ? '仅检查配置（不启动 R/GCAM）' : '正式运行（预检不通过的情景会被拦截）'}</Text>
            </Space>
          </Form.Item>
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
                  if (!item) return <Tag>预检中…</Tag>
                  if (item.error) return <Text type="danger">{item.error}</Text>
                  const report = item.inputs?.preflight
                  if (!report) return <Tag>无预检结果</Tag>
                  if (report.blocking) return <Tag color="red">有 {report.error_count || report.errors.length} 个错误</Tag>
                  if (report.errors?.length) return <Tag color="orange">有 {report.errors.length} 个待确认问题</Tag>
                  if (report.warnings?.length) return <Tag color="gold">{report.warnings.length} 条提示</Tag>
                  return <Tag color="green">通过</Tag>
                },
              },
              {
                title: '问题',
                render: (_, row) => {
                  const item = batchChecks[row.id]
                  const report = item?.inputs?.preflight
                  if (!report) return <Text type="secondary">—</Text>
                  const messages = [...(report.errors || []), ...(report.warnings || [])].map((i) => i.message)
                  if (!messages.length) return <Text type="secondary">—</Text>
                  return (
                    <Space direction="vertical" size={2}>
                      {messages.slice(0, 3).map((text, index) => (
                        <Text key={index} type={index < (report.errors?.length || 0) ? 'danger' : 'warning'} style={{ fontSize: 12 }}>
                          {text}
                        </Text>
                      ))}
                      {messages.length > 3 && <Text type="secondary" style={{ fontSize: 12 }}>还有 {messages.length - 3} 条…</Text>}
                    </Space>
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
                运行已完成！前往 ⑤ 结果与对比 →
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
