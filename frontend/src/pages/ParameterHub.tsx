import React, { useEffect, useState } from 'react'
import { Alert, Button, Space } from 'antd'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { apiGet } from '../api'
import { useProfiles } from '../context/ProfileContext'
import { StepHeader } from '../components/WorkflowChrome'
import InputChanges from '../components/InputChanges'
import { fieldGroups, ParameterGrid } from './ParameterTable'
import DataFiles from './DataFiles'
import XmlBrowser from './XmlBrowser'

type HubTab = 'xml' | 'csv' | 'raw-xml'

const HUB_TABS: { key: HubTab; label: string }[] = [
  { key: 'xml', label: '模型参数' },
  { key: 'csv', label: '底层源数据 CSV' },
  { key: 'raw-xml', label: '原始 XML 源码' },
]

const HUB_DESCRIPTION = '按需调整人口、GDP、技术成本与效率或底层 CSV；不需要可以直接跳过。'

const CSV_DOMAINS: { id: string; label: string; modules: string[]; patterns: string[] }[] = [
  { id: 'all', label: '全部领域', modules: [], patterns: [] },
  { id: 'gcam-china', label: '中国省级', modules: ['gcam-china'], patterns: [] },
  { id: 'socio', label: '社会经济', modules: ['socioeconomics'], patterns: [] },
  {
    id: 'energy',
    label: '能源资源',
    modules: ['energy'],
    patterns: ['resource', 'supply', 'price', 'trade', 'refin', 'liquids', 'gas', 'coal', 'oil', 'uranium', 'hydro', 'wind', 'solar', 'geo', 'bio'],
  },
  {
    id: 'electricity',
    label: '电力',
    modules: ['gcam-china', 'energy'],
    patterns: ['elec', 'load', 'grid', 'nuclear', 'vintage', 'A23.elec'],
  },
  {
    id: 'industry',
    label: '工业',
    modules: ['gcam-china', 'energy'],
    patterns: ['industry', 'cement', 'steel', 'chemical', 'aluminum', 'paper', 'food_processing', 'Fert', 'A323'],
  },
  {
    id: 'buildings',
    label: '建筑',
    modules: ['gcam-china', 'energy'],
    patterns: ['A44', 'building', 'floorspace', 'HDDCDD', 'L245'],
  },
  {
    id: 'transport',
    label: '交通',
    modules: ['gcam-china', 'energy'],
    patterns: ['transport', 'trn', 'A54', 'UCD'],
  },
  { id: 'aglu', label: '农业与土地', modules: ['aglu'], patterns: [] },
  { id: 'water', label: '水资源', modules: ['water'], patterns: [] },
  { id: 'emissions', label: '排放', modules: ['emissions'], patterns: [] },
]

export default function ParameterHub() {
  const nav = useNavigate()
  const { activeId } = useProfiles()
  const [searchParams, setSearchParams] = useSearchParams()
  const [chinaInput, setChinaInput] = useState('')
  const [domainId, setDomainId] = useState('all')

  const rawTab = searchParams.get('tab')
  const tab: HubTab =
    rawTab === 'xml' || rawTab === 'csv' || rawTab === 'raw-xml'
      ? rawTab
      : searchParams.has('file') || searchParams.has('module')
        ? 'csv'
        : 'xml'

  const group = searchParams.get('group') || ''
  const source = searchParams.get('source') || ''
  const query = searchParams.get('query') || ''
  const file = searchParams.get('file') || ''
  const module = searchParams.get('module') || ''
  const search = searchParams.get('search') || ''

  useEffect(() => {
    if (!activeId) {
      setChinaInput('')
      return
    }
    let live = true
    apiGet<{ socioeconomics?: string[] }>(`/api/profiles/${activeId}/run-inputs`)
      .then((res) => {
        if (!live) return
        const found = res?.socioeconomics?.find((s) => /^socioeconomics_CHINA.*\.xml$/i.test(s)) || ''
        setChinaInput(found)
      })
      .catch(() => {
        if (live) setChinaInput('')
      })
    return () => {
      live = false
    }
  }, [activeId])

  const updateParams = (patch: Record<string, string | null>) => {
    const next = new URLSearchParams(searchParams)
    Object.entries(patch).forEach(([k, v]) => {
      if (v) next.set(k, v)
      else next.delete(k)
    })
    setSearchParams(next, { replace: true })
  }

  if (!activeId) {
    return (
      <div className="gs-param-page">
        <StepHeader
          step={2}
          title="参数与数据"
          description={HUB_DESCRIPTION}
          tags={<span className="gs-chip gs-chip--muted">可选</span>}
        />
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
      </div>
    )
  }

  const activeDomain = CSV_DOMAINS.find((d) => d.id === domainId) || CSV_DOMAINS[0]

  return (
    <div key={activeId} className="gs-param-page">
      <StepHeader
        step={2}
        title="参数与数据"
        description={HUB_DESCRIPTION}
        tags={<span className="gs-chip gs-chip--muted">可选</span>}
      />

      <InputChanges pid={activeId} defaultExpanded={false} />

      <div className="gs-param__seg" role="tablist" aria-label="参数与数据视图">
        {HUB_TABS.map((entry) => (
          <button
            key={entry.key}
            type="button"
            role="tab"
            aria-selected={tab === entry.key}
            aria-pressed={tab === entry.key}
            onClick={() => updateParams({ tab: entry.key })}
          >
            {entry.label}
          </button>
        ))}
      </div>

      {tab === 'xml' && (
        <section className="gs-card gs-param__panel" role="tabpanel" aria-label="模型参数">
          <p className="gs-help">
            直接定位并修改当前情景生效 XML 中的地区与年份数值，保存后立即生效，无需重新运行 R 构建。
          </p>
          <Space wrap size={[8, 8]} className="gs-param__filters">
            <Button
              size="small"
              type={!group ? 'primary' : 'default'}
              onClick={() => updateParams({ group: null, source: null })}
            >
              全部
            </Button>
            {Object.keys(fieldGroups).map((g) => (
              <Button
                key={g}
                size="small"
                type={group === g ? 'primary' : 'default'}
                onClick={() => updateParams({ group: g, source: null })}
              >
                {g}
              </Button>
            ))}
          </Space>
          <ParameterGrid
            pid={activeId}
            group={group}
            initialSource={source}
            initialQuery={query}
          />
        </section>
      )}

      {tab === 'csv' && (
        <section className="gs-param__stack" role="tabpanel" aria-label="底层源数据 CSV">
          <p className="gs-help">
            编辑 gcamdata 底层 CSV 源表并写入当前情景覆盖层；下次运行前会自动（或点击上方“生成并查看派生值”）通过 R 重建派生 XML。
          </p>
          <Space wrap size={[6, 6]} className="gs-param__filters">
            {CSV_DOMAINS.map((d) => (
              <Button
                key={d.id}
                size="small"
                type={domainId === d.id ? 'primary' : 'default'}
                onClick={() => {
                  setDomainId(d.id)
                  if (module) updateParams({ module: null })
                }}
              >
                {d.label}
              </Button>
            ))}
          </Space>
          <DataFiles
            embedded
            chinaInput={chinaInput}
            initialModule={module}
            initialFile={file}
            initialSearch={search}
            logicalModules={activeDomain.modules}
            patternFilter={activeDomain.patterns}
          />
        </section>
      )}

      {tab === 'raw-xml' && (
        <section className="gs-param__stack" role="tabpanel" aria-label="原始 XML 源码">
          <p className="gs-help">
            面向高级用户的 XML 源码编辑器：支持查看、校验并覆盖任意 gcamdata 组件、政策文件或额外组件源码。
          </p>
          <XmlBrowser embedded />
        </section>
      )}

      <div className="gs-param__foot">
        <Button onClick={() => nav('/scenario')}>回到情景设定</Button>
        <Button type="primary" onClick={() => nav('/runs')}>
          下一步：检查与运行 →
        </Button>
      </div>
    </div>
  )
}
