import type { XmlItem } from '../../../types'
import { PROVINCES, provinceCodes } from './provinces'
import type { MarketItem, MarketStatus, PolicyItem } from './types'

/** 政策分组：顺序即设计说明 §5.2 左栏的分组顺序。 */
export const GROUP_ORDER: { label: string; types: string[] }[] = [
  { label: '碳税', types: ['carbon_tax'] },
  { label: '排放总量与净零', types: ['emission_cap', 'net_zero'] },
  { label: '目标搜索', types: ['target_finder'] },
  { label: '全球统一碳价（UCT / FFICT）', types: ['uct', 'ffict'] },
  { label: '辐射强迫目标', types: ['forcing_target'] },
  { label: '联动政策', types: ['linked_ghg'] },
  { label: '省级政策', types: ['provincial'] },
  { label: '可再生配额', types: ['renewable_standard'] },
  // 负排放预算是对负排放量的预算约束，不属于上面任何一组（B5-polish）
  { label: '其他', types: ['other', 'negative_emissions_budget'] },
]

const TYPE_LABEL: Record<string, string> = {
  carbon_tax: '碳税',
  emission_cap: '排放上限',
  net_zero: '净零',
  target_finder: '目标搜索',
  uct: '统一碳价',
  ffict: '统一碳价',
  forcing_target: '辐射强迫目标',
  linked_ghg: '联动政策',
  provincial: '省级政策',
  renewable_standard: '可再生配额',
  negative_emissions_budget: '负排放预算',
  other: '其他',
}

/** 除「其他」以外的已知类型（用于把未识别的类型收进「其他」组） */
const KNOWN_TYPES = new Set(
  GROUP_ORDER.filter((g) => g.label !== '其他').flatMap((g) => g.types),
)

/**
 * 本身是碳价、或求解时产生碳价的政策类型：省级覆盖检查沿用设计稿的「哪些省真的用到了这个碳价」。
 * 其余类型（负排放预算、可再生配额、省级政策、其他）的市场不一定是碳价，改用「哪些省连接了这个市场」。
 */
const CARBON_PRICE_TYPES = new Set([
  'carbon_tax',
  'emission_cap',
  'net_zero',
  'target_finder',
  'uct',
  'ffict',
  'forcing_target',
  'linked_ghg',
])

export function coverageHeading(type: string): string {
  return CARBON_PRICE_TYPES.has(type) ? '哪些省真的用到了这个碳价' : '哪些省连接了这个市场'
}

/** 单位的显示写法：只把 MTC 写成 MtC（同一单位，和 CCS 面板一致）；其余单位照原样显示，不猜。 */
export function displayUnit(unit: string): string {
  return unit === 'MTC' ? 'MtC' : unit
}

export function typeLabelOf(item: PolicyItem): string {
  const label = (item.type_label || '').trim()
  return label || TYPE_LABEL[item.type] || '其他'
}

export function inGroup(item: PolicyItem, groupLabel: string): boolean {
  if (groupLabel === '其他') return !KNOWN_TYPES.has(item.type)
  const group = GROUP_ORDER.find((g) => g.label === groupLabel)
  return !!group && group.types.includes(item.type)
}

export function kindLabel(kind?: string): string {
  const key = String(kind || '').toLowerCase()
  if (key === 'tax') return '税'
  if (key === 'cap' || key === 'cap_trade' || key === 'constraint') return '上限'
  if (key === 'target') return '目标'
  if (key === 'linked') return '联动'
  return kind || '—'
}

/** 年份：两个端点写成区间，密集列表压成区间，其余列前 6 个 */
export function yearText(years?: number[] | null): string {
  const list = (years || [])
    .map((year) => Number(year))
    .filter((year) => Number.isFinite(year))
    .sort((a, b) => a - b)
  if (!list.length) return ''
  if (list.length === 1) return String(list[0])
  if (list.length === 2) return list[0] === list[1] ? String(list[0]) : `${list[0]}–${list[1]}`
  const dense = list.every((year, index) => index === 0 || year - list[index - 1] <= 5)
  if (dense) return `${list[0]}–${list[list.length - 1]}`
  return list.slice(0, 6).join('、') + (list.length > 6 ? ' 等' : '')
}

/** 地区：全国 31 省写成「中国」，几个省写中文名 */
export function regionText(regions?: string[] | null): string {
  const list = (regions || []).map((region) => String(region ?? '').trim()).filter(Boolean)
  if (!list.length) return ''
  const codes = provinceCodes(list)
  if (codes.size >= PROVINCES.length) return '中国'
  if (codes.size > 0) {
    const names = PROVINCES.filter((p) => codes.has(p.code)).map((p) => p.name)
    return names.length <= 4 ? names.join('、') : `${names.slice(0, 4).join('、')} 等 ${names.length} 个地区`
  }
  const joined = list.slice(0, 4).join('、')
  return list.length > 4 ? `${joined} 等 ${list.length} 个地区` : joined
}

/** 左栏每行第二行的灰字：市场 · 年份 · 地区 */
export function policyMeta(item: PolicyItem): string {
  const markets = (item.markets || []).map((market) => market.name).filter(Boolean)
  return [markets.slice(0, 2).join('、'), yearText(item.years), regionText(item.regions)]
    .filter(Boolean)
    .join(' · ')
}

/** `../input/policy/xxx.xml` → `xxx.xml` */
export function policyPath(value: string | undefined | null): string | undefined {
  return ('/' + String(value ?? '').replace(/\\/g, '/')).match(/\/input\/policy\/(.+)$/i)?.[1]
}

/**
 * B5 给的 path 是相对模型根目录的（`input/policy/x.xml`），
 * 而 `/api/xml/content`、配置组件和 catalog 用的都是相对 `input/policy` 的文件名。
 */
export function stripPolicyPrefix(value: string | undefined | null): string {
  return policyPath(value) || String(value ?? '').replace(/\\/g, '/')
}

export function policyRow(path: string): { name: string; value: string } {
  return { name: path.replace(/\.xml$/i, ''), value: '../input/policy/' + path }
}

export function setField(
  rows: { name: string; value: string }[],
  name: string,
  value: string,
): { name: string; value: string }[] {
  return rows.some((row) => row.name === name)
    ? rows.map((row) => (row.name === name ? { ...row, value } : row))
    : [...rows, { name, value }]
}

export function isMissingEndpoint(error: any): boolean {
  const status = error?.response?.status
  return status === 404 || status === 405
}

export function errorText(error: any, fallback: string): string {
  const detail = error?.response?.data?.detail
  if (typeof detail === 'string') return detail
  if (detail?.message) return String(detail.message)
  return error?.message || fallback
}

export function marketStatus(market: MarketItem): MarketStatus {
  const status = String(market.status || '')
  if (status === 'linked' || status === 'partial' || status === 'unlinked') return status
  const linked = provinceCodes(market.linked_regions).size
  if (linked >= PROVINCES.length) return 'linked'
  return linked === 0 ? 'unlinked' : 'partial'
}

export function marketStatusLabel(status: MarketStatus): string {
  return status === 'linked' ? '已连接' : status === 'partial' ? '部分连接' : '未连接'
}

export function marketStatusChip(status: MarketStatus): string {
  return status === 'linked' ? 'gs-chip--ok' : status === 'partial' ? 'gs-chip--warn' : 'gs-chip--err'
}

/** 归一化 B5 返回的政策条目 */
export function normalizePolicy(raw: any): PolicyItem {
  const full = String(raw?.path || '').replace(/\\/g, '/')
  const path = stripPolicyPrefix(full)
  return {
    id: String(raw?.id || `policy:${path}`),
    path,
    name: String(raw?.name || path.split('/').pop() || path).replace(/\.xml$/i, ''),
    type: String(raw?.type || 'other'),
    type_label: raw?.type_label ? String(raw.type_label) : undefined,
    enabled: !!raw?.enabled,
    component: raw?.component ? String(raw.component) : undefined,
    markets: Array.isArray(raw?.markets)
      ? raw.markets
          .map((market: any) => ({
            name: String(market?.name || ''),
            kind: market?.kind ? String(market.kind) : undefined,
            gas: market?.gas ? String(market.gas) : undefined,
          }))
          .filter((market: { name: string }) => !!market.name)
      : [],
    regions: Array.isArray(raw?.regions) ? raw.regions.map((region: any) => String(region)) : [],
    years: Array.isArray(raw?.years)
      ? raw.years.map((year: any) => Number(year)).filter((year: number) => Number.isFinite(year))
      : [],
    overlay: !!raw?.overlay,
  }
}

/** 文件名启发式：后端 B5 不可用时用来分组（只在兜底模式使用） */
export function guessType(path: string): string {
  const name = (path || '').toLowerCase()
  if (/target[_-]?(finder|find)|finder/.test(name)) return 'target_finder'
  if (/ffict/.test(name)) return 'ffict'
  if (/uct|uniform[_-]?carbon/.test(name)) return 'uct'
  if (/net[_-]?zero|netzero/.test(name)) return 'net_zero'
  if (/forcing/.test(name)) return 'forcing_target'
  if (/linked|linkage/.test(name)) return 'linked_ghg'
  if (/negative[_-]?emiss/.test(name)) return 'negative_emissions_budget'
  if (/renew|rps|portfolio|standard/.test(name)) return 'renewable_standard'
  if (/carbon[_-]?tax|tax|co2[_-]?price|price/.test(name)) return 'carbon_tax'
  if (/cap|budget|constraint|emission/.test(name)) return 'emission_cap'
  if (/provinc|_sc_|_cq_|sichuan|chongqing|prov_/.test(name)) return 'provincial'
  return 'other'
}

/** 兜底模式：由 catalog 的政策文件 + 情景配置的启用状态拼出政策条目 */
export function fallbackPolicy(file: XmlItem, enabledPaths: Set<string>): PolicyItem {
  const path = stripPolicyPrefix(String(file?.path || ''))
  return {
    id: `policy:${path}`,
    path,
    name: String(file?.name || path.split('/').pop() || path).replace(/\.xml$/i, ''),
    type: guessType(path),
    enabled: enabledPaths.has(path),
    markets: [],
    regions: [],
    years: [],
  }
}
