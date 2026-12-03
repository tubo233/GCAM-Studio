import type { PreflightFix, PreflightIssue } from '../types'

/**
 * 运行前检查问题 → 「去修改」跳转路径。
 * 路由与后端约定 B2 的 view 表一一对应；带过去的参数由目标页面负责定位与高亮。
 */

type FixView = PreflightFix['view']

/** 每个 view 允许携带的参数，顺序即拼进 URL 的顺序。 */
const VIEW_PARAMS: Record<FixView, string[]> = {
  scenario: ['focus'],
  policy: ['market', 'file'],
  config: ['component', 'file'],
  xml: ['file'],
  csv: ['file'],
  parameter: ['source', 'query'],
}

const VIEW_PATH: Record<FixView, string> = {
  scenario: '/scenario',
  policy: '/parameters',
  config: '/parameters',
  xml: '/parameters',
  csv: '/parameters',
  parameter: '/parameters',
}

/** 每个 view 固定带上的定位参数（子页与内部页签）。 */
const VIEW_BASE: Record<FixView, Record<string, string>> = {
  scenario: {},
  policy: { view: 'policy' },
  config: { view: 'config' },
  xml: { view: 'quick', tab: 'raw-xml' },
  csv: { view: 'quick', tab: 'csv' },
  parameter: { view: 'quick', tab: 'xml' },
}

const isView = (value: any): value is FixView =>
  typeof value === 'string' && Object.prototype.hasOwnProperty.call(VIEW_PATH, value)

/** 一条 fix 对应的可跳转路径；无法定位时返回空串（此时不显示按钮）。 */
export function fixToPath(fix: PreflightFix): string {
  if (!fix || !isView(fix.view)) return ''
  const search = new URLSearchParams()
  Object.entries(VIEW_BASE[fix.view]).forEach(([key, value]) => search.set(key, value))
  const params = fix.params || {}
  VIEW_PARAMS[fix.view].forEach((key) => {
    const value = params[key]
    if (value === null || value === undefined || value === '') return
    search.set(key, String(value))
  })
  // 第 1 步只能靠 focus 定位，没有 focus 就没有意义
  if (fix.view === 'scenario' && !search.get('focus')) return ''
  return `${VIEW_PATH[fix.view]}?${search.toString()}`
}

/** 从问题正文里取出目标碳市场名称，例如「目标市场为 CO2_LTG」。 */
export function marketFromMessage(message: string): string {
  const matched = (message || '').match(/目标市场为\s*([A-Za-z0-9_\-]+)/)
  return matched?.[1] || ''
}

const baseName = (path: string) => {
  if (!path) return ''
  const parts = path.replace(/\\/g, '/').split('/')
  return parts[parts.length - 1] || ''
}

/**
 * 问题的「去修改」列表：优先后端给的 fixes，旧后端没有 fixes 时按 code 兜底。
 * 返回空数组表示没有合适的跳转目标（不显示按钮）。
 */
export function issueFixes(issue: PreflightIssue): PreflightFix[] {
  if (!issue) return []
  const given = Array.isArray(issue.fixes) ? issue.fixes.filter((fix) => !!fixToPath(fix)) : []
  if (given.length) return given

  const file = issue.file || ''
  const market = marketFromMessage(issue.message)
  switch (issue.code) {
    case 'carbon_price_missing':
    case 'carbon_price_uncertain': {
      const fixes: PreflightFix[] = []
      if (market) fixes.push({ label: '去连接碳市场', view: 'policy', params: { market } })
      fixes.push({ label: '关闭目标搜索', view: 'scenario', params: { focus: 'find-path' } })
      return fixes
    }
    case 'target_file_missing':
    case 'target_file_invalid':
    case 'target_root_unexpected': {
      const fixes: PreflightFix[] = [
        { label: '指定目标文件', view: 'scenario', params: { focus: 'target-file' } },
      ]
      if (file) fixes.push({ label: '在 XML 中查看目标文件', view: 'xml', params: { file } })
      return fixes
    }
    case 'input_file_missing':
      return file
        ? [
            {
              label: '查看所在组件',
              view: 'config',
              params: { component: baseName(file).replace(/\.xml$/i, ''), file },
            },
          ]
        : []
    case 'policy_xml_invalid':
    case 'policy_root_unexpected':
      return file
        ? [
            { label: '在 XML 中打开这个文件', view: 'xml', params: { file } },
            { label: '查看所属组件', view: 'config', params: { file } },
          ]
        : []
    case 'parameter_edit_unmatched':
      return file ? [{ label: '查看这条参数修改', view: 'parameter', params: { source: file } }] : []
    case 'find_path_full_horizon':
      return [{ label: '调整停止年', view: 'scenario', params: { focus: 'stop-year' } }]
    case 'provincial_coverage_review':
      return market ? [{ label: '查看该碳市场', view: 'policy', params: { market } }] : []
    default:
      return []
  }
}

/**
 * 画板 PreflightFix：问题的第一句作醒目的标题，其余说明与处理建议合成灰色正文（默认两行，可展开）。
 * 没有句号或只有一句时，整条作标题，正文只放处理建议。
 */
export function splitIssueMessage(message: string, hint?: string): { title: string; detail: string } {
  const text = String(message || '').trim()
  const cut = text.indexOf('。')
  const title = cut >= 0 && cut < text.length - 1 ? text.slice(0, cut + 1) : text
  const rest = cut >= 0 && cut < text.length - 1 ? text.slice(cut + 1).trim() : ''
  const detail = [rest, String(hint || '').trim()].filter(Boolean).join(' ')
  return { title, detail }
}
