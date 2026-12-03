import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Modal, Spin, message } from 'antd'
import { SearchOutlined } from '@ant-design/icons'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { apiGet, apiPost, apiPut } from '../../api'
import PolicyFileEditor, { type PolicyDraft } from '../../components/PolicyFileEditor'
import PolicyBatchImportModal from '../../components/PolicyBatchImportModal'
import ProvincialCoveragePanel from '../../components/ProvincialCoveragePanel'
import { changed } from '../../components/InputChanges'
import { useFocusFlash } from '../../utils/useFocusFlash'
import type { ProvincialCoverage, XmlItem } from '../../types'
import PolicyPathChart from './policy/PolicyPathChart'
import ProvinceGrid, { ProvinceConclusion } from './policy/ProvinceGrid'
import { PROVINCES, buildProvinceStates } from './policy/provinces'
import {
  GROUP_ORDER,
  errorText,
  fallbackPolicy,
  fallbackSeriesUnit,
  inGroup,
  isMissingEndpoint,
  kindLabel,
  marketStatus,
  marketStatusChip,
  marketStatusLabel,
  normalizePolicy,
  policyMeta,
  policyPath,
  policyRow,
  regionText,
  setField,
  stripPolicyPrefix,
  typeLabelOf,
} from './policy/policyUtils'
import type {
  FindPathInfo,
  MarketItem,
  PoliciesResponse,
  PolicyItem,
  PolicySeriesMarket,
} from './policy/types'
import './Policy.css'

type RowItem = { name: string; value: string }
const GROUP_PREVIEW = 6
/** 后端 B5 还不存在时的灰字提示（设计说明 §5 兜底） */
const BACKEND_NOTE = '需要后端 0.3 才能显示年度路径和连接检查'

export default function Policy({ pid }: { pid: string }) {
  const nav = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const rawFile = searchParams.get('file') || ''
  const paramFile = rawFile ? stripPolicyPrefix(rawFile) : ''
  const paramMarket = searchParams.get('market') || ''
  const paramPv = searchParams.get('pv') || ''

  const [config, setConfig] = useState<any>(null)
  const [items, setItems] = useState<PolicyItem[]>([])
  const [findPathInfo, setFindPathInfo] = useState<FindPathInfo | null>(null)
  const [markets, setMarkets] = useState<MarketItem[]>([])
  const [marketsMissing, setMarketsMissing] = useState(false)
  // 碳市场接口第一次要扫描全部组件，可能比政策列表慢很多：政策先出，市场后到
  const [marketsLoading, setMarketsLoading] = useState(false)
  const [legacy, setLegacy] = useState(false)
  const [loading, setLoading] = useState(!!pid)
  const [busyKey, setBusyKey] = useState('')
  const [query, setQuery] = useState('')
  const [expanded, setExpanded] = useState<Record<string, boolean>>({})
  const [selectedPath, setSelectedPath] = useState('')
  const [selectedMarket, setSelectedMarket] = useState('')
  const [view, setView] = useState<'files' | 'markets'>(
    paramPv === 'markets' || (!paramPv && paramMarket) ? 'markets' : 'files',
  )
  const [series, setSeries] = useState<PolicySeriesMarket[] | null>(null)
  const [seriesLoading, setSeriesLoading] = useState(false)
  const [seriesMissing, setSeriesMissing] = useState(false)
  const [editing, setEditing] = useState<PolicyDraft | null>(null)
  const [batch, setBatch] = useState<{ name: string; text: string }[] | null>(null)
  const [coverageOpen, setCoverageOpen] = useState(false)
  const [coverage, setCoverage] = useState<ProvincialCoverage | null>(null)
  const [coverageLoading, setCoverageLoading] = useState(false)
  const pickRef = useRef<HTMLInputElement>(null)
  const loadId = useRef(0)

  const reportError = useCallback((error: any, fallback: string) => {
    if (error?.response?.data?.code === 'busy') {
      message.warning(error.response?.data?.detail || '系统正忙，请稍后再试')
      return
    }
    if (error?.response?.status === 409) {
      message.warning(errorText(error, fallback))
      return
    }
    message.error(errorText(error, fallback))
  }, [])

  const writeParams = useCallback(
    (patch: Record<string, string | null>) => {
      const next = new URLSearchParams(searchParams)
      Object.entries(patch).forEach(([key, value]) => {
        if (value) next.set(key, value)
        else next.delete(key)
      })
      setSearchParams(next, { replace: true })
    },
    [searchParams, setSearchParams],
  )

  /* ---------- 读取情景配置、政策库、碳市场 ---------- */
  const load = useCallback(
    async (silent = false) => {
      if (!pid) {
        setItems([])
        setMarkets([])
        setConfig(null)
        setLoading(false)
        return
      }
      const request = ++loadId.current
      if (!silent) setLoading(true)
      try {
        const cfg = await apiGet<any>(`/api/profiles/${pid}/config`)
        if (loadId.current !== request) return
        setConfig(cfg)
        const enabledPaths = new Set(
          ((cfg?.components || []) as RowItem[])
            .map((row) => policyPath(row.value))
            .filter((path): path is string => !!path),
        )

        let nextItems: PolicyItem[] = []
        let nextFindPath: FindPathInfo | null = null
        let fallbackMode = false
        try {
          const res = await apiGet<PoliciesResponse>(`/api/profiles/${pid}/policies`)
          nextItems = (res?.items || []).map(normalizePolicy)
          nextFindPath = res?.find_path || null
        } catch (error: any) {
          if (!isMissingEndpoint(error)) throw error
          fallbackMode = true
          const files = await apiGet<XmlItem[]>('/api/catalog/xml', { kind: 'policy', profile_id: pid })
          nextItems = (files || []).map((file) => fallbackPolicy(file, enabledPaths))
        }

        if (loadId.current !== request) return
        // 按分组顺序排好，组内按文件名（字母序）
        const orderIndex = (item: PolicyItem) => GROUP_ORDER.findIndex((group) => inGroup(item, group.label))
        nextItems.sort((a, b) => orderIndex(a) - orderIndex(b) || a.path.localeCompare(b.path))
        setLegacy(fallbackMode)
        setItems(nextItems)
        setFindPathInfo(nextFindPath)
        setLoading(false)

        // 政策列表先显示；碳市场单独读取，读完再补上（换情景时先清掉上一个情景的市场）
        if (fallbackMode) {
          setMarkets([])
          setMarketsMissing(true)
          setMarketsLoading(false)
          return
        }
        if (!silent) setMarkets([])
        setMarketsMissing(false)
        setMarketsLoading(true)
        try {
          const res = await apiGet<{ items?: MarketItem[] }>(`/api/profiles/${pid}/markets`)
          if (loadId.current !== request) return
          setMarkets(res?.items || [])
        } catch (error: any) {
          if (loadId.current !== request) return
          if (isMissingEndpoint(error)) setMarketsMissing(true)
          else reportError(error, '读取碳市场失败')
        } finally {
          if (loadId.current === request) setMarketsLoading(false)
        }
      } catch (error: any) {
        if (loadId.current === request) reportError(error, '读取政策与碳市场失败')
      } finally {
        if (loadId.current === request) setLoading(false)
      }
    },
    [pid, reportError],
  )

  useEffect(() => {
    void load()
  }, [load])

  /* ---------- 选中项与 URL 参数（?file= / ?market= / ?pv=） ---------- */
  useEffect(() => {
    if (!items.length) {
      setSelectedPath('')
      return
    }
    // 默认选中：按列表顺序第一份「已启用且有年度路径」的政策（设计稿默认选中已启用的碳税），
    // 没有就退回第一份
    const preferred = items.find((item) => item.enabled && item.years.length > 0) || items[0]
    setSelectedPath((current) =>
      current && items.some((item) => item.path === current) ? current : preferred.path,
    )
  }, [items])

  useEffect(() => {
    if (!paramFile) return
    setView('files')
    if (items.some((item) => item.path === paramFile)) setSelectedPath(paramFile)
  }, [paramFile, items])

  useEffect(() => {
    if (!paramMarket) return
    setView('markets')
    if (!markets.length || markets.some((market) => market.name === paramMarket)) {
      setSelectedMarket(paramMarket)
    }
  }, [paramMarket, markets])

  useEffect(() => {
    if (paramPv === 'markets' || paramPv === 'files') setView(paramPv)
  }, [paramPv])

  useEffect(() => {
    if (view !== 'markets' || !markets.length) return
    setSelectedMarket((current) =>
      current && markets.some((market) => market.name === current) ? current : markets[0].name,
    )
  }, [view, markets])

  useFocusFlash(paramFile ? `policy-file-${paramFile}` : null, [items])
  useFocusFlash(paramMarket ? `market-${paramMarket}` : null, [markets])

  const selected = useMemo(
    () => items.find((item) => item.path === selectedPath),
    [items, selectedPath],
  )

  /* ---------- 年度路径 ---------- */
  useEffect(() => {
    if (!pid || legacy || !selected) {
      setSeries(null)
      setSeriesMissing(false)
      return
    }
    let live = true
    setSeriesLoading(true)
    setSeriesMissing(false)
    apiGet<{ markets?: PolicySeriesMarket[] }>(`/api/profiles/${pid}/policies/series`, { id: selected.id })
      .then((res) => {
        if (live) setSeries(res?.markets || [])
      })
      .catch((error: any) => {
        if (!live) return
        setSeries(null)
        if (isMissingEndpoint(error)) {
          setSeriesMissing(true)
        } else {
          reportError(error, '读取年度路径失败')
        }
      })
      .finally(() => {
        if (live) setSeriesLoading(false)
      })
    return () => {
      live = false
    }
  }, [pid, legacy, selected, reportError])

  /* ---------- 统计与视图数据 ---------- */
  const enabledCount = items.filter((item) => item.enabled).length
  const unlinkedMarkets = markets.filter((market) => marketStatus(market) !== 'linked').length
  const findPathOn =
    typeof findPathInfo?.enabled === 'boolean'
      ? findPathInfo.enabled
      : ((config?.bools || []) as RowItem[]).some(
          (row) => row.name === 'find-path' && /^(1|true)$/i.test(row.value || ''),
        )
  const findPathMarket = findPathInfo?.market || ''

  const filtered = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    if (!keyword) return items
    return items.filter(
      (item) =>
        item.path.toLowerCase().includes(keyword) ||
        item.name.toLowerCase().includes(keyword) ||
        typeLabelOf(item).toLowerCase().includes(keyword),
    )
  }, [items, query])

  const groups = useMemo(
    () =>
      GROUP_ORDER.map((group) => ({
        label: group.label,
        rows: filtered.filter((item) => inGroup(item, group.label)),
      })).filter((group) => group.rows.length > 0),
    [filtered],
  )

  const currentMarket = useMemo(
    () => markets.find((market) => market.name === selectedMarket) || null,
    [markets, selectedMarket],
  )

  /** 政策文件里声明的市场，对应到 /markets 的连接情况 */
  const declaredMarket = useMemo(() => {
    const name = selected?.markets[0]?.name || ''
    if (!name) return null
    return markets.find((market) => market.name.toLowerCase() === name.toLowerCase()) || null
  }, [selected, markets])

  /* ---------- 启用 / 停用：写回情景配置（与情景设定页同一写法） ---------- */
  const toggleEnabled = async (item: PolicyItem, next: boolean) => {
    if (!config || busyKey) return
    const base = config
    const rows: RowItem[] = base.components || []
    const draft = {
      ...base,
      components: next
        ? rows.some((row) => policyPath(row.value) === item.path)
          ? rows
          : [...rows, policyRow(item.path)]
        : rows.filter((row) => policyPath(row.value) !== item.path),
    }
    setConfig(draft)
    setBusyKey(item.path)
    try {
      const result = await apiPut<any>(`/api/profiles/${pid}/config`, draft)
      setConfig({ ...draft, revision: result?.revision ?? base.revision })
      changed()
      await load(true)
    } catch (error: any) {
      setConfig(base)
      reportError(error, '保存启用状态失败')
      // 409 说明本地配置已过期（别的窗口改过），重新读一次再让用户重试
      if (error?.response?.status === 409) await load(true)
    } finally {
      setBusyKey('')
    }
  }

  /* ---------- 打开编辑器 / 导入文件 ---------- */
  const openEditor = async (item: PolicyItem) => {
    setBusyKey(item.path)
    try {
      const res = await apiGet<{ text: string; source?: string; is_overlay?: boolean }>('/api/xml/content', {
        profile_id: pid,
        kind: 'policy',
        path: item.path,
      })
      setEditing({ path: item.path, text: res.text, kind: 'policy', source: res.source, overlay: res.is_overlay })
    } catch (error: any) {
      reportError(error, '文件读取失败')
    } finally {
      setBusyKey('')
    }
  }

  const savedFile = async (path: string, root: string, use: boolean) => {
    if (!use || !config) {
      setEditing(null)
      changed()
      await load(true)
      return
    }
    const draft = {
      ...config,
      files: [...((config.files || []) as RowItem[])],
      bools: [...((config.bools || []) as RowItem[])],
      components: [...((config.components || []) as RowItem[])],
    }
    const row = policyRow(path)
    if (root === 'policy-target-runner') {
      draft.files = setField(draft.files, 'policy-target-file', row.value)
      draft.bools = setField(draft.bools, 'find-path', '1')
    } else if (draft.components.some((item: RowItem) => policyPath(item.value) === path)) {
      draft.components = draft.components.map((item: RowItem) =>
        policyPath(item.value) === path ? { ...item, value: row.value } : item,
      )
    } else {
      draft.components = [...draft.components, row]
    }
    try {
      const result = await apiPut<any>(`/api/profiles/${pid}/config`, draft)
      setConfig({ ...draft, revision: result?.revision ?? config.revision })
      changed()
    } catch (error: any) {
      reportError(error, '保存情景配置失败')
      throw new Error(errorText(error, '请重试保存配置。'))
    }
    setEditing(null)
    await load(true)
  }

  const pickFiles = async (list: FileList | null) => {
    if (!list || !list.length) return
    const all = Array.from(list)
    const xmls = all.filter((file) => file.name.toLowerCase().endsWith('.xml'))
    if (!xmls.length) {
      message.warning('请选择 .xml 格式的政策文件')
      return
    }
    if (xmls.length < all.length) message.info(`已忽略 ${all.length - xmls.length} 个非 .xml 文件`)
    const loaded = await Promise.all(xmls.map(async (file) => ({ name: file.name, text: await file.text() })))
    setBatch(loaded)
  }

  /* ---------- 省级覆盖检查（复用情景设定页的面板） ---------- */
  const openCoverage = async () => {
    setCoverageOpen(true)
    if (!config) return
    setCoverageLoading(true)
    try {
      const advice = await apiPost<any>(`/api/profiles/${pid}/input-advice`, config)
      setCoverage(advice?.preflight?.provincial_coverage ?? null)
    } catch (error: any) {
      setCoverage(null)
      reportError(error, '省级覆盖检查读取失败')
    } finally {
      setCoverageLoading(false)
    }
  }

  const switchView = (next: 'files' | 'markets') => {
    setView(next)
    writeParams(next === 'markets' ? { pv: 'markets', file: null } : { pv: 'files', market: null })
  }

  const pickFile = (item: PolicyItem) => {
    setView('files')
    setSelectedPath(item.path)
    writeParams({ file: item.path, pv: 'files' })
  }

  const pickMarket = (market: MarketItem) => {
    setSelectedMarket(market.name)
    writeParams({ market: market.name, pv: 'markets' })
  }

  if (!pid) {
    return (
      <section className="gs-card gs-policy__notice" aria-label="政策与碳市场">
        <p className="gs-policy__note">请先在侧栏顶部选择情景，或到情景库新建一个。</p>
        <button type="button" className="gs-policy__btn gs-policy__btn--primary" onClick={() => nav('/profiles')}>
          打开情景库
        </button>
      </section>
    )
  }

  if (loading) {
    return (
      <section className="gs-card gs-policy__notice" aria-label="政策与碳市场">
        <Spin size="small" />
        <p className="gs-policy__note">正在读取政策与碳市场…</p>
      </section>
    )
  }

  // 后端没给单位时，CO2 碳税 / 排放上限按 GCAM 固定单位补上；其他情况不猜
  const gasOfMarket = (name: string) => {
    const declared = selected?.markets || []
    const hit = declared.find((market) => market.name === name)
    if (hit?.gas) return hit.gas
    const gases = Array.from(new Set(declared.map((market) => market.gas).filter(Boolean)))
    return gases.length === 1 ? gases[0] : ''
  }
  const seriesUnits = Array.from(
    new Set(
      (series || [])
        .map((market) => market.unit || fallbackSeriesUnit(market.kind, gasOfMarket(market.name)))
        .filter(Boolean),
    ),
  )
  // 碳市场还在读（第一次打开要检查全部组件）
  const marketsPending = marketsLoading && !markets.length && !marketsMissing
  const showChart = !legacy && !seriesMissing && !!series && series.length > 0
  const chartMissing = legacy || seriesMissing
  const declaredStates = buildProvinceStates(
    declaredMarket?.linked_regions,
    declaredMarket ? declaredMarket.unlinked_provinces : selected?.markets.length ? ['China'] : [],
  )
  const marketStates = currentMarket
    ? buildProvinceStates(currentMarket.linked_regions, currentMarket.unlinked_provinces)
    : buildProvinceStates([], ['China'])

  return (
    <div className="gs-policy">
      {/* 5.1 顶部状态条 */}
      <section className="gs-card gs-policy__status" aria-label="政策状态">
        <div className="gs-policy__stat">
          <span className="gs-policy__stat-label">已启用政策</span>
          <span className="gs-policy__stat-value gs-num">
            {enabledCount} <span className="gs-policy__stat-unit">/ {items.length} 份</span>
          </span>
        </div>
        <div className="gs-policy__stat">
          <span className="gs-policy__stat-label">碳 / 排放市场</span>
          <span className="gs-policy__stat-value gs-num">
            {marketsPending ? (
              <span className="gs-policy__stat-unit">读取中…</span>
            ) : marketsMissing ? (
              '—'
            ) : (
              markets.length
            )}{' '}
            {!marketsMissing && !marketsPending && unlinkedMarkets > 0 ? (
              <span className="gs-policy__stat-alert">· {unlinkedMarkets} 个未连接</span>
            ) : null}
          </span>
        </div>
        <div className="gs-policy__stat gs-policy__stat--target">
          <span className="gs-policy__stat-main">
            <span className="gs-policy__stat-label">目标搜索</span>
            <span className="gs-policy__stat-value gs-policy__stat-value--sm">
              {findPathOn ? (
                <>
                  已开启
                  {findPathMarket ? (
                    <>
                      {' · '}
                      <span className="gs-mono">{findPathMarket}</span>
                    </>
                  ) : null}
                </>
              ) : (
                '未开启'
              )}
            </span>
          </span>
          <button type="button" className="gs-policy__link" onClick={() => nav('/scenario?focus=find-path')}>
            在情景设定中修改
          </button>
        </div>
      </section>

      <div className="gs-policy__cols">
        {/* 5.2 左栏：政策库 */}
        <section className="gs-card gs-policy__library" aria-labelledby="policy-lib-title">
          <div className="gs-policy__lib-head">
            <h2 id="policy-lib-title" className="gs-policy__lib-title">
              政策库
            </h2>
            <button
              type="button"
              className="gs-policy__btn gs-policy__btn--sm"
              disabled={!config}
              onClick={() => pickRef.current?.click()}
            >
              导入政策 XML
            </button>
          </div>

          <label className="gs-policy__search">
            <SearchOutlined aria-hidden="true" />
            <input
              type="search"
              aria-label="搜索政策文件"
              placeholder="搜索政策文件"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
            />
          </label>

          <input
            ref={pickRef}
            type="file"
            accept=".xml"
            multiple
            hidden
            onChange={(event) => {
              void pickFiles(event.target.files)
              event.target.value = ''
            }}
          />

          {groups.length === 0 ? (
            <p className="gs-policy__note gs-policy__note--indent">
              {items.length ? '没有匹配的政策文件。' : '当前情景没有可用的政策文件。'}
            </p>
          ) : (
            <div className="gs-policy__groups">
              {groups.map((group) => {
                const open = expanded[group.label] || !!query.trim()
                const shown = open ? group.rows : group.rows.slice(0, GROUP_PREVIEW)
                const more = group.rows.length - shown.length
                return (
                  <div className="gs-policy__group" key={group.label}>
                    <span className="gs-policy__group-head">
                      {group.label} <span className="gs-num">· {group.rows.length}</span>
                    </span>
                    {shown.map((item) => {
                      const on = item.enabled
                      const focused = paramFile === item.path
                      return (
                        <div
                          key={item.path}
                          className={`gs-policy__row${selectedPath === item.path && view === 'files' ? ' gs-policy__row--on' : ''}`}
                          data-focus={focused ? `policy-file-${item.path}` : undefined}
                        >
                          <button
                            type="button"
                            role="switch"
                            aria-checked={on}
                            aria-label={`${on ? '停用' : '启用'} ${item.path}`}
                            className="gs-policy__switch"
                            disabled={!config || busyKey === item.path}
                            onClick={() => void toggleEnabled(item, !on)}
                          >
                            <span className="gs-policy__knob" />
                          </button>
                          <button type="button" className="gs-policy__row-main" onClick={() => pickFile(item)}>
                            <span className="gs-policy__file">{item.name}.xml</span>
                            <span className="gs-policy__meta">
                              {policyMeta(item) || (legacy ? '需要后端 0.3 才能读出市场与年份' : '未声明市场')}
                            </span>
                          </button>
                          {item.overlay ? <span className="gs-chip gs-chip--run">本情景</span> : null}
                        </div>
                      )
                    })}
                    {more > 0 ? (
                      <button
                        type="button"
                        className="gs-policy__more"
                        onClick={() => setExpanded((current) => ({ ...current, [group.label]: true }))}
                      >
                        另 {more} 份 ▾
                      </button>
                    ) : null}
                  </div>
                )
              })}
            </div>
          )}
        </section>

        {/* 5.2 右栏：详情 */}
        <section className="gs-card gs-policy__detail" aria-label="政策详情">
          <div className="gs-policy__seg" role="tablist" aria-label="详情视图">
            <button
              type="button"
              role="tab"
              aria-selected={view === 'files'}
              aria-pressed={view === 'files'}
              onClick={() => switchView('files')}
            >
              政策文件
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={view === 'markets'}
              aria-pressed={view === 'markets'}
              onClick={() => switchView('markets')}
            >
              碳市场
            </button>
          </div>

          {view === 'files' ? (
            !selected ? (
              <p className="gs-policy__note">从左侧政策库选择一份政策文件。</p>
            ) : (
              <div className="gs-policy__body">
                <div className="gs-policy__detail-head">
                  <div className="gs-policy__detail-titlewrap">
                    <h2 className="gs-policy__detail-title">{selected.name}.xml</h2>
                    <span className="gs-policy__detail-meta">
                      <span className="gs-chip gs-policy__type">{typeLabelOf(selected)}</span>
                      <span>{selected.enabled ? '已启用' : '已停用'}</span>
                      {selected.overlay ? <span>本情景新增</span> : null}
                    </span>
                  </div>
                  <span className="gs-plib__actions">
                    <button
                      type="button"
                      className="gs-policy__btn"
                      disabled={busyKey === selected.path}
                      onClick={() => void openEditor(selected)}
                    >
                      编辑文件
                    </button>
                    <button
                      type="button"
                      className="gs-policy__btn"
                      onClick={() => nav('/parameters?tab=raw-xml')}
                    >
                      查看 XML
                    </button>
                  </span>
                </div>

                {showChart ? (
                  <div className="gs-policy__block">
                    <strong className="gs-policy__sub">
                      年度路径 · {typeLabelOf(selected)}
                      {seriesUnits.length ? `（${seriesUnits.join(' / ')}）` : ''}
                    </strong>
                    <PolicyPathChart markets={series || []} />
                  </div>
                ) : chartMissing ? (
                  <p className="gs-policy__note">{BACKEND_NOTE}</p>
                ) : (
                  <p className="gs-policy__note">{seriesLoading ? '正在读取年度路径…' : '这个文件里没有可画的年度路径。'}</p>
                )}

                {selected.markets.length > 0 ? (
                  <div className="gs-policy__block">
                    <strong className="gs-policy__sub">声明的市场</strong>
                    <table className="gs-policy__tbl">
                      <thead>
                        <tr>
                          <th scope="col">市场</th>
                          <th scope="col">类型</th>
                          <th scope="col">气体</th>
                          <th scope="col">区域</th>
                        </tr>
                      </thead>
                      <tbody>
                        {selected.markets.map((market) => (
                          <tr key={market.name}>
                            <td className="gs-mono">{market.name}</td>
                            <td>{kindLabel(market.kind)}</td>
                            <td>{market.gas || '—'}</td>
                            <td>{regionText(selected.regions) || '—'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : null}

                {selected.markets.length > 0 && !marketsMissing && markets.length > 0 ? (
                  <div className="gs-policy__block gs-policy__cov">
                    <strong className="gs-policy__sub">哪些省真的用到了这个碳价</strong>
                    <ProvinceGrid states={declaredStates} />
                    <span className="gs-policy__cov-foot">
                      <ProvinceConclusion states={declaredStates} />
                      <button type="button" className="gs-policy__btn" onClick={() => void openCoverage()}>
                        打开省级覆盖检查
                      </button>
                    </span>
                  </div>
                ) : selected.markets.length > 0 && marketsPending ? (
                  <div className="gs-policy__block gs-policy__cov">
                    <strong className="gs-policy__sub">哪些省真的用到了这个碳价</strong>
                    <p className="gs-policy__note">正在检查各省连接情况…</p>
                  </div>
                ) : null}
              </div>
            )
          ) : marketsMissing ? (
            <p className="gs-policy__note">{BACKEND_NOTE}</p>
          ) : marketsPending ? (
            <div className="gs-policy__pending">
              <Spin size="small" />
              <p className="gs-policy__note">
                正在读取碳市场连接…第一次打开要检查全部模型组件，可能需要一点时间。
              </p>
            </div>
          ) : markets.length === 0 ? (
            <p className="gs-policy__note">当前生效配置里没有碳 / 排放市场。</p>
          ) : (
            <div className="gs-policy__body">
              <table className="gs-policy__tbl">
                <thead>
                  <tr>
                    <th scope="col">市场</th>
                    <th scope="col">状态</th>
                    <th scope="col">声明文件</th>
                    <th scope="col">连接省数</th>
                  </tr>
                </thead>
                <tbody>
                  {markets.map((market) => {
                    const status = marketStatus(market)
                    const declared = market.declared_in || []
                    const linked = buildProvinceStates(market.linked_regions, market.unlinked_provinces)
                    const linkedCount = Array.from(linked.values()).filter((value) => value === 'linked').length
                    return (
                      <tr
                        key={market.name}
                        className={`gs-policy__mkt${selectedMarket === market.name ? ' gs-policy__mkt--on' : ''}`}
                        data-focus={paramMarket === market.name ? `market-${market.name}` : undefined}
                        onClick={() => pickMarket(market)}
                      >
                        <td className="gs-mono gs-policy__mkt-name">{market.name}</td>
                        <td>
                          <span className={`gs-chip ${marketStatusChip(status)}`}>{marketStatusLabel(status)}</span>
                        </td>
                        <td className="gs-mono gs-policy__mkt-file">
                          {declared.length ? declared[0].split(/[\\/]/).pop() : '—'}
                          {declared.length > 1 ? ` 等 ${declared.length} 个` : ''}
                        </td>
                        <td className="gs-num">
                          {linkedCount} / {PROVINCES.length}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>

              {currentMarket ? (
                <>
                  <div className="gs-policy__block">
                    <strong className="gs-policy__sub">{currentMarket.name} · 各省连接情况</strong>
                    <ProvinceGrid states={marketStates} />
                  </div>
                  <p className="gs-policy__mkt-note">
                    {marketStatus(currentMarket) === 'unlinked' && findPathOn ? (
                      <>
                        目标搜索会调整 {currentMarket.name} 的碳价，但没有任何省份消费这个市场，碳价变化影响不到排放。需要在情景中启用含区域碳市场连接（linked-ghg-policy）的政策组件，或关闭目标搜索。
                      </>
                    ) : (
                      <ProvinceConclusion states={marketStates} />
                    )}
                  </p>
                  <span className="gs-plib__actions">
                    <button
                      type="button"
                      className="gs-policy__btn gs-policy__btn--primary"
                      onClick={() => nav('/parameters?view=config')}
                    >
                      添加连接组件
                    </button>
                    <button
                      type="button"
                      className="gs-policy__btn"
                      disabled={!findPathOn}
                      onClick={() => nav('/scenario?focus=find-path')}
                    >
                      关闭目标搜索
                    </button>
                  </span>
                </>
              ) : null}
            </div>
          )}
        </section>
      </div>

      {editing ? (
        <PolicyFileEditor
          key={editing.path}
          profileId={pid}
          file={editing}
          close={() => setEditing(null)}
          saved={savedFile}
        />
      ) : null}

      {batch && config ? (
        <PolicyBatchImportModal
          profileId={pid}
          config={config}
          files={batch}
          close={() => setBatch(null)}
          onImported={async (nextConfig) => {
            if (nextConfig) setConfig(nextConfig)
            setBatch(null)
            changed()
            await load(true)
          }}
        />
      ) : null}

      <Modal
        open={coverageOpen}
        title="省级覆盖检查"
        width={880}
        footer={null}
        destroyOnClose
        onCancel={() => setCoverageOpen(false)}
      >
        <div className="gs-policy__covwrap">
          {coverageLoading ? (
            <p className="gs-policy__note">正在检查省级覆盖…</p>
          ) : coverage?.applicable && config ? (
            <ProvincialCoveragePanel
              profileId={pid}
              config={config}
              setConfig={setConfig}
              coverage={coverage}
              refreshPolicies={async () => {
                await load(true)
              }}
            />
          ) : (
            <p className="gs-policy__note">
              当前情景没有启用需要做省级覆盖检查的全国统一碳价组件。可以在情景设定的「政策与约束」里启用后再来检查。
            </p>
          )}
        </div>
      </Modal>
    </div>
  )
}
