import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Alert, Button, Card, Collapse, Drawer, Form, Input, Modal, Select, Space, Table, Typography, message } from 'antd'
import { ArrowRightOutlined, DeleteOutlined, PlusOutlined, UploadOutlined } from '@ant-design/icons'
import { apiGet, apiPost, apiPut, http } from '../api'
import { useNavigate, useSearchParams } from 'react-router-dom'
import InputChanges, { changed, filename } from '../components/InputChanges'
import PreflightPanel from '../components/PreflightPanel'
import ScenarioSettings from './ScenarioSettings'
import { StepHeader } from '../components/WorkflowChrome'
import { useProfiles } from '../context/ProfileContext'
import { useWorkflowStatus } from '../context/WorkflowStatusContext'
import { useFocusFlash } from '../utils/useFocusFlash'
import type { PreflightReport, XmlItem } from '../types'

const { Text } = Typography

/** 统一处理提交失败：后端维护状态下 409/busy 用琥珀提示，其余仍是错误提示。 */
function showError(error: any, fallback: string) {
  if (error?.response?.data?.code === 'busy') {
    message.warning(error.response?.data?.detail || '系统正忙，请稍后再试')
    return true
  }
  message.error(error?.response?.data?.detail || fallback)
  return false
}

export default function ConfigEditor() {
  const navigate = useNavigate()
  const { activeId } = useProfiles()
  if (!activeId) {
    return (
      <div className="gs-page">
        <StepHeader
          step={1}
          title="情景设定"
          description="选择社会经济路线，启用政策与约束，决定是否搜索全球气候目标。"
        />
        <Alert
          type="warning"
          showIcon
          message="请先在侧栏顶部选择情景，或到情景库新建一个"
          action={
            <Button type="primary" size="small" onClick={() => navigate('/profiles')}>
              打开情景库
            </Button>
          }
        />
      </div>
    )
  }
  return <ProfileConfig key={activeId} activeId={activeId} />
}

function ProfileConfig({ activeId }: { activeId: string }) {
  const navigate = useNavigate()
  const { active, setActiveId, reload } = useProfiles()
  const { refresh, inputChanges } = useWorkflowStatus()
  const [searchParams] = useSearchParams()
  useFocusFlash(searchParams.get('focus'))
  const fileRef = useRef<HTMLInputElement>(null)
  const [error, setError] = useState('')
  const [config, setConfig] = useState<any>(null)
  const [savedForm, setSavedForm] = useState('')
  const formSignature = (c: any) => JSON.stringify([c.components, c.files, c.strings, c.bools, c.ints, c.doubles])
  useEffect(() => {
    if (config) setSavedForm(formSignature(config))
  }, [config?.revision])

  const [xmls, setXmls] = useState<XmlItem[]>([])
  const [open, setOpen] = useState(false)
  const [advancedOpen, setAdvancedOpen] = useState(false)
  const [addKind, setAddKind] = useState('xml')
  const [addPath, setAddPath] = useState('')
  const [addName, setAddName] = useState('')
  const [saving, setSaving] = useState(false)
  const [copyOpen, setCopyOpen] = useState(false)
  const [copyName, setCopyName] = useState('')
  const [preflight, setPreflight] = useState<PreflightReport | null>(null)

  const hasUnsaved = !!(config && savedForm && savedForm !== formSignature(config))
  const blocking = !!preflight?.blocking
  const changedPolicies = useMemo(() => {
    const list = inputChanges?.recorded && Array.isArray(inputChanges.changes) ? inputChanges.changes : []
    return list
      .filter((change: any) => /\.xml$/i.test(change.source || ''))
      .map((change: any) => ({ name: filename(change.source), type: change.type }))
  }, [inputChanges])

  const load = async () => {
    if (!activeId) return
    const [c, x] = await Promise.all([
      apiGet<any>(`/api/profiles/${activeId}/config`),
      apiGet<XmlItem[]>('/api/catalog/xml', { profile_id: activeId }),
    ])
    setConfig(c)
    setXmls(x)
    setError('')
  }

  useEffect(() => {
    load().catch((e) => setError(e.response?.data?.detail || '配置加载失败'))
  }, [activeId])

  const importConfig = (file?: File) => {
    if (!file) return
    Modal.confirm({
      title: '导入手工主配置',
      content: `用 ${file.name} 替换当前情景的主配置及页面内未保存的编辑？`,
      okText: '导入',
      cancelText: '取消',
      async onOk() {
        const body = new FormData()
        body.append('file', file)
        try {
          const r = await http.put(`/api/profiles/${activeId}/config/import`, body)
          await load()
          changed()
          refresh()
          const count = r.data.data.config_repairs
          message.success(
            [
              '已导入主配置',
              count && `修正 ${count} 处 XML 拼写`,
              r.data.data.rebased_inputs && `已匹配 ${r.data.data.rebased_inputs} 个本机输入文件`,
            ]
              .filter(Boolean)
              .join('，'),
          )
        } catch (e: any) {
          showError(e, '导入失败')
          throw e
        }
      },
    })
  }

  const options = useMemo(
    () => xmls.filter((x) => x.kind === addKind).map((x) => ({ value: x.path, label: `${x.name}  (${x.category})` })),
    [xmls, addKind],
  )

  const persistConfig = async () => {
    if (!activeId || !config) return null
    setSaving(true)
    try {
      const saved = await apiPut(`/api/profiles/${activeId}/config`, config)
      const next = { ...config, revision: saved.revision }
      setConfig(next)
      setSavedForm(formSignature(next))
      changed()
      refresh()
      return saved
    } catch (e: any) {
      showError(e, '保存失败')
      return null
    } finally {
      setSaving(false)
    }
  }

  const save = async (goToRuns = false) => {
    const saved = await persistConfig()
    if (!saved) return
    message.success('配置已保存到当前情景')
    if (goToRuns) {
      try {
        const inputs = await apiGet<{
          revision: string
          preflight?: { blocking?: boolean; errors?: { message: string }[] }
        }>(`/api/profiles/${activeId}/run-inputs`)
        if (inputs.preflight?.blocking) {
          message.error(
            inputs.preflight.errors?.[0]?.message ||
              '输入预检未通过，已阻止启动；请在运行中心查看完整问题。',
          )
          navigate('/runs')
          return
        }
        const job = await apiPost(`/api/profiles/${activeId}/run`, { config_revision: saved.revision })
        navigate('/runs', { state: { jobId: job.id } })
      } catch (e: any) {
        showError(e, '提交运行失败')
      }
    }
  }

  const saveAndNavigate = async (targetPath: string) => {
    if (hasUnsaved) {
      const saved = await persistConfig()
      if (!saved) return
      message.success('已自动保存本步配置')
    }
    navigate(targetPath)
  }

  const openSaveCopy = () => {
    setCopyName(`${active?.name || activeId} 副本`)
    setCopyOpen(true)
  }

  const saveCopy = async () => {
    const name = copyName.trim()
    if (!config || !name) return
    setSaving(true)
    try {
      const copy = await apiPost(`/api/profiles/${activeId}/clone`, { name })
      await apiPut(`/api/profiles/${copy.id}/config`, config)
      await reload()
      setActiveId(copy.id)
      setCopyOpen(false)
      message.success(`已另存并切换到新情景「${name}」`)
    } catch (e: any) {
      showError(e, '另存为失败')
    } finally {
      setSaving(false)
    }
  }

  const addComponent = () => {
    if (!addPath) return message.warning('请选择组件')
    const prefix = addKind === 'xml' ? '../input/gcamdata/xml/' : addKind === 'policy' ? '../input/policy/' : '../input/extra/'
    setConfig({
      ...config,
      components: [...config.components, { name: addName || addPath.replace(/\.xml$/, ''), value: prefix + addPath }],
    })
    setOpen(false)
    setAddPath('')
    setAddName('')
  }

  const updateComponent = (idx: number, key: string, value: string) => {
    const comps = [...config.components]
    comps[idx] = { ...comps[idx], [key]: value }
    setConfig({ ...config, components: comps })
  }

  return (
    <div className="gs-page">
      <StepHeader
        step={1}
        title="情景设定"
        description="选择社会经济路线，启用政策与约束，决定是否搜索全球气候目标。"
        extra={
          config ? (
            hasUnsaved ? (
              <span className="gs-savepill gs-savepill--warn">
                <span className="gs-savepill__dot" />
                有未保存改动
              </span>
            ) : (
              <span className="gs-savepill gs-savepill--ok">
                <span className="gs-savepill__dot" />
                已保存
              </span>
            )
          ) : undefined
        }
      />

      {!config ? (
        <Alert type={error ? 'error' : 'info'} showIcon message={error || '正在加载配置…'} />
      ) : (
        <div className="gs-scenario__cols">
          <div className="gs-scenario__main">
            <ScenarioSettings
              id={activeId}
              config={config}
              setConfig={setConfig}
              xmls={xmls}
              refreshPolicies={async () => {
                setXmls(await apiGet<XmlItem[]>('/api/catalog/xml', { profile_id: activeId }))
              }}
              onGoStep3={saveAndNavigate}
              onPreflightChange={setPreflight}
              changedPolicies={changedPolicies}
            />

            <button type="button" className="gs-adv" data-focus="components" onClick={() => setAdvancedOpen(true)}>
              <span className="gs-adv__text">
                <span className="gs-adv__title">高级：主配置 XML</span>
                <span className="gs-adv__sub">
                  {config.components.length} 个组件的加载顺序、核心文件路径与标量开关；可导入手工 configuration.xml
                </span>
              </span>
              <ArrowRightOutlined style={{ fontSize: 18, color: 'var(--gs-text-3)' }} />
            </button>
          </div>

          <aside className="gs-scenario__side" aria-label="改动与保存">
            <InputChanges pid={activeId} variant="aside" />
            <PreflightPanel report={preflight} variant="aside" titleId="scenario-preflight-title" />

            <section className="gs-card gs-side-card" aria-labelledby="save-title">
              <h2 id="save-title" className="gs-side-title">
                保存与运行
              </h2>
              <p className="gs-side-desc">下一步默认完整运行至 2100，也可改为快速验证或仅检查配置。</p>
              {blocking ? (
                <button
                  type="button"
                  className="gs-save__main"
                  disabled
                  aria-describedby="scenario-preflight-title"
                >
                  先处理运行前检查的问题
                </button>
              ) : (
                <button type="button" className="gs-save__main" disabled={saving} onClick={() => saveAndNavigate('/runs')}>
                  保存并检查运行
                  <ArrowRightOutlined />
                </button>
              )}
              <div className="gs-save__row">
                <Button
                  style={{ flex: 1, height: 40, borderRadius: 10, fontSize: 13.5, fontWeight: 500 }}
                  disabled={!config}
                  loading={saving}
                  onClick={() => save(false)}
                >
                  仅保存
                </Button>
                <Button
                  style={{ flex: 1, height: 40, borderRadius: 10, fontSize: 13.5, fontWeight: 500 }}
                  disabled={!config}
                  loading={saving}
                  onClick={openSaveCopy}
                >
                  另存为新情景
                </Button>
              </div>
              <div className="gs-save__link">
                <button
                  type="button"
                  className="gs-linkbtn"
                  disabled={blocking || saving || !config}
                  onClick={() => save(true)}
                >
                  保存并直接运行
                </button>
              </div>
            </section>
          </aside>
        </div>
      )}

      <Drawer
        title="高级：主配置 XML"
        open={advancedOpen}
        onClose={() => setAdvancedOpen(false)}
        width={960}
        destroyOnClose
      >
        {config && (
          <Space direction="vertical" size="middle" style={{ width: '100%' }}>
            <Alert
              type="info"
              showIcon
              message="用于直接导入 GCAM 手工主配置（configuration*.xml）、调整组件加载顺序或修改标量开关。"
              action={
                <>
                  <input
                    type="file"
                    accept=".xml"
                    hidden
                    ref={fileRef}
                    onChange={(e) => {
                      importConfig(e.target.files?.[0])
                      e.target.value = ''
                    }}
                  />
                  <Button size="small" icon={<UploadOutlined />} onClick={() => fileRef.current?.click()}>
                    导入手工主配置 (.xml)
                  </Button>
                </>
              }
            />
            <Collapse
              defaultActiveKey={['components']}
              items={[
                {
                  key: 'components',
                  label: `情景组件加载顺序 (${config.components.length})`,
                  children: (
                    <>
                      <Space style={{ marginBottom: 10 }} wrap>
                        <Button icon={<PlusOutlined />} onClick={() => setOpen(true)}>
                          添加组件
                        </Button>
                        <Text type="secondary">组件按从上到下的顺序加载；后加载的会覆盖先加载的同名参数。</Text>
                      </Space>
                      <Table
                        size="small"
                        rowKey={(_, i) => String(i)}
                        dataSource={config.components}
                        pagination={false}
                        columns={[
                          {
                            title: '名称',
                            dataIndex: 'name',
                            width: 240,
                            render: (v, _, i) => (
                              <Input size="small" value={v} onChange={(e) => updateComponent(i, 'name', e.target.value)} />
                            ),
                          },
                          {
                            title: '文件',
                            dataIndex: 'value',
                            render: (v, _, i) => (
                              <Input size="small" value={v} onChange={(e) => updateComponent(i, 'value', e.target.value)} />
                            ),
                          },
                          {
                            title: '顺序',
                            width: 160,
                            render: (_, __, i) => (
                              <Space size={4}>
                                {[-1, 1].map((step) => (
                                  <Button
                                    key={step}
                                    size="small"
                                    disabled={i + step < 0 || i + step >= config.components.length}
                                    onClick={() => {
                                      const rows = [...config.components]
                                      rows.splice(i + step, 0, rows.splice(i, 1)[0])
                                      setConfig({ ...config, components: rows })
                                    }}
                                  >
                                    {step < 0 ? '上移' : '下移'}
                                  </Button>
                                ))}
                                <Button
                                  size="small"
                                  danger
                                  icon={<DeleteOutlined />}
                                  onClick={() =>
                                    setConfig({
                                      ...config,
                                      components: config.components.filter((_: any, j: number) => j !== i),
                                    })
                                  }
                                />
                              </Space>
                            ),
                          },
                        ]}
                      />
                    </>
                  ),
                },
                {
                  key: 'files',
                  label: `核心文件路径 (${config.files.length})`,
                  children: (
                    <Table
                      size="small"
                      rowKey="name"
                      dataSource={config.files}
                      pagination={false}
                      columns={[
                        { title: '名称', dataIndex: 'name', width: 220 },
                        {
                          title: '值',
                          dataIndex: 'value',
                          render: (v, r: any) => (
                            <Input
                              size="small"
                              value={v}
                              onChange={(e) => {
                                const files = config.files.map((f: any) =>
                                  f.name === r.name ? { ...f, value: e.target.value } : f,
                                )
                                setConfig({ ...config, files })
                              }}
                            />
                          ),
                        },
                      ]}
                    />
                  ),
                },
                {
                  key: 'scalars',
                  label: '开关与标量参数 (Strings / Bools / Ints / Doubles)',
                  children: (
                    <Space direction="vertical" style={{ width: '100%' }} size={14}>
                      {['strings', 'bools', 'ints', 'doubles'].map((key) => (
                        <Card size="small" title={key} key={key}>
                          <Table
                            size="small"
                            rowKey="name"
                            dataSource={config[key]}
                            pagination={false}
                            columns={[
                              { title: '名称', dataIndex: 'name', width: 260 },
                              {
                                title: '值',
                                dataIndex: 'value',
                                render: (v, r: any) => (
                                  <Input
                                    size="small"
                                    value={v}
                                    onChange={(e) => {
                                      const arr = config[key].map((x: any) =>
                                        x.name === r.name ? { ...x, value: e.target.value } : x,
                                      )
                                      setConfig({ ...config, [key]: arr })
                                    }}
                                  />
                                ),
                              },
                            ]}
                          />
                        </Card>
                      ))}
                    </Space>
                  ),
                },
              ]}
            />
          </Space>
        )}
      </Drawer>

      <Modal title="添加情景组件" open={open} onOk={addComponent} onCancel={() => setOpen(false)} okText="添加">
        <Form layout="vertical">
          <Form.Item label="类型">
            <Select
              value={addKind}
              onChange={(v) => {
                setAddKind(v)
                setAddPath('')
              }}
              options={[
                { value: 'xml', label: 'gcamdata XML' },
                { value: 'policy', label: '政策 XML' },
                { value: 'extra', label: '额外组件' },
              ]}
            />
          </Form.Item>
          <Form.Item label="文件">
            <Select
              showSearch
              optionFilterProp="label"
              value={addPath || undefined}
              onChange={setAddPath}
              options={options}
              style={{ width: '100%' }}
            />
          </Form.Item>
          <Form.Item label="组件名称（可选）">
            <Input value={addName} onChange={(e) => setAddName(e.target.value)} placeholder="例如 carbon_tax" />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title="另存为新情景"
        open={copyOpen}
        onOk={saveCopy}
        confirmLoading={saving}
        okButtonProps={{ disabled: !copyName.trim() }}
        onCancel={() => setCopyOpen(false)}
        okText="保存并切换"
      >
        <Form layout="vertical">
          <Form.Item label="新情景名称">
            <Input value={copyName} onChange={(e) => setCopyName(e.target.value)} placeholder="输入新情景名称" />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  )
}
