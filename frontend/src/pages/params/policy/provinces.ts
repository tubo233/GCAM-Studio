/** GCAM-China 的 31 个省级地区：代码 + 中文简称（顺序按代码字母序，与 2.4 的格子图一致）。 */

export type Province = { code: string; name: string }

export type ProvinceCellState = 'linked' | 'unlinked' | 'na'

export const PROVINCES: Province[] = [
  { code: 'AH', name: '安徽' },
  { code: 'BJ', name: '北京' },
  { code: 'CQ', name: '重庆' },
  { code: 'FJ', name: '福建' },
  { code: 'GD', name: '广东' },
  { code: 'GS', name: '甘肃' },
  { code: 'GX', name: '广西' },
  { code: 'GZ', name: '贵州' },
  { code: 'HA', name: '河南' },
  { code: 'HB', name: '湖北' },
  { code: 'HE', name: '河北' },
  { code: 'HI', name: '海南' },
  { code: 'HL', name: '黑龙江' },
  { code: 'HN', name: '湖南' },
  { code: 'JL', name: '吉林' },
  { code: 'JS', name: '江苏' },
  { code: 'JX', name: '江西' },
  { code: 'LN', name: '辽宁' },
  { code: 'NM', name: '内蒙古' },
  { code: 'NX', name: '宁夏' },
  { code: 'QH', name: '青海' },
  { code: 'SC', name: '四川' },
  { code: 'SD', name: '山东' },
  { code: 'SH', name: '上海' },
  { code: 'SN', name: '陕西' },
  { code: 'SX', name: '山西' },
  { code: 'TJ', name: '天津' },
  { code: 'XJ', name: '新疆' },
  { code: 'XZ', name: '西藏' },
  { code: 'YN', name: '云南' },
  { code: 'ZJ', name: '浙江' },
]

const BY_CODE = new Map(PROVINCES.map((p) => [p.code, p]))
const BY_NAME = new Map(PROVINCES.map((p) => [p.name, p]))

/** 表示「全国」的地区写法 */
const NATION_WIDE = new Set(['china', 'chn', 'prc', '中国', '全国', 'national', 'nation', 'global'])

export function provinceName(code: string): string {
  return BY_CODE.get(String(code).toUpperCase())?.name || code
}

/** 把后端给的地区列表（省代码 / 中文名 / 「China」）展开成 31 省代码集合。 */
export function provinceCodes(regions?: (string | null | undefined)[]): Set<string> {
  const out = new Set<string>()
  for (const raw of regions || []) {
    const token = String(raw ?? '').trim()
    if (!token) continue
    const lower = token.toLowerCase()
    if (NATION_WIDE.has(lower)) {
      PROVINCES.forEach((p) => out.add(p.code))
      continue
    }
    const upper = token.toUpperCase()
    if (BY_CODE.has(upper)) {
      out.add(upper)
      continue
    }
    const hit = BY_NAME.get(token)
    if (hit) out.add(hit.code)
  }
  return out
}

/** 每个省在三态格子图里的状态：已连接 / 未连接 / 不适用。 */
export function buildProvinceStates(linked?: string[], unlinked?: string[]): Map<string, ProvinceCellState> {
  const on = provinceCodes(linked)
  const off = provinceCodes(unlinked)
  const states = new Map<string, ProvinceCellState>()
  for (const province of PROVINCES) {
    const state: ProvinceCellState = on.has(province.code) ? 'linked' : off.has(province.code) ? 'unlinked' : 'na'
    states.set(province.code, state)
  }
  return states
}
