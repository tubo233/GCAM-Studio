/**
 * 2.5 的分组与路径小工具。
 *
 * 分组沿用 2.2 的 12 个模块（`catalog/modelAtlas.ts` 的关键词表），另加「求解器」「中国省级补充」「其他」。
 * 组件没有 catalog 的 module 字段，所以只用关键词匹配：命中越长的关键词越优先，
 * 这样 `coal_vintage_CHINA.xml` 会归到电力（vintage）而不是资源（coal）。
 */
import { ATLAS_MODULES } from '../../../catalog/modelAtlas'

export type ComponentGroup = { id: string; name: string }

export const EXTRA_GROUPS: ComponentGroup[] = [
  { id: 'solver', name: '求解器' },
  { id: 'china_supplement', name: '中国省级补充' },
  { id: 'other', name: '其他' },
]

/** 组件列表的组顺序：与 2.2 的 12 个模块一致，之后是三个补充组 */
export const COMPONENT_GROUPS: ComponentGroup[] = [
  ...ATLAS_MODULES.map((mod) => ({ id: mod.id, name: mod.name })),
  ...EXTRA_GROUPS,
]

/** modelAtlas 的关键词表没覆盖到的 GCAM-China 组件名，按顺序兜底 */
const FALLBACK_RULES: { id: string; re: RegExp }[] = [
  { id: 'socio', re: /socio|populat|gdp|ssp/ },
  { id: 'aglu', re: /aglu|agricultur|livestock|meat|pasture|crop|forest|biomass/ },
  { id: 'water', re: /water|irrigat|basin/ },
  { id: 'emissions', re: /emission|ghg|co2|nonco2|mac/ },
  { id: 'climate', re: /hector|climate|forcing/ },
  { id: 'policy', re: /policy|carbon|tax|cap|linked|uct|ffict|target|renewable/ },
  { id: 'industry', re: /industry|cement|steel|chemical|alumin|paper|food/ },
  { id: 'buildings', re: /building|floorspace|hdcdd|appliance/ },
  { id: 'transport', re: /transport|trn|vehicle|freight/ },
  { id: 'hydrogen_fuels', re: /hydrog|refin|liquid|h2|heat/ },
  { id: 'electricity', re: /elec|grid|nuclear|wind|solar|load/ },
  { id: 'resources', re: /resource|coal|gas|oil|uranium|trade|supply|price/ },
]

/** 组件名 + 文件路径 → 组 id */
export function groupOfComponent(name: string, file: string): string {
  const haystack = `${file || ''} ${name || ''}`.toLowerCase()
  if (!haystack.trim()) return 'other'
  if (haystack.includes('solver')) return 'solver'
  if (/\/extra\/|supplement|provincial_coverage|provincial_co2_links/.test(haystack)) return 'china_supplement'

  let best = ''
  let bestScore = 0
  for (const mod of ATLAS_MODULES) {
    for (const pattern of mod.patterns) {
      const needle = String(pattern || '').toLowerCase()
      if (!needle || !haystack.includes(needle)) continue
      // 命中的关键词越长越具体：'vintage' 胜过 'coal'，'hydrogen' 胜过 'hydro'
      if (needle.length > bestScore) {
        best = mod.id
        bestScore = needle.length
      }
    }
  }
  if (best) return best

  for (const rule of FALLBACK_RULES) {
    if (rule.re.test(haystack)) return rule.id
  }
  return 'other'
}

export function groupName(id: string): string {
  return COMPONENT_GROUPS.find((g) => g.id === id)?.name || '其他'
}

/** 后端 B6 给的中文组名 / 组 id → 本地组 id；对不上时退回按文件关键词判断 */
export function resolveGroup(rawGroup: string | undefined, name: string, file: string): string {
  const raw = String(rawGroup || '').trim()
  if (raw) {
    const byId = COMPONENT_GROUPS.find((g) => g.id === raw)
    if (byId) return byId.id
    const byName = COMPONENT_GROUPS.find((g) => g.name === raw)
    if (byName) return byName.id
  }
  return groupOfComponent(name, file)
}

/** 文件名（去目录） */
export function fileNameOf(path: string): string {
  const text = String(path || '').replace(/\\/g, '/')
  const idx = text.lastIndexOf('/')
  return idx >= 0 ? text.slice(idx + 1) : text
}

/**
 * 配置里的文件值 → 参数编辑接口的 source 键（相对模型根目录，如 `input/gcamdata/xml/x.xml`）。
 * 配置里通常写 `../input/gcamdata/xml/x.xml`，也可能是绝对路径。
 */
export function sourceKeyOf(file: string): string {
  let path = String(file || '').replace(/\\/g, '/').trim()
  if (!path) return ''
  const marker = path.toLowerCase().lastIndexOf('/input/')
  if (marker >= 0) {
    path = path.slice(marker + 1)
  } else {
    path = path.replace(/^(\.\.\/)+/, '').replace(/^\.\//, '')
  }
  const parts: string[] = []
  for (const segment of path.split('/')) {
    if (!segment || segment === '.') continue
    if (segment === '..') {
      parts.pop()
      continue
    }
    parts.push(segment)
  }
  return parts.join('/')
}

/** 省略中间的文件路径（行内空间有限） */
export function middleEllipsis(text: string, head = 12, tail = 20): string {
  const value = String(text || '')
  if (value.length <= head + tail + 1) return value
  return `${value.slice(0, head)}…${value.slice(-tail)}`
}
