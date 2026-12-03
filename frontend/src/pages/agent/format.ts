/** 展示层统一用词：界面上不出现「证据」，后端/模型文本里的旧用词显示为「来源」（只替换这一个词）。 */
export function cleanText(value: unknown): string {
  return String(value ?? '').split('证据').join('来源')
}

export function fmtInt(value: unknown): string {
  if (value == null || value === '') return '—'
  const n = Number(value)
  return Number.isFinite(n) ? n.toLocaleString('en-US') : '—'
}

export function fmtNum(value: unknown, digits = 2): string {
  if (value == null || value === '') return '—'
  const n = Number(value)
  if (!Number.isFinite(n)) return '—'
  return n.toLocaleString('en-US', { maximumFractionDigits: digits })
}

export function fmtSignedPct(value: unknown): string {
  if (value == null || value === '') return '—'
  const n = Number(value)
  if (!Number.isFinite(n)) return '—'
  return `${n > 0 ? '+' : ''}${n.toFixed(1)}%`
}

/** 年份列表 → 「2020–2025」/「2020」 */
export function yearRange(years?: Array<number | string> | null): string {
  const list = (years || [])
    .map((year) => Number(year))
    .filter((year) => Number.isFinite(year))
    .sort((a, b) => a - b)
  if (!list.length) return ''
  return list.length > 1 ? `${list[0]}–${list[list.length - 1]}` : String(list[0])
}

/** 文件路径 → 「Word」/「Excel」/「Markdown」/「文本」 */
export function docKind(sourceFile?: string | null): string {
  const ext = String(sourceFile || '').toLowerCase().split('.').pop() || ''
  if (ext === 'docx' || ext === 'doc') return 'Word'
  if (ext === 'xlsx' || ext === 'xls' || ext === 'xlsm' || ext === 'csv') return 'Excel'
  if (ext === 'md' || ext === 'markdown') return 'Markdown'
  if (ext === 'txt') return '文本'
  if (ext === 'pdf') return 'PDF'
  return ext ? ext.toUpperCase() : '文件'
}
