import type { Series } from '../../../components/SeriesChartPanel'
import { fieldLabel } from './categories'
import { provinceName } from './regions'

/** GET /api/profiles/{pid}/sectors 的节点（B4） */
export type SectorNode = {
  id: string
  label: string
  children?: SectorNode[]
  supplysectors?: string[]
  subsectors?: string[]
  sources?: string[]
  fields?: string[]
  technologies?: number
  rows?: number
}

/** parameter-rows 的一行：0.2 已有 id/field/label/value/original/specified，B4 补 region/supplysector/subsector/unit */
export type ParamRow = {
  id: string
  field: string
  label?: string
  value: string
  original?: string
  specified?: boolean
  unit?: string
  year?: number | string
  region?: string
  supplysector?: string
  subsector?: string
  /** 0.2 后端只有一个通用的 sector 字段 */
  sector?: string
  technology?: string
  input?: string
  policy?: string
  /** 前端在合并多个来源时打的标记，不参与分组 */
  __source?: string
  [k: string]: any
}

/** GET /api/profiles/{pid}/parameter-series 的返回（B4） */
export type ParamSeries = {
  field?: string
  label?: string
  unit?: string
  dims?: Record<string, string>
  points?: { year: number | string; value: number | string | null; original?: number | string | null; specified?: boolean }[]
}

export const PAGE_SIZE = 60

/** 原值与当前值是否不同（单元格是否「已改」） */
export function isChanged(row: ParamRow): boolean {
  const value = row.value == null ? '' : String(row.value).trim()
  const original = row.original == null ? '' : String(row.original).trim()
  return value !== original
}

/** 数值或 null（空字符串、非数字都当缺测） */
export function numOrNull(raw: unknown): number | null {
  if (raw == null) return null
  const text = String(raw).replace(/,/g, '').trim()
  if (!text) return null
  const value = Number(text)
  return Number.isFinite(value) ? value : null
}

/** 批量修改算出来的值：去掉浮点尾巴，不留科学计数法 */
export function formatNumberInput(value: number): string {
  if (!Number.isFinite(value)) return ''
  const abs = Math.abs(value)
  const rounded = abs >= 1 ? Math.round(value * 1e6) / 1e6 : Number(value.toPrecision(6))
  return String(rounded)
}

export function subSectorText(row: ParamRow): string {
  return String(row.subsector || row.sector || row.supplysector || '').trim()
}

export function technologyText(row: ParamRow): string {
  return String(row.technology || '').trim()
}

export function regionText(row: ParamRow): string {
  return provinceName(row.region) || '全部区域'
}

export function yearText(row: ParamRow): string {
  return row.year == null || row.year === '' ? '—' : String(row.year)
}

/** 图表小标题：地区 · 子部门 · 技术 */
export function rowTitle(row: ParamRow): string {
  return [regionText(row), subSectorText(row), technologyText(row)].filter(Boolean).join(' · ')
}

/** 图表副标题：字段中文名 · 单位 */
export function rowSubtitle(row: ParamRow): string {
  return [fieldLabel(row.field, row.label), row.unit].filter(Boolean).join(' · ')
}

/** 分组维度的所有键：除年份、编号、数值与原值状态外的全部字段 */
const NOT_DIMENSION = new Set(['id', 'year', 'value', 'original', 'specified', '__source'])

function dimensionKey(row: ParamRow): string {
  return Object.keys(row)
    .filter((k) => !NOT_DIMENSION.has(k) && row[k] != null && row[k] !== '')
    .sort()
    .map((k) => `${k}=${String(row[k])}`)
    .join('\u0001')
}

/**
 * 后端没有 parameter-series 时的兜底：用已加载的行里除年份外维度相同的那些行自己画。
 * 返回的两条线分别是被选行所在年份的当前值与原值。
 */
export function seriesFromLoadedRows(rows: ParamRow[], row: ParamRow): Series[] {
  const key = dimensionKey(row)
  const same = rows.filter((r) => r.__source === row.__source && dimensionKey(r) === key)
  const points = same
    .map((r) => ({ year: Number(r.year), value: r.value, original: r.original }))
    .filter((p) => Number.isFinite(p.year))
    .sort((a, b) => a.year - b.year)
  if (!points.length) return []
  const current = points.map((p) => ({ year: p.year, value: numOrNull(p.value) }))
  const changed = points.some((p) => numOrNull(p.value) !== numOrNull(p.original))
  const series: Series[] = [{ name: '当前值', points: current }]
  if (changed) {
    series.unshift({
      name: '原值',
      points: points.map((p) => ({ year: p.year, value: numOrNull(p.original) })),
      dashed: true,
    })
  }
  return series
}

/** 把 /sectors 返回的树整理成前端能安全使用的结构（补全 id/label、去掉空项） */
export function normalizeNodes(raw: any): SectorNode[] {
  if (!Array.isArray(raw)) return []
  const strings = (value: any): string[] | undefined =>
    Array.isArray(value) ? value.map((item) => String(item)).filter(Boolean) : undefined
  return raw
    .filter((item: any) => item && (item.id || item.label))
    .map((item: any) => ({
      id: String(item.id || item.label),
      label: String(item.label || item.id),
      children: Array.isArray(item.children) ? normalizeNodes(item.children) : undefined,
      sources: strings(item.sources),
      fields: strings(item.fields),
      suppliesectors: strings(item.supplysectors),
      subsectors: strings(item.subsectors),
      technologies: typeof item.technologies === 'number' ? item.technologies : undefined,
      rows: typeof item.rows === 'number' ? item.rows : undefined,
    }))
}

/** 节点（含子孙）能编辑的字段集合 */
export function nodeFields(node: SectorNode | null): string[] {
  if (!node) return []
  const set = new Set<string>(node.fields || [])
  ;(node.children || []).forEach((child) => nodeFields(child).forEach((f) => set.add(f)))
  return Array.from(set)
}

/** 节点（含子孙）涉及的来源文件，去重保序 */
export function nodeSources(node: SectorNode | null): string[] {
  if (!node) return []
  const list: string[] = [...(node.sources || [])]
  ;(node.children || []).forEach((child) => nodeSources(child).forEach((s) => list.includes(s) || list.push(s)))
  return list
}

/** 节点（含子孙）的精确过滤维度：只取恰好一个值的那些，多值的在前端过滤 */
export function nodeFilters(node: SectorNode | null): { supplysector?: string; subsector?: string; subsectors: string[] } {
  if (!node) return { subsectors: [] }
  const supplies = new Set<string>()
  const subs = new Set<string>()
  const walk = (n: SectorNode) => {
    ;(n.supplysectors || []).forEach((v) => supplies.add(v))
    ;(n.subsectors || []).forEach((v) => subs.add(v))
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return {
    supplysector: supplies.size === 1 ? Array.from(supplies)[0] : undefined,
    subsector: subs.size === 1 ? Array.from(subs)[0] : undefined,
    subsectors: Array.from(subs),
  }
}
