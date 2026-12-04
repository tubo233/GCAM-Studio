import React, { useEffect, useState } from 'react'
import { Alert, Button, Space } from 'antd'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { apiGet } from '../api'
import { useProfiles } from '../context/ProfileContext'
import { useWorkflowStatus } from '../context/WorkflowStatusContext'
import { StepHeader } from '../components/WorkflowChrome'
import InputChanges from '../components/InputChanges'
import { CSV_DOMAINS } from '../catalog/modelAtlas'
import { fieldGroups, ParameterGrid } from './ParameterTable'
import DataFiles from './DataFiles'
import XmlBrowser from './XmlBrowser'
import SubNav, { parseParamView, type ParamView } from './params/SubNav'
import Atlas from './params/Atlas'
import Sectors from './params/Sectors'
import Policy from './params/Policy'
import Config from './params/Config'
import './params/SubNav.css'

type HubTab = 'xml' | 'csv' | 'raw-xml'

const HUB_TABS: { key: HubTab; label: string }[] = [
  { key: 'xml', label: '模型参数' },
  { key: 'csv', label: '底层源数据 CSV' },
  { key: 'raw-xml', label: '原始 XML 源码' },
]

/** ParamHead.dc.html 的页头说明，2.1–2.5 全部子页共用同一句 */
const HUB_DESCRIPTION =
  'GCAM-China 的全部输入都在这里：常用参数直接改，也可以按模型全景、部门技术、政策市场、配置文件逐层深入。不需要可以直接跳过。'

/**
 * 2.1「模型参数」类别行右端的跳转（F13）：说明同一批参数在别的子页里怎么找。
 * 键与 `fieldGroups` 一致，'' 表示「全部」。
 */
const GROUP_LINKS: Record<string, { label: string; to: string }> = {
  '': { label: '在 2.3 中按部门查看全部参数 →', to: '/parameters?view=sectors' },
  技术成本: { label: '在 2.3 中按部门查看全部成本参数 →', to: '/parameters?view=sectors&cat=cost' },
  技术效率: { label: '在 2.3 中按部门查看全部效率参数 →', to: '/parameters?view=sectors&cat=eff' },
  发电占比: {
    label: '在 2.3 中按部门查看全部电力部门份额参数 →',
    to: '/parameters?view=sectors&cat=shr&node=electricity',
  },
  设定人口: { label: '在 2.2 社会经济模块中查看 →', to: '/parameters?view=atlas&module=socio' },
  '设定 GDP': { label: '在 2.2 社会经济模块中查看 →', to: '/parameters?view=atlas&module=socio' },
  排放与碳价: { label: '在 2.4 政策与碳市场中查看 →', to: '/parameters?view=policy' },
  全球气候目标: { label: '在 2.4 政策与碳市场中查看 →', to: '/parameters?view=policy' },
}

/** 2.1 类别行下面的灰字（Params21.dc.html） */
const GROUP_NOTE =
  '这里是常用参数的快捷入口；同一批数据在 2.3 部门与技术里按「部门 → 子部门 → 技术」完整列出，两边改的是同一份。'

/** 除 2.1 以外的子页，页头提示「本情景已改动 N 处」；N 与侧栏「N 项覆盖改动」同源，为 0 时不显示 */
function ChangeChip({ onBack }: { onBack: () => void }) {
  const { overlayChanges } = useWorkflowStatus()
  if (overlayChanges <= 0) return null
  return (
    <button type="button" className="gs-param__chipbtn" onClick={onBack}>
      本情景已改动 {overlayChanges} 处
    </button>
  )
}

export default function ParameterHub() {
  const nav = useNavigate()
  const { activeId } = useProfiles()
  const [searchParams, setSearchParams] = useSearchParams()
  const [chinaInput, setChinaInput] = useState('')
  const [domainId, setDomainId] = useState('all')

  const view: ParamView = parseParamView(searchParams.get('view'))
  const isQuick = view === 'quick'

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

  const pid = activeId || ''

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

  const switchView = (next: ParamView) => {
    if (next === view) return
    // 2.1 是默认视图，不带 view 参数，保持旧链接干净
    const patch: Record<string, string | null> = { view: next === 'quick' ? null : next }
    if (next === 'quick') {
      // 回到 2.1 时不保留 2.4 / 2.5 的定位参数
      ;['component', 'market', 'file'].forEach((k) => {
        patch[k] = null
      })
    } else {
      // 离开 2.1 时清掉它自己的页签与文件定位参数，避免带到其它子页
      ;['tab', 'module', 'search', 'group', 'source', 'query', 'file'].forEach((k) => {
        patch[k] = null
      })
    }
    updateParams(patch)
  }

  const activeDomain = CSV_DOMAINS.find((d) => d.id === domainId) || CSV_DOMAINS[0]

  // 2.1 类别行右侧的跳转：跟着当前所选类别走（未知类别按「全部」处理）
  const groupLink = GROUP_LINKS[group] || GROUP_LINKS['']

  const wideView = view === 'sectors' || view === 'policy' || view === 'config'

  return (
    <div key={activeId || 'none'} className={`gs-param-page${wideView ? ' gs-param-page--wide' : ''}`}>
      <StepHeader
        step={2}
        title="参数与数据"
        description={HUB_DESCRIPTION}
        tags={<span className="gs-chip gs-chip--muted">可选</span>}
        extra={isQuick ? undefined : <ChangeChip onBack={() => switchView('quick')} />}
      />

      <SubNav view={view} onChange={switchView} onNext={() => nav('/runs')} />

      {!activeId && isQuick && (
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
      )}

      {isQuick && activeId && (
        <>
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
              <div className="gs-param__catsblock">
                <div className="gs-param__cats gs-param__filters">
                  {[{ key: '', label: '全部' }, ...Object.keys(fieldGroups).map((g) => ({ key: g, label: g }))].map(
                    (entry) => (
                      <Button
                        key={entry.key || 'all'}
                        size="small"
                        type={group === entry.key ? 'primary' : 'default'}
                        onClick={() => updateParams({ group: entry.key || null, source: null })}
                      >
                        {entry.label}
                      </Button>
                    ),
                  )}
                  <Link className="gs-param__catslink" to={groupLink.to}>
                    {groupLink.label}
                  </Link>
                </div>
                <p className="gs-param__catsnote">{GROUP_NOTE}</p>
              </div>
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
        </>
      )}

      {view === 'atlas' && <Atlas pid={pid} />}
      {view === 'sectors' && <Sectors pid={pid} />}
      {view === 'policy' && <Policy pid={pid} />}
      {view === 'config' && <Config pid={pid} />}
    </div>
  )
}
