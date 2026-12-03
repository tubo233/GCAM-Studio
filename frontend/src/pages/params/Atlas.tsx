import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import {
  AppstoreOutlined,
  CarOutlined,
  CloseOutlined,
  CloudOutlined,
  CodeOutlined,
  DatabaseOutlined,
  EnvironmentOutlined,
  ExperimentOutlined,
  FileTextOutlined,
  FireOutlined,
  GlobalOutlined,
  GoldOutlined,
  HomeOutlined,
  ProfileOutlined,
  SafetyCertificateOutlined,
  SearchOutlined,
  TeamOutlined,
  ThunderboltOutlined,
  ToolOutlined,
} from '@ant-design/icons'
import ReactECharts from 'echarts-for-react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { apiGet } from '../../api'
import { formatSeriesValue, type Series } from '../../components/SeriesChartPanel'
import type { CatalogFile, FileInfo, XmlItem } from '../../types'
import { loadGcamdataZh, normalizeTablePath, zhFor, type GcamdataZhEntry } from '../../data/gcamdataZh'
import {
  ATLAS_MODULES,
  CATALOG_DIRECTORIES,
  CATALOG_EXCLUDED,
  SCALE_DEFAULTS,
  TECH_GROUPS,
  TECH_TOTAL,
  moduleMatches,
  techCount,
  techGroupsFor,
  type AtlasIconName,
  type AtlasModule,
  type TechGroup,
} from '../../data/modelAtlas'
import { PROVINCES } from './sectors/regions'
import './Atlas.css'

/** 技术数来自前端的静态技术清单；没有单独清单的模块显示「—」，不写 0（免得以为这个模块没有技术）。 */
function techLabel(count: number): string {
  return count > 0 ? count.toLocaleString() : '—'
}

const NO_TECH_LIST = '该模块没有单独的技术清单'

/** 让一段文字整体换行（中间不断开）：规模卡的说明只有约 100px 宽，免得断成「（前 6」「期）」 */
function keepTogether(text: string): string {
  return Array.from(text.replace(/ /g, '\u00A0')).join('\u2060')
}

const MODULE_ICONS: Record<AtlasIconName, React.ReactNode> = {
  TeamOutlined: <TeamOutlined />,
  GoldOutlined: <GoldOutlined />,
  ThunderboltOutlined: <ThunderboltOutlined />,
  ToolOutlined: <ToolOutlined />,
  HomeOutlined: <HomeOutlined />,
  CarOutlined: <CarOutlined />,
  ExperimentOutlined: <ExperimentOutlined />,
  EnvironmentOutlined: <EnvironmentOutlined />,
  CloudOutlined: <CloudOutlined />,
  FireOutlined: <FireOutlined />,
  GlobalOutlined: <GlobalOutlined />,
  SafetyCertificateOutlined: <SafetyCertificateOutlined />,
}

/** §10.2：一屏内看完，每页 8 行 */
const ROWS_PER_PAGE = 8
const PREVIEW_ROWS = 200
const PREVIEW_TABLE_ROWS = 5
const TECH_GROUPS_COLLAPSED = 5

/** §10.2 的动画时长（毫秒） */
const OPEN_MS = 380
const CLOSE_MS = 260
const CONTENT_OUT_MS = 120

const OPEN_EASE = 'cubic-bezier(.2, .8, .2, 1)'
const CLOSE_EASE = 'cubic-bezier(.4, 0, 1, 1)'

const PANEL_TABS = [
  { key: 'files' as const, label: '源数据表' },
  { key: 'components' as const, label: '情景组件' },
  { key: 'tech' as const, label: '技术清单' },
]

const PANEL_SEARCH_PLACEHOLDER = '在本模块中搜索'

type PanelPhase = 'closed' | 'opening' | 'open' | 'closing'
type PanelTab = (typeof PANEL_TABS)[number]['key']

type Overview = {
  regions?: { provinces?: number; grids?: number; basins_china?: number; global_regions?: number; estimated?: boolean }
  time?: {
    base_year?: number
    final_year?: number
    final_calibration_year?: number
    periods?: number
    /** B3 给的求解期年份；有它时按它的长度算期数（不要假设每 5 年） */
    period_years?: number[]
    step?: number
    estimated?: boolean
  }
  components?: { total?: number; by_group?: { group: string; count: number }[] }
  xml?: { total?: number; bytes?: number }
  source_data?: {
    files?: number
    rows?: number
    by_module?: { module: string; label?: string; files?: number; rows?: number }[]
  }
  modules?: { id: string; files?: number; rows?: number; components?: number; xml?: number }[]
}

type CompItem = { name: string; value: string }
type CompRow = { name: string; file: string; status: string; exists: boolean }
type LineageInput = { path?: string; in_catalog?: boolean }
type Lineage = { available: boolean; chunk?: string; inputs?: LineageInput[]; reason?: string; xml: string }

/** §10.1 的图表配色统一从 CSS 变量读，避免在 TS 里写死色值 */
function cssVar(name: string, fallback = ''): string {
  if (typeof document === 'undefined') return fallback
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return value || fallback
}

const CHART_FONT_FALLBACK = '"Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei", sans-serif'

function reduceMotion(): boolean {
  return typeof window !== 'undefined' && typeof window.matchMedia === 'function'
    ? window.matchMedia('(prefers-reduced-motion: reduce)').matches
    : false
}

/** 大数字：超过 1 万时用「万」为单位并保留 1 位小数（整数时省掉 .0）；否则千分位 */
function bigNumberParts(value: number): { value: string; suffix: string } {
  if (!Number.isFinite(value)) return { value: '—', suffix: '' }
  if (value >= 10000) return { value: (value / 10000).toFixed(1).replace(/\.0$/, ''), suffix: ' 万' }
  return { value: value.toLocaleString('en-US'), suffix: '' }
}

function bigNumber(value: number): string {
  const parts = bigNumberParts(value)
  return `${parts.value}${parts.suffix}`
}

/** 条形图尾标里的行数：152 万行 / 6.4 万行 */
function rowsInWan(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return '0 万行'
  return `${(value / 10000).toFixed(value >= 1000000 ? 0 : 1)} 万行`
}

function numOr(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : fallback
}

/** CSV 单元格转数值；空值、非数字都当缺测 */
function cellNumber(raw?: string): number | null {
  if (raw == null) return null
  const text = String(raw).replace(/,/g, '').trim()
  if (!text) return null
  const value = Number(text)
  return Number.isFinite(value) ? value : null
}

/** §2.1.1 的 CSV 规则：宽表按年份列画一行；长表把同维度的 year/value 合成一条线 */
function buildCsvSeries(
  info: FileInfo | null,
  rows: string[][],
  rowIndex: number,
): { series: Series[]; label: string } {
  if (!info || rowIndex < 0 || rowIndex >= rows.length) return { series: [], label: '' }
  const columns = info.columns || []
  const row = rows[rowIndex] || []
  const yearColumns = (info.year_columns || []).filter((c) => columns.includes(c))
  if (yearColumns.length) {
    const points = yearColumns
      .map((col) => ({ year: Number(col), value: cellNumber(row[columns.indexOf(col)]) }))
      .filter((p) => Number.isFinite(p.year))
      .sort((a, b) => a.year - b.year)
    const label = columns
      .filter((c) => !yearColumns.includes(c))
      .map((c) => String(row[columns.indexOf(c)] ?? '').trim())
      .filter(Boolean)
      .join(' · ')
    return { series: [{ name: '当前值', points }], label }
  }
  const yearIdx = columns.findIndex((c) => c.trim().toLowerCase() === 'year')
  const valueIdx = columns.findIndex((c) => ['value', 'data', 'val'].includes(c.trim().toLowerCase()))
  if (yearIdx < 0 || valueIdx < 0) return { series: [], label: '' }
  const dimIdx = columns.map((_, i) => i).filter((i) => i !== yearIdx && i !== valueIdx)
  const keyOf = (r: string[]) => dimIdx.map((i) => String(r[i] ?? '').trim()).join('\u0001')
  const target = keyOf(row)
  const points = rows
    .filter((r) => keyOf(r) === target)
    .map((r) => ({ year: cellNumber(r[yearIdx]), value: cellNumber(r[valueIdx]) }))
    .filter((p) => p.year != null)
    .map((p) => ({ year: p.year as number, value: p.value }))
    .sort((a, b) => a.year - b.year)
  const label = dimIdx.map((i) => String(row[i] ?? '').trim()).filter(Boolean).join(' · ')
  return { series: points.length ? [{ name: '当前值', points }] : [], label }
}

/** gcam-usa / tests 目录的表不进入任何模块（画板注明「美国模块 201 表、测试数据 2 表，中国模型不使用」） */
function isUnusedTable(file: CatalogFile): boolean {
  const path = normalizeTablePath(file.path).toLowerCase()
  const module = String(file.module || '').toLowerCase()
  return module === 'gcam-usa' || module === 'tests' || path.startsWith('gcam-usa/') || path.startsWith('tests/')
}

/**
 * 模块的代表表：打开模块时排在第一位并默认预览（宽表、有年份、各省数值有起伏）。
 * 电力与画板一致用各省新增核电；其余模块没有合适的宽表时按下面的通用顺序。
 */
const FEATURED_TABLES = new Set([
  'gcam-china/Nuclear_incremental_fixed.csv',
  'gcam-china/gdp_mil10usd_province.csv',
])

/** 源数据表里的省名多是拼音全称（Fujian），也有两字母代码（FJ）；预览里按画板显示中文省名 */
const PROVINCE_PINYIN: Record<string, string> = {
  anhui: '安徽', beijing: '北京', chongqing: '重庆', fujian: '福建', gansu: '甘肃', guangdong: '广东',
  guangxi: '广西', guizhou: '贵州', hainan: '海南', hebei: '河北', heilongjiang: '黑龙江', henan: '河南',
  hubei: '湖北', hunan: '湖南', jiangsu: '江苏', jiangxi: '江西', jilin: '吉林', liaoning: '辽宁',
  'inner mongolia': '内蒙古', innermongolia: '内蒙古', neimenggu: '内蒙古', 'nei mongol': '内蒙古',
  ningxia: '宁夏', qinghai: '青海', shaanxi: '陕西', shandong: '山东', shanghai: '上海', shanxi: '山西',
  sichuan: '四川', tianjin: '天津', tibet: '西藏', xizang: '西藏', xinjiang: '新疆', yunnan: '云南',
  zhejiang: '浙江',
}
const PROVINCE_CODE = new Map(PROVINCES.map((p) => [p.code, p.name]))

function isPlaceColumn(column: string): boolean {
  return /province|region|state/i.test(column || '')
}

function placeColumnTitle(column: string): string {
  if (/province|state/i.test(column || '')) return '省份'
  if (/region/i.test(column || '')) return '地区'
  return ''
}

function placeName(value: string): string {
  const s = value.trim()
  return PROVINCE_PINYIN[s.toLowerCase()] || PROVINCE_CODE.get(s.toUpperCase()) || value
}

/** 预览默认选中的行：第一行数值随年份有变化的行（避免整行为 0 或常数时画出一条平线），没有就取第一行 */
function firstVaryingRow(info: FileInfo | null, rows: string[][]): number {
  if (!rows.length) return -1
  for (let i = 0; i < rows.length; i++) {
    const values = buildCsvSeries(info, rows, i)
      .series[0]?.points.map((p) => p.value)
      .filter((v): v is number => typeof v === 'number' && Number.isFinite(v))
    if (values && new Set(values).size > 1) return i
  }
  return 0
}

/**
 * 模块内的排表顺序：代表表最前；其后 gcam-china/ 下的表在前；
 * 同一组里「有年份列」的表（能画折线图）在前；其余保持目录顺序。
 */
function compareTableOrder(a: CatalogFile, b: CatalogFile, dict: Record<string, GcamdataZhEntry>): number {
  const featA = FEATURED_TABLES.has(normalizeTablePath(a.path)) ? 0 : 1
  const featB = FEATURED_TABLES.has(normalizeTablePath(b.path)) ? 0 : 1
  if (featA !== featB) return featA - featB
  const chinaA = normalizeTablePath(a.path).startsWith('gcam-china/') ? 0 : 1
  const chinaB = normalizeTablePath(b.path).startsWith('gcam-china/') ? 0 : 1
  if (chinaA !== chinaB) return chinaA - chinaB
  const yearA = zhFor(dict, a.path)?.y === 1 ? 0 : 1
  const yearB = zhFor(dict, b.path)?.y === 1 ? 0 : 1
  return yearA - yearB
}

/** 打开模块时默认预览的表：取排在最前的「有年份列」表，没有就取第一张 */
function defaultPreviewFile(
  list: CatalogFile[],
  dict: Record<string, GcamdataZhEntry>,
): CatalogFile | undefined {
  return (
    list.find((f) => f.file_type !== 'xlsx' && zhFor(dict, f.path)?.y === 1) ||
    list.find((f) => f.file_type !== 'xlsx') ||
    list[0]
  )
}

function ChainArrow() {
  return (
    <span className="gs-atlas__arrow" aria-hidden="true">
      <svg width="24" height="12" viewBox="0 0 24 12" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
        <path d="M1 6h19" />
        <path d="m16 2 4 4-4 4" />
      </svg>
    </span>
  )
}

function CompStatus({ row }: { row: CompRow }) {
  if (!row.exists) return <span className="gs-chip gs-chip--err">文件不存在</span>
  if (row.status === 'overlay') return <span className="gs-chip gs-chip--warn">已改动</span>
  if (row.status === 'added') return <span className="gs-chip gs-chip--run">本情景新增</span>
  if (row.status === 'disabled') return <span className="gs-chip gs-chip--muted">已停用</span>
  return <span className="gs-atlas__comp-status-plain">基线</span>
}

function TechGroupBlock({ group }: { group: TechGroup }) {
  return (
    <div className="gs-atlas__tech-group">
      <div className="gs-atlas__tech-head">
        <span className="gs-atlas__tech-name">{group.name}</span>
        <span className="gs-atlas__tech-count">{group.items.length}</span>
      </div>
      <div className="gs-atlas__tech-items">
        {group.items.map((item) => (
          <span className="gs-atlas__tech-chip" key={item}>
            {item}
          </span>
        ))}
      </div>
    </div>
  )
}

/** 面板右上角「去编辑」链接（policy → 2.4、climate → 2.5，其余 → 2.3） */
function editLink(mod: AtlasModule): { label: string; to: string } {
  if (mod.editView === 'policy') return { label: '在 2.4 政策与碳市场中编辑 →', to: '/parameters?view=policy' }
  if (mod.editView === 'config') return { label: '在 2.5 配置文件与关联中编辑 →', to: '/parameters?view=config' }
  return { label: '在 2.3 部门与技术中编辑 →', to: '/parameters?view=sectors' }
}

/** 选中行的折线图：§10.2 要求高 150，单序列用主色 */
function MiniLineChart({ series }: { series: Series[] }) {
  const option = useMemo(() => {
    const years = Array.from(new Set(series.flatMap((s) => s.points.map((p) => p.year)))).sort((a, b) => a - b)
    if (!years.length) return null
    const accent = cssVar('--gs-accent')
    const mutedInk = cssVar('--gs-muted-ink')
    const divider = cssVar('--gs-divider')
    const axis = cssVar('--gs-input-border')
    const text2 = cssVar('--gs-text-2')
    const font = cssVar('--gs-font', CHART_FONT_FALLBACK)
    return {
      color: [accent],
      textStyle: { fontFamily: font, color: text2 },
      animation: false,
      grid: { left: 2, right: 8, top: 10, bottom: 2, containLabel: true },
      tooltip: {
        trigger: 'axis',
        textStyle: { fontFamily: font, fontSize: 12 },
        axisPointer: { type: 'line', lineStyle: { color: axis } },
        valueFormatter: (value: any) => formatSeriesValue(value),
      },
      xAxis: {
        type: 'category',
        boundaryGap: false,
        data: years.map((y) => String(y)),
        axisLine: { lineStyle: { color: axis } },
        axisTick: { show: false },
        axisLabel: { color: mutedInk, fontFamily: font, fontSize: 10.5, hideOverlap: true },
      },
      yAxis: {
        type: 'value',
        scale: true,
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: { color: mutedInk, fontFamily: font, fontSize: 10.5 },
        splitLine: { lineStyle: { color: divider } },
      },
      series: series.map((s) => ({
        name: s.name,
        type: 'line' as const,
        smooth: false,
        showSymbol: years.length <= 2,
        connectNulls: false,
        lineStyle: { width: 2, color: accent },
        itemStyle: { color: accent },
        data: years.map((year) => {
          const point = s.points.find((p) => p.year === year)
          return point && point.value != null && Number.isFinite(point.value) ? point.value : null
        }),
      })),
    }
  }, [series])

  if (!option) return <div className="gs-atlas__preview-hint">这一行没有可画的年份数据</div>
  return <ReactECharts option={option} notMerge style={{ height: 150 }} opts={{ renderer: 'canvas' }} />
}

export default function Atlas({ pid = '' }: { pid?: string }) {
  const nav = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const [overview, setOverview] = useState<Overview | null>(null)
  const [files, setFiles] = useState<CatalogFile[]>([])
  const [xmls, setXmls] = useState<XmlItem[]>([])
  const [components, setComponents] = useState<CompItem[]>([])
  const [detailComps, setDetailComps] = useState<CompRow[] | null>(null)
  const [loaded, setLoaded] = useState(false)
  /** gcamdata 中文名字典：键是相对 extdata 的路径，可能只有部分条目 */
  const [zhDict, setZhDict] = useState<Record<string, GcamdataZhEntry>>({})

  const [openId, setOpenId] = useState('')
  const [phase, setPhase] = useState<PanelPhase>('closed')
  const [gridBack, setGridBack] = useState(false)
  const [detailTab, setDetailTab] = useState<PanelTab>('files')
  const [panelSearch, setPanelSearch] = useState('')
  const [filePage, setFilePage] = useState(1)
  const [compPage, setCompPage] = useState(1)
  const [compKey, setCompKey] = useState('')
  const [lineage, setLineage] = useState<Lineage | null>(null)
  const [lineageLoading, setLineageLoading] = useState(false)
  const [techOpen, setTechOpen] = useState(false)

  const [previewPath, setPreviewPath] = useState('')
  const [previewInfo, setPreviewInfo] = useState<FileInfo | null>(null)
  const [previewRows, setPreviewRows] = useState<string[][]>([])
  const [previewTotal, setPreviewTotal] = useState(0)
  const [previewLoading, setPreviewLoading] = useState(false)
  const [previewError, setPreviewError] = useState('')
  const [previewXlsx, setPreviewXlsx] = useState(false)
  const [selectedRow, setSelectedRow] = useState(-1)

  const wrapRef = useRef<HTMLDivElement | null>(null)
  const gridRef = useRef<HTMLDivElement | null>(null)
  const panelRef = useRef<HTMLElement | null>(null)
  const cardRefs = useRef(new Map<string, HTMLButtonElement>())
  const openedCardRef = useRef<HTMLButtonElement | null>(null)
  /** FLIP 的 first：被点卡片相对网格容器的矩形，以及网格高度 */
  const flipRef = useRef<{ left: number; top: number; width: number; height: number; gridHeight: number } | null>(null)
  /** 面板右侧当前预览的表是不是自动选的：自动选的允许在字典载入后改选，用户点过的不动 */
  const autoPreviewRef = useRef('')
  const timersRef = useRef<number[]>([])

  // URL 的 `?module=` 只在进入本页时读一次：直接打开该模块的面板，不做缩放动画
  const urlModuleRef = useRef<string | null>(null)
  if (urlModuleRef.current === null) {
    const wanted = String(searchParams.get('module') || '')
    urlModuleRef.current = ATLAS_MODULES.some((mod) => mod.id === wanted) ? wanted : ''
  }
  const urlOpenDoneRef = useRef(false)
  const urlScrollRef = useRef(false)

  const later = useCallback((fn: () => void, ms: number) => {
    const id = window.setTimeout(fn, ms)
    timersRef.current.push(id)
    return id
  }, [])

  const clearTimers = useCallback(() => {
    timersRef.current.forEach((id) => window.clearTimeout(id))
    timersRef.current = []
  }, [])

  useEffect(() => clearTimers, [clearTimers])

  useEffect(() => {
    let live = true
    setLoaded(false)
    Promise.all([
      apiGet<CatalogFile[]>('/api/catalog/files').catch(() => [] as CatalogFile[]),
      apiGet<XmlItem[]>('/api/catalog/xml', { profile_id: pid || undefined }).catch(() => [] as XmlItem[]),
      pid ? apiGet<any>(`/api/profiles/${pid}/config`).catch(() => null) : Promise.resolve(null),
      apiGet<Overview>('/api/model/overview', { profile_id: pid || undefined }).catch(() => null),
    ]).then(([fileList, xmlList, config, apiOverview]) => {
      if (!live) return
      setFiles(Array.isArray(fileList) ? fileList : [])
      setXmls(Array.isArray(xmlList) ? xmlList : [])
      setComponents(Array.isArray(config?.components) ? config.components : [])
      setOverview(apiOverview && typeof apiOverview === 'object' ? apiOverview : null)
      setLoaded(true)
    })
    return () => {
      live = false
    }
  }, [pid])

  // gcamdata 中文名字典：动态 import 单独成 chunk，载入后卡片与面板会重新排表
  useEffect(() => {
    let live = true
    loadGcamdataZh()
      .then((dict) => {
        if (live) setZhDict(dict || {})
      })
      .catch(() => {
        if (live) setZhDict({})
      })
    return () => {
      live = false
    }
  }, [])

  // B6 的组件明细（状态：已改动 / 本情景新增 / 已停用）；后端没有时退回配置里的组件名与文件
  useEffect(() => {
    setDetailComps(null)
    if (!pid) return
    let live = true
    apiGet<any>(`/api/profiles/${pid}/config/components/detail`)
      .then((res) => {
        if (!live) return
        const items = Array.isArray(res?.items) ? res.items : null
        setDetailComps(
          items
            ? items.map((item: any) => ({
                name: String(item?.name || ''),
                file: String(item?.file || ''),
                status: String(item?.status || ''),
                exists: item?.exists !== false,
              }))
            : null,
        )
      })
      .catch(() => {
        if (live) setDetailComps(null)
      })
    return () => {
      live = false
    }
  }, [pid])

  const compRows = useMemo<CompRow[]>(() => {
    if (detailComps) return detailComps
    return components.map((c) => ({ name: c.name, file: c.value, status: '', exists: true }))
  }, [detailComps, components])

  const scale = useMemo(() => {
    const regions = overview?.regions || {}
    const time = overview?.time || {}
    const xmlItems = xmls.filter((x) => x.kind === 'xml')
    const sourceFilesFallback = files.length
    const sourceRowsFallback = files.reduce((sum, f) => sum + (f.rows || 0), 0)
    // B3 的 time.period_years：有年份数组就按它的长度算，不假设每 5 年一期
    const periodYears = Array.isArray(time.period_years)
      ? time.period_years.filter((year) => typeof year === 'number' && Number.isFinite(year))
      : []
    return {
      provinces: numOr(regions.provinces, SCALE_DEFAULTS.provinces),
      globalRegions: numOr(regions.global_regions, SCALE_DEFAULTS.globalRegions),
      grids: numOr(regions.grids, SCALE_DEFAULTS.grids),
      basins: numOr(regions.basins_china, SCALE_DEFAULTS.basins),
      periods: periodYears.length || numOr(time.periods, SCALE_DEFAULTS.periods),
      calibYear: numOr(time.final_calibration_year, SCALE_DEFAULTS.calibYear),
      // 22 期里前几期是历史校准期（到 final_calibration_year 为止），在说明里写明
      calibPeriods: periodYears.length
        ? periodYears.filter((year) => year <= numOr(time.final_calibration_year, SCALE_DEFAULTS.calibYear)).length
        : SCALE_DEFAULTS.calibPeriods,
      finalYear: numOr(time.final_year, SCALE_DEFAULTS.finalYear),
      components: numOr(overview?.components?.total, components.length || SCALE_DEFAULTS.components),
      xmlFiles: numOr(overview?.xml?.total, xmlItems.length || SCALE_DEFAULTS.xmlFiles),
      sourceFiles: numOr(overview?.source_data?.files, sourceFilesFallback || SCALE_DEFAULTS.sourceFiles),
      sourceRows: numOr(overview?.source_data?.rows, sourceRowsFallback || SCALE_DEFAULTS.sourceRows),
    }
  }, [overview, xmls, files, components])

  // 部分数字用了兜底默认值（后端 /api/model/overview 还没上线或标了 estimated）
  const estimated = !overview || !!overview.regions?.estimated || !!overview.time?.estimated || !files.length

  const kpis = useMemo(
    () => [
      { ...bigNumberParts(scale.provinces), label: '省级区域', note: `嵌入全球 ${scale.globalRegions} 区域` },
      { ...bigNumberParts(scale.grids), label: '区域电网', note: '网内省间电力贸易' },
      { ...bigNumberParts(scale.basins), label: '流域', note: '中国境内水资源单元' },
      {
        ...bigNumberParts(scale.periods),
        suffix: ' 期',
        label: '求解期',
        // 窄格里断成两行：「校准至 2021」/「（前 6 期）· 至 2100」
        note:
          scale.calibPeriods > 0
            ? `校准至 ${scale.calibYear}${keepTogether(`（前 ${scale.calibPeriods} 期）· 至 ${scale.finalYear}`)}`
            : `校准至 ${scale.calibYear} · 至 ${scale.finalYear}`,
      },
      { ...bigNumberParts(scale.components), label: '情景组件', note: 'configuration.xml' },
      { ...bigNumberParts(scale.xmlFiles), label: 'XML 输入文件', note: 'gcamdata 生成' },
      { ...bigNumberParts(scale.sourceFiles), label: '源数据表', note: 'gcamdata CSV' },
      { ...bigNumberParts(scale.sourceRows), label: '数据行', note: '全部源表合计' },
    ],
    [scale],
  )

  const chainNodes = useMemo(
    () => [
      { key: 'csv', name: '源数据 CSV', value: `${bigNumber(scale.sourceFiles)} 张`, note: '统计与假设', to: '/parameters?view=quick&tab=csv' },
      { key: 'build', name: 'gcamdata R 构建', value: 'R 4.4', note: '改动后自动重建', to: '' },
      { key: 'xml', name: 'XML 输入', value: `${bigNumber(scale.xmlFiles)} 个`, note: '模型直接读取', to: '/parameters?view=quick&tab=raw-xml' },
      { key: 'components', name: '情景组件', value: `${bigNumber(scale.components)} 个`, note: '按顺序加载', to: '/parameters?view=config' },
      { key: 'solve', name: 'GCAM 求解', value: `${bigNumber(scale.periods)} 期`, note: '逐期市场均衡', to: '/runs' },
      { key: 'results', name: '结果数据库', value: 'XML DB', note: '查询与对比', to: '/results' },
    ],
    [scale],
  )

  /**
   * 每个模块的源数据表：字典有条目时按 `entry.m` 归属，没条目的表才退回关键词规则；
   * 卡片计数与面板列表共用这一份，保证两边永远一致。`gcam-usa` / `tests` 永不入选。
   */
  const moduleTables = useMemo(() => {
    const map = new Map<string, CatalogFile[]>()
    ATLAS_MODULES.forEach((mod) => map.set(mod.id, []))
    files.forEach((file) => {
      if (isUnusedTable(file)) return
      const entry = zhFor(zhDict, file.path)
      const ids = entry
        ? [entry.m]
        : ATLAS_MODULES.filter((mod) => moduleMatches(mod, file.path, file.module)).map((mod) => mod.id)
      ids.forEach((id) => map.get(id)?.push(file))
    })
    map.forEach((list) => list.sort((a, b) => compareTableOrder(a, b, zhDict)))
    return map
  }, [files, zhDict])

  const moduleStats = useMemo(() => {
    const map = new Map<string, { files: number; components: number; technologies: number }>()
    ATLAS_MODULES.forEach((mod) => {
      const api = overview?.modules?.find((item) => item.id === mod.id)
      const matched = moduleTables.get(mod.id) || []
      const comps = compRows.filter((c) => moduleMatches(mod, c.file))
      map.set(mod.id, {
        // B3 的 per-module 计数优先；它给 0 时按本地目录数
        files: typeof api?.files === 'number' && api.files > 0 ? api.files : matched.length,
        components: typeof api?.components === 'number' ? api.components : comps.length,
        technologies: techCount(mod.id),
      })
    })
    return map
  }, [overview, moduleTables, compRows])

  const activeModule = useMemo(() => ATLAS_MODULES.find((m) => m.id === openId) || null, [openId])
  const activeStats = activeModule
    ? moduleStats.get(activeModule.id) || { files: 0, components: 0, technologies: 0 }
    : { files: 0, components: 0, technologies: 0 }
  const detailEdit = activeModule ? editLink(activeModule) : null

  // ---------------------------------------------------------------- §10.2 展开 / 收起

  /** 把面板的样式复位（动画结束后让布局回到自然高度） */
  const resetInlineStyles = useCallback(() => {
    const wrap = wrapRef.current
    if (wrap) {
      wrap.style.height = ''
      wrap.style.overflow = ''
      wrap.style.transition = ''
    }
    const panel = panelRef.current
    if (panel) {
      panel.style.transition = ''
      panel.style.transform = ''
      panel.style.transformOrigin = ''
      panel.style.opacity = ''
    }
  }, [])

  const finishOpen = useCallback(() => {
    resetInlineStyles()
    if (panelRef.current) panelRef.current.focus({ preventScroll: true })
    setPhase('open')
  }, [resetInlineStyles])

  /** 关掉由 `?module=` 打开的面板时把该参数去掉，刷新后回到 12 个模块的网格 */
  const clearUrlModule = useCallback(() => {
    if (!urlModuleRef.current) return
    urlModuleRef.current = ''
    const next = new URLSearchParams(window.location.search)
    if (!next.has('module')) return
    next.delete('module')
    setSearchParams(next, { replace: true })
  }, [setSearchParams])

  const finishClose = useCallback(() => {
    resetInlineStyles()
    const card = openedCardRef.current
    clearUrlModule()
    setOpenId('')
    setPhase('closed')
    setGridBack(true)
    later(() => setGridBack(false), 240)
    card?.focus({ preventScroll: true })
  }, [clearUrlModule, later, resetInlineStyles])
  const openModule = (id: string) => {
    if (openId) return
    const card = cardRefs.current.get(id)
    const wrap = wrapRef.current
    const grid = gridRef.current
    if (!card || !wrap || !grid) return
    clearTimers()
    const wrapRect = wrap.getBoundingClientRect()
    const cardRect = card.getBoundingClientRect()
    // first：用「相对网格容器」的坐标，滚动不会让它失效
    flipRef.current = {
      left: cardRect.left - wrapRect.left,
      top: cardRect.top - wrapRect.top,
      width: cardRect.width,
      height: cardRect.height,
      gridHeight: grid.getBoundingClientRect().height,
    }
    openedCardRef.current = card
    setGridBack(false)
    setDetailTab('files')
    setPanelSearch('')
    setFilePage(1)
    setCompPage(1)
    setCompKey('')
    setPreviewPath('')
    autoPreviewRef.current = ''
    setTechOpen(false)
    setOpenId(id)
    setPhase('opening')
  }

  useLayoutEffect(() => {
    if (phase !== 'opening') return
    const wrap = wrapRef.current
    const panel = panelRef.current
    const first = flipRef.current
    if (!wrap || !panel || !first) return

    // 量之前先清掉可能残留的 transform，量到的必须是面板的最终矩形
    panel.style.transition = 'none'
    panel.style.transform = 'none'
    const wrapRect = wrap.getBoundingClientRect()
    const panelRect = panel.getBoundingClientRect()
    const last = {
      left: panelRect.left - wrapRect.left,
      top: panelRect.top - wrapRect.top,
      width: panelRect.width,
      height: panelRect.height,
    }

    // §10.2-7：模块区顶部滚到视口下方 16px；已经大致对齐就不滚
    if (wrapRect.top < 16 || wrapRect.top > 88) {
      window.scrollTo({
        top: window.scrollY + wrapRect.top - 16,
        behavior: reduceMotion() ? 'auto' : 'smooth',
      })
    }

    if (reduceMotion()) {
      // 不做缩放，只做 150ms 交叉淡入淡出
      wrap.style.height = `${last.height}px`
      wrap.style.overflow = 'hidden'
      panel.style.opacity = '0'
      requestAnimationFrame(() => {
        panel.style.transition = 'opacity 150ms ease'
        panel.style.opacity = '1'
      })
      later(finishOpen, 170)
      return
    }

    const sx = last.width ? first.width / last.width : 1
    const sy = last.height ? first.height / last.height : 1
    panel.style.transformOrigin = 'top left'
    panel.style.transform = `translate(${first.left - last.left}px, ${first.top - last.top}px) scale(${sx}, ${sy})`
    wrap.style.overflow = 'hidden'
    wrap.style.height = `${first.gridHeight}px`

    // 下一帧开始过渡（首次绘制停在卡片矩形上）
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        panel.style.transition = `transform ${OPEN_MS}ms ${OPEN_EASE}`
        panel.style.transform = 'none'
        wrap.style.transition = `height ${OPEN_MS}ms ${OPEN_EASE}`
        wrap.style.height = `${last.height}px`
      })
    })
    later(finishOpen, OPEN_MS + 30)
  }, [phase, finishOpen, later])

  // F13：从 2.1 的「在 2.2 社会经济模块中查看 →」进来（`?module=socio`）时直接打开该模块面板
  useEffect(() => {
    if (urlOpenDoneRef.current) return
    urlOpenDoneRef.current = true
    const wanted = urlModuleRef.current
    if (!wanted) return
    urlScrollRef.current = true
    setDetailTab('files')
    setPanelSearch('')
    setFilePage(1)
    setCompPage(1)
    setCompKey('')
    setPreviewPath('')
    autoPreviewRef.current = ''
    setTechOpen(false)
    setOpenId(wanted)
    setPhase('open')
  }, [])

  // 直接打开时把模块区顶部对齐到视口上方 16px（点卡片展开的路径由 openModule 负责滚动）
  useLayoutEffect(() => {
    if (!urlScrollRef.current || phase !== 'open') return
    urlScrollRef.current = false
    const wrap = wrapRef.current
    if (!wrap) return
    const rect = wrap.getBoundingClientRect()
    if (rect.top < 16 || rect.top > 88) {
      window.scrollTo({
        top: window.scrollY + rect.top - 16,
        behavior: reduceMotion() ? 'auto' : 'smooth',
      })
    }
  }, [phase])

  const closePanel = useCallback(() => {
    if (!openId || phase === 'closing') return
    clearTimers()
    const wrap = wrapRef.current
    const panel = panelRef.current
    const card = cardRefs.current.get(openId) || openedCardRef.current
    const grid = gridRef.current

    if (reduceMotion()) {
      setPhase('closing')
      if (panel) {
        panel.style.transition = 'opacity 150ms ease'
        panel.style.opacity = '0'
      }
      later(finishClose, 150)
      return
    }
    if (!wrap || !panel || !card) {
      finishClose()
      return
    }

    setPhase('closing')
    const panelRect = panel.getBoundingClientRect()
    const cardRect = card.getBoundingClientRect()
    const gridHeight = grid?.getBoundingClientRect().height || cardRect.height
    const dx = cardRect.left - panelRect.left
    const dy = cardRect.top - panelRect.top
    const sx = panelRect.width ? cardRect.width / panelRect.width : 1
    const sy = panelRect.height ? cardRect.height / panelRect.height : 1
    // 先把容器高度钉成当前面板高度，后面才能从它过渡到网格高度（auto 不能参与过渡）
    wrap.style.height = `${panelRect.height}px`

    // 内容先淡出 120ms，再缩回原卡片矩形（260ms），最后其余卡片淡入
    later(() => {
      panel.style.transformOrigin = 'top left'
      panel.style.transition = `transform ${CLOSE_MS}ms ${CLOSE_EASE}, opacity 90ms linear 170ms`
      panel.style.transform = `translate(${dx}px, ${dy}px) scale(${sx}, ${sy})`
      panel.style.opacity = '0'
      wrap.style.overflow = 'hidden'
      wrap.style.transition = `height ${CLOSE_MS}ms ${CLOSE_EASE}`
      wrap.style.height = `${gridHeight}px`
      later(finishClose, CLOSE_MS + 20)
    }, CONTENT_OUT_MS)
  }, [openId, phase, clearTimers, later, finishClose])

  const closePanelRef = useRef(closePanel)
  closePanelRef.current = closePanel

  useEffect(() => {
    if (!openId) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation()
        closePanelRef.current()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [openId])

  // §10.2：再次点击子导航的「2.2 模型全景」也关闭面板，子导航用这个事件通知本页
  useEffect(() => {
    const onRequestClose = () => closePanelRef.current()
    window.addEventListener('gs:atlas-panel-close', onRequestClose)
    return () => window.removeEventListener('gs:atlas-panel-close', onRequestClose)
  }, [])

  // ---------------------------------------------------------------- 面板数据

  const moduleFiles = useMemo(() => {
    if (!activeModule) return []
    return moduleTables.get(activeModule.id) || []
  }, [activeModule, moduleTables])

  const filteredFiles = useMemo(() => {
    const keyword = panelSearch.trim().toLowerCase()
    if (!keyword) return moduleFiles
    return moduleFiles.filter((f) => {
      const zh = zhFor(zhDict, f.path)
      return (
        f.path.toLowerCase().includes(keyword) ||
        (f.title || '').toLowerCase().includes(keyword) ||
        (zh ? zh.t.toLowerCase().includes(keyword) : false) ||
        (f.columns || []).some((c) => c.toLowerCase().includes(keyword))
      )
    })
  }, [moduleFiles, panelSearch, zhDict])

  const filePages = Math.max(1, Math.ceil(filteredFiles.length / ROWS_PER_PAGE))
  const safeFilePage = Math.min(filePage, filePages)
  const filePageItems = useMemo(
    () => filteredFiles.slice((safeFilePage - 1) * ROWS_PER_PAGE, safeFilePage * ROWS_PER_PAGE),
    [filteredFiles, safeFilePage],
  )

  const moduleComponents = useMemo(() => {
    if (!activeModule) return []
    return compRows.filter((c) => moduleMatches(activeModule, c.file))
  }, [activeModule, compRows])

  const filteredComps = useMemo(() => {
    const keyword = panelSearch.trim().toLowerCase()
    if (!keyword) return moduleComponents
    return moduleComponents.filter(
      (c) => c.name.toLowerCase().includes(keyword) || c.file.toLowerCase().includes(keyword),
    )
  }, [moduleComponents, panelSearch])

  const compPages = Math.max(1, Math.ceil(filteredComps.length / ROWS_PER_PAGE))
  const safeCompPage = Math.min(compPage, compPages)
  const compPageItems = useMemo(
    () => filteredComps.slice((safeCompPage - 1) * ROWS_PER_PAGE, safeCompPage * ROWS_PER_PAGE),
    [filteredComps, safeCompPage],
  )

  const moduleTechGroups = useMemo(() => (activeModule ? techGroupsFor(activeModule.id) : []), [activeModule])

  const filteredTechGroups = useMemo(() => {
    const keyword = panelSearch.trim().toLowerCase()
    if (!keyword) return moduleTechGroups
    return moduleTechGroups
      .map((group) => ({ ...group, items: group.items.filter((item) => item.toLowerCase().includes(keyword)) }))
      .filter((group) => group.items.length > 0)
  }, [moduleTechGroups, panelSearch])

  // 切换模块 / 页签后自动选中一张表：优先「有年份列」的第一张（右侧能画出曲线），否则第一张
  useEffect(() => {
    if (!openId || detailTab !== 'files') return
    // 用户自己点过的表不覆盖
    if (previewPath && previewPath !== autoPreviewRef.current) return
    const wanted = defaultPreviewFile(moduleFiles, zhDict)
    if (!wanted || wanted.path === previewPath) return
    autoPreviewRef.current = wanted.path
    setPreviewPath(wanted.path)
  }, [openId, detailTab, moduleFiles, zhDict, previewPath])

  useEffect(() => {
    if (!openId || detailTab !== 'components') return
    if (compKey || !filteredComps.length) return
    setCompKey(`${filteredComps[0].name}\u0001${filteredComps[0].file}`)
  }, [openId, detailTab, filteredComps, compKey])

  const selectedComp = useMemo(
    () => filteredComps.find((c) => `${c.name}\u0001${c.file}` === compKey) || null,
    [filteredComps, compKey],
  )

  // 数据预览：只用前 200 行，图表在前端按 §2.1.1 的 CSV 规则画
  useEffect(() => {
    setPreviewInfo(null)
    setPreviewRows([])
    setPreviewTotal(0)
    setSelectedRow(-1)
    setPreviewError('')
    setPreviewXlsx(false)
    if (!previewPath) return
    if (!pid) {
      setPreviewError('请先在侧栏选择情景，再预览源数据表')
      return
    }
    if (files.find((f) => f.path === previewPath)?.file_type === 'xlsx') {
      setPreviewXlsx(true)
      return
    }
    let live = true
    setPreviewLoading(true)
    Promise.all([
      apiGet<FileInfo>('/api/files/info', { profile_id: pid, kind: 'data', path: previewPath }),
      apiGet<any>('/api/files/page', { profile_id: pid, kind: 'data', path: previewPath, offset: 0, limit: PREVIEW_ROWS }),
    ])
      .then(([info, page]) => {
        if (!live) return
        const rows = Array.isArray(page?.rows) ? page.rows : []
        setPreviewInfo(info)
        setPreviewRows(rows)
        setPreviewTotal(Number(page?.total) || 0)
        setSelectedRow(firstVaryingRow(info, rows))
      })
      .catch(() => {
        if (live) setPreviewError('无法读取该源数据表，请稍后重试')
      })
      .finally(() => {
        if (live) setPreviewLoading(false)
      })
    return () => {
      live = false
    }
  }, [pid, previewPath, files])

  const previewHead = useMemo(() => {
    const columns = previewInfo?.columns || []
    const yearColumns = (previewInfo?.year_columns || []).filter((c) => columns.includes(c))
    const labelColumn = columns.find((c) => !yearColumns.includes(c)) || columns[0] || ''
    const valueColumns = (yearColumns.length ? yearColumns : columns.filter((c) => c !== labelColumn)).slice(0, 4)
    return { labelColumn, valueColumns }
  }, [previewInfo])

  const previewTableRows = useMemo(() => {
    const columns = previewInfo?.columns || []
    const labelIdx = columns.indexOf(previewHead.labelColumn)
    const placeColumn = isPlaceColumn(previewHead.labelColumn)
    return previewRows.slice(0, PREVIEW_TABLE_ROWS).map((row, index) => ({
      key: index,
      label: labelIdx >= 0 ? (placeColumn ? placeName(String(row[labelIdx] ?? '')) : String(row[labelIdx] ?? '')) : '',
      values: previewHead.valueColumns.map((col) => {
        const raw = row[columns.indexOf(col)]
        const numeric = cellNumber(raw)
        return numeric == null ? String(raw ?? '') : formatSeriesValue(numeric)
      }),
    }))
  }, [previewRows, previewInfo, previewHead])

  const previewSeries = useMemo(
    () => buildCsvSeries(previewInfo, previewRows, selectedRow),
    [previewInfo, previewRows, selectedRow],
  )

  const previewFile = useMemo(() => files.find((f) => f.path === previewPath) || null, [files, previewPath])
  /** 预览区标题与短单位用字典里的中文名 */
  const previewZh = useMemo(() => zhFor(zhDict, previewPath), [zhDict, previewPath])

  // 关联链路（B6）：后端没有该接口时只画后三个节点
  useEffect(() => {
    setLineage(null)
    if (!selectedComp) return
    let live = true
    const xml = (selectedComp.file || '').split(/[\\/]/).pop() || ''
    setLineageLoading(true)
    apiGet<any>('/api/model/lineage', { xml })
      .then((res) => {
        if (!live) return
        setLineage({
          available: res?.available !== false,
          chunk: res?.chunk ? String(res.chunk) : '',
          inputs: Array.isArray(res?.inputs) ? res.inputs : [],
          reason: res?.reason ? String(res.reason) : '',
          xml,
        })
      })
      .catch(() => {
        if (live) setLineage({ available: false, xml, reason: '关联链路接口还没就绪（后端 0.3 未上线）' })
      })
      .finally(() => {
        if (live) setLineageLoading(false)
      })
    return () => {
      live = false
    }
  }, [selectedComp])

  const lineageNodes = useMemo(() => {
    if (!selectedComp) return []
    const xmlName = (selectedComp.file || '').split(/[\\/]/).pop() || selectedComp.file
    const nodes: { key: string; icon: React.ReactNode; name: string; sub?: string }[] = []
    if (lineage?.available) {
      const inputs = lineage.inputs || []
      nodes.push({
        key: 'csv',
        icon: <DatabaseOutlined />,
        name: `源数据 CSV（${inputs.length} 张）`,
        sub: inputs.slice(0, 2).map((item) => item.path || '').filter(Boolean).join(' · ') || undefined,
      })
      nodes.push({
        key: 'chunk',
        icon: <CodeOutlined />,
        name: 'R 构建模块',
        sub: lineage.chunk || undefined,
      })
    }
    nodes.push({ key: 'xml', icon: <FileTextOutlined />, name: 'XML 输入', sub: xmlName })
    nodes.push({ key: 'component', icon: <AppstoreOutlined />, name: '情景组件', sub: selectedComp.name })
    nodes.push({ key: 'config', icon: <ProfileOutlined />, name: 'configuration.xml' })
    return nodes
  }, [selectedComp, lineage])

  // ---------------------------------------------------------------- 规模带下面的两张统计卡

  const coverage = useMemo(() => {
    const byModule = overview?.source_data?.by_module || []
    return CATALOG_DIRECTORIES.map((dir) => {
      const api = byModule.find((item) => item.module === dir.id)
      const list = files.filter((f) => f.module === dir.id)
      const countedFiles = numOr(api?.files, list.length)
      const rows = numOr(api?.rows, list.reduce((sum, f) => sum + (f.rows || 0), 0))
      const label = api?.label || list[0]?.module_label || dir.label
      return { ...dir, countedFiles, rows, label, tail: `${countedFiles.toLocaleString()} 表 · ${rowsInWan(rows)}` }
    })
  }, [overview, files])

  const excluded = useMemo(
    () =>
      CATALOG_EXCLUDED.map((dir) => ({
        ...dir,
        files: numOr((overview?.source_data?.by_module || []).find((i) => i.module === dir.id)?.files, files.filter((f) => f.module === dir.id).length || dir.files),
      })),
    [overview, files],
  )

  const coverageTotal = useMemo(
    () =>
      coverage.reduce(
        (acc, item) => ({ files: acc.files + item.countedFiles, rows: acc.rows + item.rows }),
        { files: 0, rows: 0 },
      ),
    [coverage],
  )

  const coverageOption = useMemo(() => {
    const ordered = [...coverage].reverse()
    const accent = cssVar('--gs-accent')
    const divider = cssVar('--gs-divider')
    const mutedInk = cssVar('--gs-muted-ink')
    const text2 = cssVar('--gs-text-2')
    return {
      textStyle: { fontFamily: cssVar('--gs-font', CHART_FONT_FALLBACK), color: text2 },
      animation: false,
      grid: { left: 4, right: 110, top: 6, bottom: 4, containLabel: true },
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'shadow' },
        valueFormatter: (value: any) => `${Number(value).toLocaleString('en-US')} 行`,
      },
      xAxis: {
        type: 'value',
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: { show: false },
        splitLine: { lineStyle: { color: divider } },
      },
      yAxis: {
        type: 'category',
        data: ordered.map((item) => item.id),
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: { color: mutedInk, fontSize: 11 },
      },
      series: [
        {
          type: 'bar',
          data: ordered.map((item) => item.rows),
          barWidth: 14,
          itemStyle: { color: accent, borderRadius: [0, 4, 4, 0] },
          label: {
            show: true,
            position: 'right',
            fontSize: 11,
            color: mutedInk,
            formatter: (params: any) => ordered[params.dataIndex]?.tail || '',
          },
        },
      ],
    }
  }, [coverage])

  const visibleTechGroups = techOpen ? TECH_GROUPS : TECH_GROUPS.slice(0, TECH_GROUPS_COLLAPSED)

  const goCsvTab = (path: string) => nav(`/parameters?view=quick&tab=csv&file=${encodeURIComponent(path)}`)
  const goConfigComponent = (row: CompRow) =>
    nav(`/parameters?view=config&component=${encodeURIComponent(row.name)}&file=${encodeURIComponent(row.file)}`)

  return (
    <div className="gs-atlas">
      {/* ---------- 3.1 规模条：无标题，8 格网格直接铺满卡片 ---------- */}
      <section className="gs-card gs-atlas__scale" aria-label="模型规模">
        <div className="gs-atlas__scale-grid">
          {kpis.map((kpi) => (
            <div className="gs-atlas__kpi" key={kpi.label}>
              <span className="gs-atlas__kpi-value">
                {kpi.value}
                {kpi.suffix ? <span className="gs-atlas__kpi-suffix">{kpi.suffix}</span> : null}
              </span>
              <span className="gs-atlas__kpi-label">{kpi.label}</span>
              <span className="gs-atlas__kpi-note">{kpi.note}</span>
            </div>
          ))}
        </div>
      </section>

      <p className="gs-atlas__foot">
        <span>依据 GCAM-China v8（基于 GCAM v8.2 框架），数字来自本机模型文件。</span>
        <a
          className="gs-linkbtn"
          href="https://github.com/umd-cgs/gcam-china"
          target="_blank"
          rel="noreferrer"
        >
          模型说明 ↗
        </a>
        {estimated && <span className="gs-atlas__foot-est">部分为默认值</span>}
      </p>

      {/* ---------- 3.2 数据链路图 ---------- */}
      <section className="gs-card gs-atlas__card" aria-labelledby="atlas-chain-title">
        <div className="gs-atlas__card-head">
          <h2 id="atlas-chain-title" className="gs-atlas__card-title">
            从数据到结果
          </h2>
          <span className="gs-atlas__card-side">每一环都可以点进去查看和修改</span>
        </div>
        <div className="gs-atlas__chain">
          {chainNodes.map((node, index) => (
            <div className="gs-atlas__chain-item" key={node.key}>
              {node.to ? (
                <button type="button" className="gs-atlas__node" onClick={() => nav(node.to)}>
                  <span className="gs-atlas__node-name">{node.name}</span>
                  <span className="gs-atlas__node-value">{node.value}</span>
                  <span className="gs-atlas__node-note">{node.note}</span>
                </button>
              ) : (
                <div className="gs-atlas__node gs-atlas__node--static">
                  <span className="gs-atlas__node-name">{node.name}</span>
                  <span className="gs-atlas__node-value">{node.value}</span>
                  <span className="gs-atlas__node-note">{node.note}</span>
                </div>
              )}
              {index < chainNodes.length - 1 && <ChainArrow />}
            </div>
          ))}
        </div>
      </section>

      {/* ---------- 3.3 / §10.2 十二个功能模块：卡片展开为大面板 ---------- */}
      <div className="gs-atlas__section-head">
        <h2 className="gs-atlas__section-title">12 个功能模块</h2>
        <span className="gs-atlas__card-side">点模块查看包含的数据、组件和技术</span>
      </div>

      <div
        className={`gs-atlas__modules-wrap${openId ? ' is-open' : ''}${gridBack ? ' is-returning' : ''}`}
        ref={wrapRef}
      >
        <div className="gs-atlas__modules" ref={gridRef} aria-hidden={openId ? true : undefined}>
          {ATLAS_MODULES.map((mod) => {
            const stats = moduleStats.get(mod.id) || { files: 0, components: 0, technologies: 0 }
            const extraKeys = mod.more != null ? mod.more : Math.max(0, mod.keywords.length - 6)
            return (
              <button
                type="button"
                key={mod.id}
                ref={(el) => {
                  if (el) cardRefs.current.set(mod.id, el)
                  else cardRefs.current.delete(mod.id)
                }}
                className={`gs-atlas__module${openId === mod.id ? ' is-open' : ''}`}
                aria-expanded={openId === mod.id}
                tabIndex={openId ? -1 : undefined}
                onClick={() => openModule(mod.id)}
              >
                <span className="gs-atlas__module-top">
                  <span className="gs-atlas__module-icon" aria-hidden="true">
                    {MODULE_ICONS[mod.icon]}
                  </span>
                  <span className="gs-atlas__module-name">{mod.name}</span>
                  <span className="gs-chip gs-chip--muted gs-atlas__module-res">{mod.resolution}</span>
                </span>
                <span className="gs-atlas__module-desc">{mod.desc}</span>
                <span className="gs-atlas__module-counts">
                  <span>
                    数据表 <strong>{stats.files.toLocaleString()}</strong>
                  </span>
                  <span>
                    组件 <strong>{stats.components.toLocaleString()}</strong>
                  </span>
                  <span title={stats.technologies > 0 ? undefined : NO_TECH_LIST}>
                    技术 <strong>{techLabel(stats.technologies)}</strong>
                  </span>
                </span>
                <span className="gs-atlas__module-keys">
                  {mod.keywords.slice(0, 6).map((keyword) => (
                    <span className="gs-atlas__chip" key={keyword}>
                      {keyword}
                    </span>
                  ))}
                  {extraKeys > 0 && <span className="gs-atlas__chip gs-atlas__chip--more">+{extraKeys}</span>}
                </span>
              </button>
            )
          })}
        </div>

        {activeModule && (
          <section
            className={`gs-card gs-atlas__panel${phase === 'opening' ? ' is-entering' : ''}${phase === 'closing' ? ' is-closing' : ''}`}
            ref={(el) => {
              panelRef.current = el
            }}
            role="region"
            aria-label={`${activeModule.name} 模块详情`}
            tabIndex={-1}
          >
            <div className="gs-atlas__panel-body">
              <div className="gs-atlas__panel-head">
                <span className="gs-atlas__panel-icon" aria-hidden="true">
                  {MODULE_ICONS[activeModule.icon]}
                </span>
                <div className="gs-atlas__panel-titlebox">
                  <div className="gs-atlas__panel-titlerow">
                    <h3 className="gs-atlas__panel-name">{activeModule.name}</h3>
                    <span className="gs-chip gs-chip--muted">{activeModule.resolution}</span>
                    <span className="gs-atlas__panel-counts">
                      数据表 <strong>{moduleFiles.length.toLocaleString()}</strong> · 组件{' '}
                      <strong>{activeStats.components.toLocaleString()}</strong> · 技术{' '}
                      <strong title={activeStats.technologies > 0 ? undefined : NO_TECH_LIST}>
                        {techLabel(activeStats.technologies)}
                      </strong>
                    </span>
                  </div>
                  <p className="gs-atlas__panel-desc">{activeModule.desc}</p>
                </div>
                <div className="gs-atlas__panel-actions">
                  {detailEdit && (
                    <button type="button" className="gs-atlas__panel-link" onClick={() => nav(detailEdit.to)}>
                      {detailEdit.label}
                    </button>
                  )}
                  <button
                    type="button"
                    className="gs-atlas__panel-close"
                    aria-label="关闭并返回 12 个模块"
                    onClick={closePanel}
                  >
                    <CloseOutlined />
                  </button>
                </div>
              </div>

              <div className="gs-atlas__panel-tabsrow">
                <div className="gs-atlas__panel-tabs" role="tablist" aria-label="模块内容">
                  {PANEL_TABS.map((tab) => {
                    const count =
                      tab.key === 'files'
                        ? moduleFiles.length
                        : tab.key === 'components'
                          ? activeStats.components
                          : activeStats.technologies
                    return (
                      <button
                        key={tab.key}
                        type="button"
                        role="tab"
                        aria-selected={detailTab === tab.key}
                        className="gs-atlas__panel-tab"
                        onClick={() => {
                          setDetailTab(tab.key)
                          setPanelSearch('')
                          setFilePage(1)
                          setCompPage(1)
                        }}
                      >
                        {tab.label}
                        <span className="gs-atlas__panel-tabcount">
                          {tab.key === 'tech' ? techLabel(count) : count.toLocaleString()}
                        </span>
                      </button>
                    )
                  })}
                </div>
                <label className="gs-atlas__panel-search">
                  <SearchOutlined />
                  <input
                    type="search"
                    aria-label="在本模块中搜索"
                    placeholder={PANEL_SEARCH_PLACEHOLDER}
                    value={panelSearch}
                    onChange={(event) => {
                      setPanelSearch(event.target.value)
                      setFilePage(1)
                      setCompPage(1)
                    }}
                  />
                </label>
              </div>

              {detailTab === 'files' && (
                <div className="gs-atlas__panel-grid">
                  <div className="gs-atlas__rows">
                    {!loaded ? (
                      <div className="gs-atlas__empty">正在读取数据目录…</div>
                    ) : filteredFiles.length === 0 ? (
                      <div className="gs-atlas__empty">
                        {moduleFiles.length
                          ? '没有匹配的源数据表'
                          : '该模块在当前数据目录里没有匹配的 gcamdata CSV 表'}
                      </div>
                    ) : (
                      <>
                        {filePageItems.map((f) => {
                          const active = f.path === previewPath
                          const zh = zhFor(zhDict, f.path)
                          const metaText = `${zh?.u || f.units || '未标注'} · ${(f.rows || 0).toLocaleString()} 行`
                          return (
                            <button
                              type="button"
                              key={f.path}
                              className={`gs-atlas__row${active ? ' is-active' : ''}`}
                              aria-pressed={active}
                              title={f.title || f.name}
                              onClick={() => {
                                autoPreviewRef.current = ''
                                setPreviewPath(f.path)
                              }}
                            >
                              <span className="gs-atlas__row-main">
                                <span className="gs-atlas__row-name">{zh?.t || f.title || f.name}</span>
                                <span className="gs-atlas__row-path" title={f.path}>
                                  {f.path}
                                </span>
                              </span>
                              <span className="gs-atlas__row-meta" title={metaText}>
                                {metaText}
                              </span>
                            </button>
                          )
                        })}
                        <div className="gs-atlas__pager">
                          <span>
                            共 {filteredFiles.length.toLocaleString()} 张表 · 第 {safeFilePage} / {filePages} 页
                          </span>
                          <span className="gs-atlas__pager-btns">
                            <button
                              type="button"
                              className="gs-atlas__pager-btn"
                              aria-label="上一页"
                              disabled={safeFilePage <= 1}
                              onClick={() => setFilePage(Math.max(1, safeFilePage - 1))}
                            >
                              ‹
                            </button>
                            <button
                              type="button"
                              className="gs-atlas__pager-btn"
                              aria-label="下一页"
                              disabled={safeFilePage >= filePages}
                              onClick={() => setFilePage(Math.min(filePages, safeFilePage + 1))}
                            >
                              ›
                            </button>
                          </span>
                        </div>
                      </>
                    )}
                  </div>

                  <div className="gs-atlas__preview-card">
                    {!previewPath ? (
                      <div className="gs-atlas__preview-hint">点左侧任一张表，这里显示前 5 行和折线图</div>
                    ) : (
                      <>
                        <div className="gs-atlas__preview-head">
                          <span className="gs-atlas__preview-name" title={previewFile?.title || previewFile?.name || ''}>
                            {previewZh?.t || previewFile?.title || previewFile?.name || previewPath}
                          </span>
                          <button type="button" className="gs-atlas__panel-link" onClick={() => goCsvTab(previewPath)}>
                            在 2.1 中编辑 →
                          </button>
                        </div>
                        <span className="gs-atlas__preview-meta">
                          {(previewFile?.path || previewPath).split(/[\\/]/).filter(Boolean).slice(-1)[0]} ·{' '}
                          {previewZh?.u || previewInfo?.units || previewFile?.units || '未标注'} ·{' '}
                          {(previewTotal || previewInfo?.rows || previewFile?.rows || 0).toLocaleString()} 行
                        </span>

                        {previewXlsx ? (
                          <div className="gs-atlas__preview-hint">Excel 表请在 2.1 的「底层源数据 CSV」里查看</div>
                        ) : previewError ? (
                          <div className="gs-atlas__preview-hint">{previewError}</div>
                        ) : previewLoading && !previewRows.length ? (
                          <div className="gs-atlas__preview-hint">正在读取前 200 行…</div>
                        ) : previewTableRows.length === 0 ? (
                          <div className="gs-atlas__preview-hint">这张表没有可预览的行</div>
                        ) : (
                          <>
                            <table className="gs-atlas__mini">
                              <thead>
                                <tr>
                                  <th scope="col">{placeColumnTitle(previewHead.labelColumn) || previewHead.labelColumn || '行'}</th>
                                  {previewHead.valueColumns.map((col) => (
                                    <th scope="col" className="is-num" key={col}>
                                      {col}
                                    </th>
                                  ))}
                                </tr>
                              </thead>
                              <tbody>
                                {previewTableRows.map((row) => (
                                  <tr
                                    key={row.key}
                                    className={row.key === selectedRow ? 'is-active' : undefined}
                                    tabIndex={0}
                                    onClick={() => setSelectedRow(row.key)}
                                    onKeyDown={(event) => {
                                      if (event.key === 'Enter' || event.key === ' ') {
                                        event.preventDefault()
                                        setSelectedRow(row.key)
                                      }
                                    }}
                                  >
                                    <td title={row.label}>{row.label}</td>
                                    {row.values.map((value, index) => (
                                      <td className="is-num" key={`${row.key}-${index}`}>
                                        {value}
                                      </td>
                                    ))}
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                            <span className="gs-atlas__preview-note">
                              {previewTableRows.find((row) => row.key === selectedRow)?.label ||
                                previewHead.labelColumn ||
                                '选中行'}
                              {' · 点表格中的行切换'}
                            </span>
                            <MiniLineChart series={previewSeries.series} />
                          </>
                        )}
                      </>
                    )}
                  </div>
                </div>
              )}

              {detailTab === 'components' && (
                <div className="gs-atlas__panel-grid">
                  <div className="gs-atlas__rows">
                    {filteredComps.length === 0 ? (
                      <div className="gs-atlas__empty">
                        {moduleComponents.length
                          ? '没有匹配的组件'
                          : '当前情景的配置里没有匹配该模块的组件'}
                      </div>
                    ) : (
                      <>
                        {compPageItems.map((row) => {
                          const key = `${row.name}\u0001${row.file}`
                          const active = key === compKey
                          return (
                            <button
                              type="button"
                              key={key}
                              className={`gs-atlas__row${active ? ' is-active' : ''}`}
                              aria-pressed={active}
                              onClick={() => setCompKey(key)}
                            >
                              <span className="gs-atlas__row-main">
                                <span className="gs-atlas__row-name">{row.name}</span>
                                <span className="gs-atlas__row-path" title={row.file}>
                                  {row.file}
                                </span>
                              </span>
                              <span className="gs-atlas__row-state">
                                <CompStatus row={row} />
                              </span>
                            </button>
                          )
                        })}
                        <div className="gs-atlas__pager">
                          <span>
                            共 {filteredComps.length.toLocaleString()} 个组件 · 第 {safeCompPage} / {compPages} 页
                          </span>
                          <span className="gs-atlas__pager-btns">
                            <button
                              type="button"
                              className="gs-atlas__pager-btn"
                              aria-label="上一页"
                              disabled={safeCompPage <= 1}
                              onClick={() => setCompPage(Math.max(1, safeCompPage - 1))}
                            >
                              ‹
                            </button>
                            <button
                              type="button"
                              className="gs-atlas__pager-btn"
                              aria-label="下一页"
                              disabled={safeCompPage >= compPages}
                              onClick={() => setCompPage(Math.min(compPages, safeCompPage + 1))}
                            >
                              ›
                            </button>
                          </span>
                        </div>
                      </>
                    )}
                  </div>

                  <div className="gs-atlas__preview-card">
                    {!selectedComp ? (
                      <div className="gs-atlas__preview-hint">点左侧任一个组件，这里显示它的关联链路</div>
                    ) : (
                      <>
                        <div className="gs-atlas__preview-head">
                          <span className="gs-atlas__preview-name">{selectedComp.name}</span>
                          <button
                            type="button"
                            className="gs-atlas__panel-link"
                            onClick={() => goConfigComponent(selectedComp)}
                          >
                            在 2.5 中定位 →
                          </button>
                        </div>
                        <span className="gs-atlas__preview-meta">{selectedComp.file}</span>
                        {lineageLoading && !lineage ? (
                          <div className="gs-atlas__preview-hint">正在读取关联链路…</div>
                        ) : (
                          <ol className="gs-atlas__lineage">
                            {lineageNodes.map((node) => (
                              <li className="gs-atlas__lineage-node" key={node.key}>
                                <span className="gs-atlas__lineage-dot" aria-hidden="true">
                                  {node.icon}
                                </span>
                                <span className="gs-atlas__lineage-text">
                                  <span className="gs-atlas__lineage-name">{node.name}</span>
                                  {node.sub ? (
                                    <span className="gs-atlas__lineage-sub" title={node.sub}>
                                      {node.sub}
                                    </span>
                                  ) : null}
                                </span>
                              </li>
                            ))}
                          </ol>
                        )}
                        {lineage && !lineage.available ? (
                          <span className="gs-atlas__preview-note">
                            {lineage.reason || '暂时查不到这个文件由哪些源数据生成'}
                          </span>
                        ) : null}
                      </>
                    )}
                  </div>
                </div>
              )}

              {detailTab === 'tech' && (
                <div className="gs-atlas__panel-tech">
                  {filteredTechGroups.length === 0 ? (
                    <div className="gs-atlas__empty">
                      {moduleTechGroups.length
                        ? '没有匹配的技术'
                        : '该模块没有单独的技术清单，参数在配置与情景组件里调整'}
                    </div>
                  ) : (
                    filteredTechGroups.map((group) => <TechGroupBlock key={group.id} group={group} />)
                  )}
                </div>
              )}
            </div>
          </section>
        )}
      </div>

      {/* ---------- 3.4 技术清单 ---------- */}
      <section className="gs-card gs-atlas__card" aria-labelledby="atlas-tech-title">
        <div className="gs-atlas__card-head">
          <h2 id="atlas-tech-title" className="gs-atlas__card-title">
            技术清单
          </h2>
          <span className="gs-atlas__card-side">
            共 {TECH_TOTAL} 项技术 · {TECH_GROUPS.length} 组
          </span>
        </div>
        {visibleTechGroups.map((group) => (
          <TechGroupBlock key={group.id} group={group} />
        ))}
        {TECH_GROUPS.length > TECH_GROUPS_COLLAPSED && (
          <div>
            <button type="button" className="gs-linkbtn" onClick={() => setTechOpen((v) => !v)}>
              {techOpen ? '收起' : `展开全部 ${TECH_GROUPS.length} 组`}
            </button>
          </div>
        )}
      </section>

      {/* ---------- 3.5 源数据覆盖 ---------- */}
      <section className="gs-card gs-atlas__card" aria-labelledby="atlas-coverage-title">
        <div className="gs-atlas__card-head">
          <h2 id="atlas-coverage-title" className="gs-atlas__card-title">
            源数据覆盖
          </h2>
          <span className="gs-atlas__card-side">按 gcamdata 数据目录统计</span>
        </div>
        <div className="gs-atlas__cov">
          <div className="gs-atlas__cov-chart">
            {coverage.every((item) => item.rows === 0) ? (
              <div className="gs-atlas__empty">{loaded ? '没有读到源数据目录（检查模型数据目录是否就绪）' : '正在读取数据目录…'}</div>
            ) : (
              <ReactECharts
                option={coverageOption}
                notMerge
                style={{ height: Math.max(170, coverage.length * 32) }}
                onEvents={{
                  click: (params: any) => {
                    const ordered = [...coverage].reverse()
                    const hit = ordered[params?.dataIndex ?? -1]
                    if (hit?.module) openModule(hit.module)
                  },
                }}
              />
            )}
            <p className="gs-atlas__cov-note">
              另有
              {excluded.map((item, index) => (
                <span key={item.id}>
                  {index > 0 ? '、' : ''}
                  {item.label} {item.files.toLocaleString()} 表
                </span>
              ))}
              ，中国模型不使用。
            </p>
          </div>
          <div className="gs-atlas__cov-tbl">
            <table>
              <thead>
                <tr>
                  <th scope="col">目录</th>
                  <th scope="col" className="is-num">
                    表数
                  </th>
                  <th scope="col" className="is-num">
                    行数
                  </th>
                </tr>
              </thead>
              <tbody>
                {coverage.map((item) => (
                  <tr key={item.id}>
                    <td>
                      <span className="gs-mono">{item.id}</span>{' '}
                      <span className="gs-atlas__card-sub">{item.label}</span>
                    </td>
                    <td className="is-num">{item.countedFiles.toLocaleString()}</td>
                    <td className="is-num">{item.rows.toLocaleString()}</td>
                  </tr>
                ))}
                <tr className="is-total">
                  <td>合计</td>
                  <td className="is-num">{coverageTotal.files.toLocaleString()}</td>
                  <td className="is-num">{coverageTotal.rows.toLocaleString()}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </section>
    </div>
  )
}
