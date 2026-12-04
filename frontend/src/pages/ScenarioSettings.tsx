import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  Button,
  Drawer,
  Dropdown,
  Input,
  Modal,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import {
  CheckOutlined,
  DownOutlined,
  EllipsisOutlined,
  PlusOutlined,
  ReloadOutlined,
  UploadOutlined,
  WarningOutlined,
} from '@ant-design/icons'
import { useSearchParams } from 'react-router-dom'
import { apiGet, apiPost, apiPut, fmtSize } from '../api'
import PolicyFileEditor, { type PolicyDraft } from '../components/PolicyFileEditor'
import PolicyBatchImportModal from '../components/PolicyBatchImportModal'
import { changed, failure, useInputVersion } from '../components/InputChanges'
import ConstraintForm from '../components/ConstraintForm'
import ProvincialCoveragePanel from '../components/ProvincialCoveragePanel'
import { useProfiles } from '../context/ProfileContext'
import { ParameterGrid } from './ParameterTable'
import type { PreflightReport, XmlItem } from '../types'
import { analyzePolicyXml, detectPolicyConflicts, type PolicyAnalysis } from '../utils/policyXml'
import { useFocusFlash } from '../utils/useFocusFlash'

const { Text } = Typography

type RowItem = { name: string; value: string }
const policyPath = (value: string) => ('/' + value.replace(/\\/g, '/')).match(/\/input\/policy\/(.+)$/i)?.[1]
const policyRow = (path: string) => ({ name: path.replace(/\.xml$/i, ''), value: '../input/policy/' + path })
function field(rows: RowItem[], name: string, value: string) {
  return rows.some((r) => r.name === name)
    ? rows.map((r) => (r.name === name ? { ...r, value } : r))
    : [...rows, { name, value }]
}

const TEMPLATE_HINTS: Record<string, string> = {
  'configuration_china.xml': 'Reference（基准）',
  'configuration_china_ssp1.xml': 'SSP1 可持续',
  'configuration_china_ssp2.xml': 'SSP2 中间路线',
  'configuration_china_ssp3.xml': 'SSP3 区域竞争',
  'configuration_china_ssp4.xml': 'SSP4 不平等',
  'configuration_china_ssp5.xml': 'SSP5 化石燃料',
}

const TEMPLATE_NAMES: Record<string, string> = {
  'configuration_china_ssp1.xml': '可持续发展',
  'configuration_china_ssp2.xml': '中间路线',
  'configuration_china_ssp3.xml': '区域竞争',
  'configuration_china_ssp4.xml': '不平等',
  'configuration_china_ssp5.xml': '化石燃料驱动',
}

function templateMeta(value: string) {
  if (value === 'configuration_china.xml' || value === 'configuration.xml') {
    return { code: 'Reference', name: '参考基准' }
  }
  const matched = value.match(/ssp([1-5])/i)
  if (matched) {
    return {
      code: `SSP${matched[1]}`,
      name: TEMPLATE_NAMES[value] || TEMPLATE_HINTS[value]?.replace(/^SSP\d\s*/, '') || value,
    }
  }
  return { code: value.replace(/\.xml$/i, ''), name: value }
}

const displayRegion = (region: string) =>
  region === 'SC' ? '四川' : region === 'CQ' ? '重庆' : region

function regionText(regions: string[]) {
  if (!regions.length) return ''
  const text = regions.slice(0, 5).map(displayRegion).join('、')
  return regions.length > 5 ? `${text} 等 ${regions.length} 个地区` : text
}

function yearText(analysis?: PolicyAnalysis) {
  if (!analysis) return ''
  if (analysis.minYear != null && analysis.maxYear != null) {
    return analysis.minYear === analysis.maxYear
      ? String(analysis.minYear)
      : `${analysis.minYear}–${analysis.maxYear}`
  }
  return analysis.years.join('、')
}

function policyKind(analysis?: PolicyAnalysis) {
  if (!analysis) return ''
  if (analysis.hasExplicitConstraint) return '排放上限'
  if (analysis.entries.some((entry) => entry.fixedTaxYears.length)) return '碳价'
  if (analysis.markets.length) return '政策'
  return ''
}

const MAX_ANALYZE_BYTES = 2 * 1024 * 1024

type CrossPolicyItem = {
  key: string
  profileId: string
  profileName: string
  path: string
  size: number
}

export default function ScenarioSettings({
  id,
  config,
  setConfig,
  xmls,
  refreshPolicies,
  onGoStep3,
  onPreflightChange,
  changedPolicies,
}: {
  id: string
  config: any
  setConfig: React.Dispatch<React.SetStateAction<any>>
  xmls: XmlItem[]
  refreshPolicies: () => Promise<void>
  onGoStep3?: (targetPath: string) => void
  onPreflightChange?: (report: PreflightReport | null) => void
  changedPolicies?: { name: string; type: string }[]
}) {
  const [searchParams] = useSearchParams()
  const { profiles } = useProfiles()
  const [drawerState, setDrawerState] = useState<{ label: string; group: string; source: string } | null>(null)
  const [library, setLibrary] = useState(() => searchParams.get('openPolicy') === '1')
  const [creating, setCreating] = useState(false)
  const [advice, setAdvice] = useState<string[]>([])
  const [preflight, setPreflight] = useState<PreflightReport | null>(null)
  const [policyInfo, setPolicyInfo] = useState<{ source: string; file: string; description: string }[]>([])
  const version = useInputVersion()
  useFocusFlash(searchParams.get('focus'))

  useEffect(() => {
    if (searchParams.get('openPolicy') === '1') setLibrary(true)
  }, [searchParams])

  useEffect(() => {
    let live = true
    const timer = setTimeout(
      () =>
        apiPost(`/api/profiles/${id}/input-advice`, config)
          .then((v) => {
            if (live) {
              setAdvice(v.warnings || [])
              setPreflight(v.preflight || null)
              const info: { source: string; file: string; description: string }[] = v.policies || []
              setPolicyInfo(info)
              info.forEach((item) => {
                const rel = policyPath(item.file)
                if (rel) policyInfoCache.current.set(rel, item)
              })
              onPreflightChange?.(v.preflight || null)
            }
          })
          .catch((e) => {
            if (live) {
              if (e?.response?.data?.code === 'busy') {
                message.warning(e.response?.data?.detail || '系统正忙，请稍后再试')
                return
              }
              setAdvice([failure(e)])
              setPreflight(null)
              onPreflightChange?.(null)
            }
          }),
      200,
    )
    return () => {
      live = false
      clearTimeout(timer)
    }
  }, [id, version, config, onPreflightChange])

  const openDrawer = (label: string, group: string, source = '') => {
    setDrawerState({ label, group, source })
  }

  const [search, setSearch] = useState('')
  const [file, setFile] = useState<PolicyDraft | null>(null)
  const [batchFiles, setBatchFiles] = useState<{ name: string; text: string }[] | null>(null)
  const [dragActive, setDragActive] = useState(false)
  const [extra, setExtra] = useState<string[]>([])
  const [templateBusy, setTemplateBusy] = useState(false)
  const [template, setTemplate] = useState<string>()
  const [recentlyDisabled, setRecentlyDisabled] = useState<string[]>([])
  const importRef = useRef<HTMLInputElement>(null)
  const openId = useRef(0)
  const analysisCache = useRef(new Map<string, PolicyAnalysis>())
  const policyInfoCache = useRef(new Map<string, { source: string; file: string; description: string }>())

  const [crossOpen, setCrossOpen] = useState(false)
  const [crossLoading, setCrossLoading] = useState(false)
  const [crossItems, setCrossItems] = useState<CrossPolicyItem[]>([])
  const [crossSearch, setCrossSearch] = useState('')
  const [crossBusyKey, setCrossBusyKey] = useState('')

  const active = (config.components as RowItem[]).map((r) => policyPath(r.value)).filter((s): s is string => !!s)
  const activeKey = active.join('\0')
  const target = (config.files as RowItem[]).find((r) => r.name === 'policy-target-file')?.value || ''
  const targetPath = policyPath(target) || target
  const findPath = /^(1|true)$/i.test(config.bools.find((r: RowItem) => r.name === 'find-path')?.value || '')
  const all = [...new Set([...active, ...extra, ...xmls.filter((x) => x.kind === 'policy').map((x) => x.path)])]
  const selectedPolicies = policyInfo.filter((p) => config.components.some((c: RowItem) => c.value === p.file))
  const fallbackActive = active.filter(
    (p) => !selectedPolicies.some((sp) => policyPath(sp.file) === p),
  )
  const items = all.filter((path) => path.toLowerCase().includes(search.toLowerCase()))
  const options = all.map((value) => ({ value, label: value }))

  const [activeAnalyses, setActiveAnalyses] = useState<{ path: string; analysis: PolicyAnalysis }[]>([])

  useEffect(() => {
    let cancelled = false
    const paths = activeKey ? activeKey.split('\0') : []
    if (!paths.length) {
      setActiveAnalyses([])
      return
    }
    const timer = setTimeout(async () => {
      const sizeMap = new Map(
        xmls.filter((x) => x.kind === 'policy').map((x) => [x.path, x.size]),
      )
      const results = await Promise.all(
        paths.map(async (rel) => {
          const knownSize = sizeMap.get(rel)
          if (knownSize !== undefined && knownSize > MAX_ANALYZE_BYTES) return null
          try {
            const r = await apiGet<{ text?: string; size?: number }>('/api/xml/content', {
              profile_id: id,
              kind: 'policy',
              path: rel,
            })
            if (!r?.text) return null
            if ((r.size ?? r.text.length) > MAX_ANALYZE_BYTES || r.text.length > MAX_ANALYZE_BYTES) {
              return null
            }
            return { path: rel, analysis: analyzePolicyXml(rel, r.text) }
          } catch {
            return null
          }
        }),
      )
      if (!cancelled) {
        const next = results.filter(
          (item): item is { path: string; analysis: PolicyAnalysis } =>
            !!item && item.analysis.valid,
        )
        next.forEach((item) => analysisCache.current.set(item.path, item.analysis))
        setActiveAnalyses(next)
      }
    }, 150)

    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [id, activeKey, version, xmls])

  const activeCrossConflicts = useMemo(
    () =>
      detectPolicyConflicts(
        activeAnalyses.map((a) => ({ name: a.path, entries: a.analysis.entries })),
      ),
    [activeAnalyses],
  )
  const activeSameMarketWarnings = useMemo(
    () =>
      activeAnalyses.flatMap((a) =>
        a.analysis.sameMarketWarnings.map((w) => `${a.path}：${w}`),
      ),
    [activeAnalyses],
  )
  const explicitConstraintPolicies = useMemo(
    () => activeAnalyses.filter((a) => a.analysis.hasExplicitConstraint).map((a) => a.path),
    [activeAnalyses],
  )
  const findPathConflict = findPath && explicitConstraintPolicies.length > 0
  const conflictMessages = [
    ...activeCrossConflicts,
    ...activeSameMarketWarnings,
    ...(findPathConflict
      ? [
          `已启用的政策（${explicitConstraintPolicies.join('、')}）包含显式 <constraint> 上限，同时开启了「全球气候目标搜索」。两者同时开启可能互相干扰，请确认是否需要关闭 find-path。`,
        ]
      : []),
  ]

  const analysisByPath = useMemo(
    () => new Map(activeAnalyses.map((item) => [item.path, item.analysis])),
    [activeAnalyses],
  )

  const openXml = async (path: string, kind: 'xml' | 'policy' = 'policy') => {
    const request = ++openId.current
    try {
      const r = await apiGet('/api/xml/content', { profile_id: id, kind, path, run_input: kind === 'xml' })
      if (openId.current === request)
        setFile({ path, text: r.text, kind, source: r.source, overlay: r.is_overlay })
    } catch (e: any) {
      message.error(e.response?.data?.detail || '文件读取失败')
    }
  }

  const toggle = (path: string, on: boolean) =>
    setConfig((c: any) => {
      const rows: RowItem[] = c.components
      return {
        ...c,
        components: on
          ? rows.some((r) => policyPath(r.value) === path)
            ? rows
            : [...rows, policyRow(path)]
          : rows.filter((r) => policyPath(r.value) !== path),
      }
    })

  const toggleRow = (path: string, on: boolean) => {
    toggle(path, on)
    setRecentlyDisabled((prev) =>
      on ? prev.filter((item) => item !== path) : [...new Set([...prev, path])],
    )
  }

  const useTemplate = async (name: string) => {
    setTemplateBusy(true)
    try {
      const rows = await apiPost(`/api/profiles/${id}/config/template-components`, {
        template: name,
        components: config.components,
      })
      setConfig((c: any) => ({ ...c, components: rows }))
      setTemplate(name)
      message.success(`已切换基础组件模板为 ${name}`)
    } catch (e: any) {
      if (e?.response?.data?.code === 'busy') {
        message.warning(e.response?.data?.detail || '系统正忙，请稍后再试')
      } else {
        message.error(e.response?.data?.detail || '无法读取模板')
      }
    } finally {
      setTemplateBusy(false)
    }
  }

  const savedFile = async (path: string, root: string, use: boolean) => {
    if (file?.kind !== 'xml') setExtra((prev) => [...new Set([...prev, path])])
    if (use) {
      const next = { ...config }
      if (root === 'policy-target-runner') {
        next.files = field(next.files, 'policy-target-file', policyRow(path).value)
        next.bools = field(next.bools, 'find-path', '1')
      } else if (next.components.some((r: RowItem) => policyPath(r.value) === path)) {
        next.components = next.components.map((r: RowItem) =>
          policyPath(r.value) === path ? { ...r, value: policyRow(path).value } : r,
        )
      } else {
        next.components = [...next.components, policyRow(path)]
      }
      try {
        const result = await apiPut(`/api/profiles/${id}/config`, next)
        setConfig({ ...next, revision: result.revision })
      } catch (error: any) {
        setConfig(next)
        if (error?.response?.data?.code === 'busy') {
          message.warning(error.response?.data?.detail || '系统正忙，请稍后再试')
        }
        throw new Error('文件已保存，配置仍在编辑中。' + (error.response?.data?.detail || '请重试保存配置。'))
      }
    }
    setFile(null)
    changed()
    await refreshPolicies()
  }

  const example = ['spa14_tax.xml', 'carbon_tax_0.xml', '2025_target_finder.xml']
  const addExample = () =>
    setConfig((c: any) => {
      const missing = example.filter((p) => !c.components.some((r: RowItem) => policyPath(r.value) === p))
      return { ...c, components: [...c.components, ...missing.map(policyRow)] }
    })

  const importPolicies = async (fileList: FileList | File[] | null) => {
    if (!fileList || !fileList.length) return
    const rawFiles = Array.from(fileList)
    const xmlFiles = rawFiles.filter((f) => f.name.toLowerCase().endsWith('.xml'))
    if (!xmlFiles.length) {
      message.warning('请选择 .xml 格式的政策文件')
      return
    }
    if (xmlFiles.length < rawFiles.length) {
      message.info(`已忽略 ${rawFiles.length - xmlFiles.length} 个非 .xml 文件`)
    }
    const request = ++openId.current
    const loaded = await Promise.all(
      xmlFiles.map(async (f) => ({ name: f.name, text: await f.text() })),
    )
    if (openId.current !== request) return
    if (loaded.length === 1) {
      setBatchFiles(null)
      setFile({ path: loaded[0].name, text: loaded[0].text })
    } else {
      setFile(null)
      setBatchFiles(loaded)
    }
  }

  const openCrossProfileModal = async () => {
    setCrossOpen(true)
    setCrossSearch('')
    setCrossLoading(true)
    try {
      const others = profiles.filter((p) => p.id !== id)
      const list = await Promise.all(
        others.map(async (other) => {
          try {
            const ov = await apiGet<{ kind: string; path: string; size: number }[]>(
              `/api/profiles/${other.id}/overlay`,
            )
            return ov
              .filter((x) => x.kind === 'policy' && x.path.toLowerCase().endsWith('.xml'))
              .map((x) => ({
                key: `${other.id}\0${x.path}`,
                profileId: other.id,
                profileName: other.name,
                path: x.path,
                size: x.size,
              }))
          } catch {
            return []
          }
        }),
      )
      setCrossItems(list.flat())
    } finally {
      setCrossLoading(false)
    }
  }

  const importFromOtherProfile = async (item: CrossPolicyItem, enableNow: boolean) => {
    setCrossBusyKey(item.key)
    try {
      const res = await apiGet<{ text: string }>('/api/xml/content', {
        profile_id: item.profileId,
        kind: 'policy',
        path: item.path,
      })
      await apiPut('/api/xml/content', {
        profile_id: id,
        kind: 'policy',
        path: item.path,
        text: res.text,
      })
      setExtra((prev) => [...new Set([...prev, item.path])])

      if (enableNow) {
        const analysis = analyzePolicyXml(item.path, res.text)
        const next = {
          ...config,
          files: [...(config.files || [])],
          bools: [...(config.bools || [])],
          components: [...(config.components || [])],
        }
        if (analysis.valid && analysis.rootTag === 'policy-target-runner') {
          next.files = field(next.files, 'policy-target-file', policyRow(item.path).value)
          next.bools = field(next.bools, 'find-path', '1')
        } else if (next.components.some((r: RowItem) => policyPath(r.value) === item.path)) {
          next.components = next.components.map((r: RowItem) =>
            policyPath(r.value) === item.path ? { ...r, value: policyRow(item.path).value } : r,
          )
        } else {
          next.components = [...next.components, policyRow(item.path)]
        }
        const saved = await apiPut(`/api/profiles/${id}/config`, next)
        setConfig({ ...next, revision: saved.revision })
      }

      changed()
      await refreshPolicies()
      message.success(
        enableNow
          ? `已从「${item.profileName}」引入并启用 ${item.path}`
          : `已从「${item.profileName}」引入 ${item.path} 到政策库`,
      )
    } catch (e: any) {
      if (e?.response?.data?.code === 'busy') {
        message.warning(e.response?.data?.detail || '系统正忙，请稍后再试')
      } else {
        message.error(e.response?.data?.detail || e.message || '引入政策失败')
      }
    } finally {
      setCrossBusyKey('')
    }
  }

  const ssp = (config.strings as RowItem[]).find((r) => r.name === 'scenarioName')?.value.match(/SSP([1-5])/i)?.[1]
  const socio = (config.components as RowItem[])
    .map((r) => r.value.split(/[\\/]/).pop() || '')
    .filter((n) => /^socioeconomics_/i.test(n))
  const mismatch =
    ssp &&
    socio.some((n) => /^socioeconomics_(CORE|SSP[1-5])\.xml$/i.test(n)) &&
    !socio.some((n) => n.toUpperCase() === `SOCIOECONOMICS_SSP${ssp}.XML`)

  const socioEntries = (config.components as RowItem[])
    .filter((r) => /(?:^|[\\/])socioeconomics[^\\/]*\.xml$/i.test(r.value))
    .map((r) => {
      const path = r.value.replace(/\\/g, '/')
      const prefix = (config.model_root || '').replace(/\\/g, '/') + '/input/gcamdata/xml/'
      const relative =
        path.match(/^(?:\.\.\/|\.\/)?input\/gcamdata\/xml\/(.+)$/i)?.[1] ||
        (path.toLowerCase().startsWith(prefix.toLowerCase()) ? path.slice(prefix.length) : '')
      return { raw: r.value, relative }
    })
    .filter((entry) => !!entry.relative)

  const inferredTemplate = (() => {
    if (template && (config.templates || []).includes(template)) return template
    const fromSocio = socio
      .map((name) => name.match(/socioeconomics_(?:CHINA_)?(SSP[1-5])\.xml$/i)?.[1])
      .find(Boolean)
    const code = ssp || fromSocio
    const guess = code ? `configuration_china_ssp${code}.xml` : 'configuration_china.xml'
    return (config.templates || []).includes(guess) ? guess : ''
  })()
  const sspCode = ssp
    ? `SSP${ssp}`
    : inferredTemplate.match(/ssp[1-5]/i)?.[0].toUpperCase() || 'Reference'

  const goStep3 = (path: string) => {
    if (onGoStep3) onGoStep3(path)
  }

  const activePolicyRows = [
    ...selectedPolicies.map((p) => ({
      key: p.source,
      name: p.source.split(/[\\/]/).pop() || p.source,
      description: p.description || '已启用政策组件',
      source: p.source,
      file: p.file,
      policyRel: policyPath(p.file),
    })),
    ...fallbackActive.map((rel) => ({
      key: rel,
      name: rel,
      description: '已启用（读取详情中…）',
      source: '',
      file: policyRow(rel).value,
      policyRel: rel,
    })),
  ]

  const policyRows = [
    ...activePolicyRows.map((row) => ({ ...row, on: true })),
    ...recentlyDisabled
      .filter((path) => !active.includes(path))
      .map((path) => {
        const cached = policyInfoCache.current.get(path)
        return {
          key: path,
          name: path,
          description: cached?.description || '已停用（读取详情中…）',
          source: cached?.source || '',
          file: policyRow(path).value,
          policyRel: path,
          on: false,
        }
      }),
  ]

  const filteredCrossItems = crossItems.filter((item) => {
    const q = crossSearch.trim().toLowerCase()
    if (!q) return true
    return (
      item.profileName.toLowerCase().includes(q) ||
      item.path.toLowerCase().includes(q)
    )
  })

  return (
    <>
      <div
        className="gs-scenario__stack"
        onDragOver={(e) => {
          e.preventDefault()
          if (!dragActive) setDragActive(true)
        }}
        onDragLeave={(e) => {
          if (e.currentTarget === e.target || !e.currentTarget.contains(e.relatedTarget as Node)) {
            setDragActive(false)
          }
        }}
        onDrop={(e) => {
          e.preventDefault()
          setDragActive(false)
          void importPolicies(e.dataTransfer.files)
        }}
      >
        {/* 卡片 1：社会经济路线 */}
        <section className="gs-card gs-sec" aria-labelledby="ssp-title">
          <div className="gs-sec__head">
            <h2 id="ssp-title" className="gs-section-title gs-sec__title">
              社会经济路线
            </h2>
            <p className="gs-sec__desc">决定人口与 GDP 输入。切换路线会保留你添加的政策与组件。</p>
          </div>

          <fieldset className="gs-ssp__fieldset">
            <legend className="gs-sr">选择社会经济路线</legend>
            <div className="gs-ssp-grid">
              {(config.templates || []).map((value: string) => {
                const meta = templateMeta(value)
                const selected = value === inferredTemplate
                return (
                  <button
                    type="button"
                    key={value}
                    className={`gs-ssp${selected ? ' gs-ssp--on' : ''}`}
                    aria-pressed={selected}
                    disabled={templateBusy}
                    onClick={() => void useTemplate(value)}
                  >
                    <span className="gs-ssp__top">
                      <span className="gs-ssp__code">{meta.code}</span>
                      {selected && (
                        <span className="gs-ssp__check">
                          <CheckOutlined />
                        </span>
                      )}
                    </span>
                    <span className="gs-ssp__name">{meta.name}</span>
                  </button>
                )
              })}
            </div>
          </fieldset>

          <div className="gs-field-row">
            <div className="gs-field">
              <label htmlFor="scenario-name" className="gs-field__label">
                场景名称（scenarioName）
              </label>
              <Input
                id="scenario-name"
                className="gs-input-mono"
                style={{ height: 40, borderRadius: 10 }}
                value={config.strings.find((r: RowItem) => r.name === 'scenarioName')?.value || ''}
                onChange={(e) =>
                  setConfig({ ...config, strings: field(config.strings, 'scenarioName', e.target.value) })
                }
              />
            </div>
            <div className="gs-field">
              <span className="gs-field__label">人口与 GDP 输入</span>
              <div className="gs-socio">
                <span>
                  随 {sspCode} · <span className="gs-socio__note">{socioEntries.length} 项指定值</span>
                </span>
                <button
                  type="button"
                  className="gs-linkbtn"
                  disabled={!socioEntries.length}
                  onClick={() => {
                    const entry = socioEntries[0]
                    if (entry) openDrawer(entry.relative, '', 'input/gcamdata/xml/' + entry.relative)
                  }}
                >
                  编辑
                </button>
              </div>
            </div>
          </div>

          {mismatch && (
            <div className="gs-banner gs-banner--warn" role="status">
              <span className="gs-banner__text">
                情景名含 SSP{ssp}，但当前社会经济输入为 {socio.join('、')}，请确认是否与研究路线一致。
              </span>
            </div>
          )}
        </section>

        {/* 卡片 2：政策与约束 */}
        <section className="gs-card gs-sec gs-sec--policy" data-focus="policies" aria-labelledby="policy-title">
          <div className="gs-policy__head">
            <div className="gs-sec__head">
              <div className="gs-sec__title-row">
                <h2 id="policy-title" className="gs-section-title gs-sec__title">
                  政策与约束
                </h2>
                <span className="gs-count gs-num">
                  {activePolicyRows.length} / {policyRows.length} 已启用
                </span>
              </div>
              <p className="gs-sec__desc">排放上限、碳价与能源约束。关闭开关即可临时停用，不会删除文件。</p>
            </div>
            <div className="gs-policy__actions">
              <button type="button" className="gs-btn-outline" onClick={() => setCreating(true)}>
                <PlusOutlined />
                新建约束
              </button>
              <Dropdown
                trigger={['click']}
                menu={{
                  items: [
                    { key: 'library', label: library ? '收起政策库' : '从政策库挑选' },
                    { key: 'cross', label: '从其他情景引入' },
                  ],
                  onClick: ({ key }) => {
                    if (key === 'library') setLibrary((value) => !value)
                    if (key === 'cross') void openCrossProfileModal()
                  },
                }}
              >
                <button type="button" className="gs-btn-default">
                  从政策库或其他情景
                  <DownOutlined />
                </button>
              </Dropdown>
            </div>
          </div>

          <button
            type="button"
            className={`gs-dropzone${dragActive ? ' gs-dropzone--active' : ''}`}
            onClick={() => importRef.current?.click()}
          >
            <UploadOutlined style={{ fontSize: 18, color: 'var(--gs-accent)' }} />
            <span className="gs-dropzone__strong">把政策 XML 拖到这里，或点击选择文件</span>
            <span className="gs-dropzone__sub">支持批量，导入前自动核对地区、市场与年份</span>
          </button>

          <input
            ref={importRef}
            type="file"
            accept=".xml"
            multiple
            hidden
            onChange={(e) => {
              void importPolicies(e.target.files)
              e.target.value = ''
            }}
          />

          {conflictMessages.length > 0 && (
            <div className="gs-alert-warn" role="alert">
              <WarningOutlined className="gs-alert-warn__icon" aria-hidden="true" />
              <span className="gs-alert-warn__body">
                <strong>政策之间存在 {conflictMessages.length} 处冲突或重复定义。</strong>
                {conflictMessages.map((message, index) => (
                  <span key={index} className="gs-alert-warn__line">{message}</span>
                ))}
              </span>
            </div>
          )}

          {policyRows.length ? (
            <div className="gs-policy__list">
              {policyRows.map((row) => {
                const analysis =
                  (row.policyRel &&
                    (analysisByPath.get(row.policyRel) || analysisCache.current.get(row.policyRel))) ||
                  undefined
                const title = analysis?.policies[0] || row.name.replace(/\.xml$/i, '')
                const kind = policyKind(analysis)
                const region = analysis ? regionText(analysis.regions) : ''
                const markets = analysis ? analysis.markets.join('、') : ''
                const years = yearText(analysis)
                const hasMeta = !!(region || markets || years)
                const changeType = changedPolicies?.find(
                  (change) => change.name.toLowerCase() === row.name.toLowerCase(),
                )?.type
                const menuItems = [
                  ...(row.source ? [{ key: 'edit', label: '编辑数值' }] : []),
                  ...(row.policyRel ? [{ key: 'view', label: '查看 XML' }] : []),
                  { key: row.on ? 'disable' : 'enable', label: row.on ? '停用' : '启用', danger: row.on },
                ]
                return (
                  <div key={row.key} className={`gs-policy-row${row.on ? '' : ' gs-policy-row--off'}`}>
                    <Switch
                      aria-label={`${row.on ? '停用' : '启用'} ${title}`}
                      checked={row.on}
                      onChange={(value) => {
                        if (row.policyRel) toggleRow(row.policyRel, value)
                      }}
                    />
                    <div className="gs-policy-row__main">
                      <div className="gs-policy-row__titleline">
                        <span className="gs-policy-row__title">{title}</span>
                        {kind && <span className="gs-policy-row__kind">{kind}</span>}
                        {changeType && (
                          <span className="gs-policy-row__note">
                            {changeType === '新增' ? '本次新增' : changeType === '停用' ? '已停用' : '已修改'}
                          </span>
                        )}
                      </div>
                      <span className="gs-mono gs-policy-row__file">{row.name}</span>
                    </div>
                    {hasMeta && (
                      <div className="gs-policy-row__meta">
                        {region && (
                          <span>
                            <span>地区 </span>
                            {region}
                          </span>
                        )}
                        {markets && (
                          <span>
                            <span>市场 </span>
                            <span className="gs-policy-row__market">{markets}</span>
                          </span>
                        )}
                        {years && (
                          <span className="gs-num">
                            <span>年份 </span>
                            {years}
                          </span>
                        )}
                      </div>
                    )}
                    <Dropdown
                      trigger={['click']}
                      menu={{
                        items: menuItems,
                        onClick: ({ key }) => {
                          if (key === 'edit' && row.source) {
                            openDrawer(`政策参数 · ${title}`, '', row.source)
                          } else if (key === 'view' && row.policyRel) {
                            void openXml(row.policyRel)
                          } else if (key === 'disable' && row.policyRel) {
                            toggleRow(row.policyRel, false)
                          } else if (key === 'enable' && row.policyRel) {
                            toggleRow(row.policyRel, true)
                          }
                        },
                      }}
                    >
                      <button type="button" className="gs-iconbtn" aria-label={`${title} 的更多操作`}>
                        <EllipsisOutlined />
                      </button>
                    </Dropdown>
                  </div>
                )
              })}
            </div>
          ) : (
            <p className="gs-sec__desc">尚未启用任何政策组件（即纯基准情景）。可点击「新建约束」或从政策库开启。</p>
          )}

          {library && (
            <div className="gs-library">
              <Space wrap style={{ marginBottom: 10 }}>
                <Input.Search
                  style={{ width: 260 }}
                  placeholder="搜索政策库文件名…"
                  allowClear
                  onChange={(e) => setSearch(e.target.value)}
                />
                <Button icon={<ReloadOutlined />} onClick={refreshPolicies}>
                  刷新政策库
                </Button>
              </Space>
              <Table
                size="small"
                rowKey={(p) => p}
                dataSource={items}
                pagination={{ pageSize: 6, showSizeChanger: false }}
                columns={[
                  {
                    title: '政策库文件（点击可预览或编辑 XML）',
                    render: (_, p) => (
                      <Button type="link" style={{ paddingInline: 0 }} onClick={() => openXml(p)}>
                        {p}
                      </Button>
                    ),
                  },
                  {
                    title: '启用状态',
                    width: 110,
                    render: (_, p) => (
                      <Switch
                        aria-label={`启用 ${p}`}
                        checked={active.includes(p)}
                        onChange={(value) => toggleRow(p, value)}
                      />
                    ),
                  },
                ]}
              />
            </div>
          )}
        </section>

        {/* 卡片 3：全球气候目标搜索 */}
        <section className="gs-card gs-sec gs-sec--target" aria-labelledby="target-title">
          <div className="gs-target__head" data-focus="find-path">
            <div className="gs-sec__head">
              <h2 id="target-title" className="gs-section-title gs-sec__title">
                全球气候目标搜索
              </h2>
              <p className="gs-sec__desc">
                按目标文件迭代调整政策强度并求解全时段。开启后耗时更长，且不能使用快速验证。
              </p>
            </div>
            <Switch
              aria-label="搜索气候目标"
              checked={findPath}
              onChange={(checked) =>
                setConfig({ ...config, bools: field(config.bools, 'find-path', checked ? '1' : '0') })
              }
            />
          </div>

          {findPath && (
            <div className="gs-target__row" data-focus="target-file">
              <div className="gs-target__field">
                <label htmlFor="target-file" className="gs-field__label">
                  目标定义文件
                </label>
                <Select
                  id="target-file"
                  aria-label="目标文件"
                  showSearch
                  value={targetPath || undefined}
                  placeholder="选择目标文件"
                  className="gs-target__select"
                  options={options}
                  onChange={(p) =>
                    setConfig({ ...config, files: field(config.files, 'policy-target-file', policyRow(p).value) })
                  }
                />
              </div>
              <button
                type="button"
                className="gs-target__link"
                disabled={!targetPath || !all.includes(targetPath)}
                onClick={() =>
                  findPath
                    ? openDrawer('全球气候目标', '全球气候目标', policyInfo.find((p) => p.file === target)?.source || '')
                    : openXml(targetPath)
                }
              >
                查看文件
              </button>
            </div>
          )}

          {example.every((p) => all.includes(p)) && (
            <button type="button" className="gs-linkbtn" onClick={addExample}>
              加入模型自带的 2025 碳价示例组件
            </button>
          )}

          {!preflight &&
            advice.map((warning) => (
              <div className="gs-banner gs-banner--warn" key={warning} role="status">
                <span className="gs-banner__text">{warning}</span>
              </div>
            ))}
        </section>

        {preflight?.provincial_coverage?.applicable && (
          <ProvincialCoveragePanel
            profileId={id}
            config={config}
            setConfig={setConfig}
            coverage={preflight.provincial_coverage}
            refreshPolicies={refreshPolicies}
          />
        )}

        {/* 卡片 5：可选的参数与数据入口 */}
        <section className="gs-card gs-sec gs-sec--data" aria-labelledby="data-title">
          <div className="gs-sec__head">
            <h2 id="data-title" className="gs-data__title">
              还要改人口、GDP 或技术参数？
            </h2>
            <p className="gs-data__desc">这些在「参数与数据」里修改，属于可选步骤。</p>
          </div>
          <div className="gs-data__buttons">
            {[
              { label: '设定人口', group: '设定人口' },
              { label: '设定 GDP', group: '设定 GDP' },
              { label: '技术成本与效率', group: '技术成本' },
              { label: '发电占比', group: '发电占比' },
            ].map((entry) => (
              <button
                type="button"
                key={entry.label}
                className="gs-data__link"
                onClick={() =>
                  goStep3('/parameters?' + new URLSearchParams({ tab: 'xml', group: entry.group }).toString())
                }
              >
                {entry.label}
              </button>
            ))}
          </div>
        </section>
      </div>

      <Drawer
        title={drawerState?.label || '编辑参数'}
        open={!!drawerState}
        onClose={() => setDrawerState(null)}
        width={920}
        destroyOnClose
      >
        {drawerState && (
          <ParameterGrid
            key={drawerState.group + drawerState.source}
            pid={id}
            group={drawerState.group}
            initialSource={drawerState.source}
            onExpandFull={(params) => {
              setDrawerState(null)
              goStep3('/parameters?' + new URLSearchParams({ tab: 'xml', ...params }).toString())
            }}
          />
        )}
      </Drawer>

      {creating && (
        <ConstraintForm
          close={() => setCreating(false)}
          preview={(v) => {
            setCreating(false)
            setFile(v)
          }}
        />
      )}

      {file && (
        <PolicyFileEditor
          key={file.path}
          profileId={id}
          file={file}
          close={() => setFile(null)}
          saved={savedFile}
        />
      )}

      {batchFiles && (
        <PolicyBatchImportModal
          profileId={id}
          config={config}
          files={batchFiles}
          close={() => setBatchFiles(null)}
          onImported={async (nextConfig, importedPaths) => {
            if (importedPaths?.length) {
              setExtra((prev) => [...new Set([...prev, ...importedPaths])])
            }
            if (nextConfig) {
              setConfig(nextConfig)
            }
            setBatchFiles(null)
            changed()
            await refreshPolicies()
          }}
        />
      )}

      <Modal
        open={crossOpen}
        title="从其他情景引入政策 XML"
        width={780}
        onCancel={() => setCrossOpen(false)}
        footer={
          <Button onClick={() => setCrossOpen(false)}>关闭</Button>
        }
      >
        <Space direction="vertical" size={10} style={{ width: '100%' }}>
          <Space wrap>
            <Input.Search
              style={{ width: 280 }}
              placeholder="按情景名称或文件名筛选…"
              allowClear
              value={crossSearch}
              onChange={(e) => setCrossSearch(e.target.value)}
            />
            <Button icon={<ReloadOutlined />} loading={crossLoading} onClick={openCrossProfileModal}>
              刷新列表
            </Button>
          </Space>
          <Table
            size="small"
            rowKey="key"
            loading={crossLoading}
            dataSource={filteredCrossItems}
            pagination={{ pageSize: 8, showSizeChanger: false }}
            locale={{ emptyText: '其他情景中暂无已保存的政策 XML 文件' }}
            columns={[
              {
                title: '来源情景名',
                dataIndex: 'profileName',
                width: 180,
                render: (v) => <Text strong>{v}</Text>,
              },
              {
                title: '政策文件名',
                dataIndex: 'path',
                render: (p: string) => (
                  <Space size={6}>
                    <span>{p}</span>
                    {active.includes(p) && <Tag color="blue">当前已启用</Tag>}
                  </Space>
                ),
              },
              {
                title: '大小',
                dataIndex: 'size',
                width: 95,
                render: (s: number) => fmtSize(s),
              },
              {
                title: '操作',
                width: 210,
                render: (_, r) => {
                  const rowBusy = crossBusyKey === r.key
                  return (
                    <Space size={6}>
                      <Button
                        size="small"
                        loading={rowBusy}
                        disabled={!!crossBusyKey && !rowBusy}
                        onClick={() => importFromOtherProfile(r, false)}
                      >
                        引入到政策库
                      </Button>
                      <Button
                        size="small"
                        type="primary"
                        loading={rowBusy}
                        disabled={!!crossBusyKey && !rowBusy}
                        onClick={() => importFromOtherProfile(r, true)}
                      >
                        引入并启用
                      </Button>
                    </Space>
                  )
                },
              },
            ]}
          />
        </Space>
      </Modal>
    </>
  )
}
