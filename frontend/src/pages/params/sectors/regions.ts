/** GCAM-China 的 31 个省级地区（代码与后端 provincial 模块一致），按行政区顺序排列。 */
export type Province = { code: string; name: string }

export const PROVINCES: Province[] = [
  { code: 'BJ', name: '北京' },
  { code: 'TJ', name: '天津' },
  { code: 'HE', name: '河北' },
  { code: 'SX', name: '山西' },
  { code: 'NM', name: '内蒙古' },
  { code: 'LN', name: '辽宁' },
  { code: 'JL', name: '吉林' },
  { code: 'HL', name: '黑龙江' },
  { code: 'SH', name: '上海' },
  { code: 'JS', name: '江苏' },
  { code: 'ZJ', name: '浙江' },
  { code: 'AH', name: '安徽' },
  { code: 'FJ', name: '福建' },
  { code: 'JX', name: '江西' },
  { code: 'SD', name: '山东' },
  { code: 'HA', name: '河南' },
  { code: 'HB', name: '湖北' },
  { code: 'HN', name: '湖南' },
  { code: 'GD', name: '广东' },
  { code: 'GX', name: '广西' },
  { code: 'HI', name: '海南' },
  { code: 'CQ', name: '重庆' },
  { code: 'SC', name: '四川' },
  { code: 'GZ', name: '贵州' },
  { code: 'YN', name: '云南' },
  { code: 'XZ', name: '西藏' },
  { code: 'SN', name: '陕西' },
  { code: 'GS', name: '甘肃' },
  { code: 'QH', name: '青海' },
  { code: 'NX', name: '宁夏' },
  { code: 'XJ', name: '新疆' },
]

const NAMES = new Map(PROVINCES.map((p) => [p.code, p.name]))

/** 地区代码转中文名；不认识的代码原样返回（电网、全国、流域节点等）。 */
export function provinceName(code?: string | null): string {
  if (!code) return ''
  const key = String(code).trim().toUpperCase()
  return NAMES.get(key) || String(code).trim()
}
