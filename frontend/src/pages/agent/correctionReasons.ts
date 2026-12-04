/**
 * 校正预览里「未匹配」的原因（后端 B7 `rows[].reason` 代码）→ 表格里的短标签 + 悬停说明。
 * 没列到的新代码显示为「未匹配」，悬停显示代码本身，不猜含义。
 */
const REASONS: Record<string, { label: string; detail: string }> = {
  ambiguous_unit: {
    label: '单位冲突',
    detail: '结果里这一项同时出现了几种单位，无法确定该和哪一个对比。预览和智能体都保留模型原值，不替换。',
  },
  ambiguous_correction: {
    label: '校正行重复',
    detail: '校正集里有不止一行指向同一项（指标、地区、部门、年份、单位都相同），无法确定用哪一行。这几行都不会替换。',
  },
  ambiguous_match: {
    label: '结果中有多处对应',
    detail: '这次运行的结果里有不止一处与这一行对应，无法确定替换哪一处。',
  },
  multiple_results: {
    label: '多份结果都有',
    detail: '这次运行有不止一份已归档的查询结果包含这一项（例如同一查询跑过两次），无法确定替换哪一份。',
  },
  missing_data: { label: '模型值缺失', detail: '结果里有这一项，但没有数值。' },
  missing_unit: { label: '缺少单位', detail: '校正行或结果里没有写单位，无法确认两边可比。' },
  unit_mismatch: { label: '单位不同', detail: '结果里这一项用的是另一种单位；预览不做单位换算。' },
  unsupported_dimension: {
    label: '结果分得更细',
    detail: '结果按技术、燃料等更细的维度拆开，校正集描述不到这一层。',
  },
  region_level_mismatch: { label: '地区层级对不上', detail: '结果里这一项的地区层级（全国、省等）无法和这一行对应。' },
  sector_level_mismatch: { label: '部门层级对不上', detail: '结果里这一项的部门层级无法和这一行对应。' },
  region_mismatch: { label: '结果中无此地区', detail: '这个指标和年份的结果里找不到这一行的地区。' },
  sector_mismatch: { label: '结果中无此部门', detail: '这个指标和年份的结果里找不到这一行的部门。' },
  no_model_match: { label: '没有对应项', detail: '结果里找不到可以替换的对应项。' },
  metric_not_found: { label: '结果中无此指标', detail: '这次运行已归档的查询结果里没有这个指标。' },
  year_not_found: { label: '结果中无此年份', detail: '结果里有这个指标，但没有这一年。' },
  invalid_metric: { label: '指标无法识别', detail: '校正行的指标为空或无法识别。' },
  invalid_year: { label: '年份无效', detail: '校正行的年份为空或不是有效的模型年份。' },
  missing_correction_value: { label: '校正值缺失', detail: '校正行没有有效数值。' },
}

export function unmatchedReason(code?: string | null): { label: string; detail: string } | null {
  const key = String(code || '').trim()
  if (!key) return null
  return REASONS[key] || { label: '', detail: `未匹配原因：${key}` }
}

/** 汇总一组行的未匹配原因，按次数从多到少：「单位冲突 3、结果中无此指标 2」。 */
export function reasonBreakdown(rows: { matched?: boolean; reason?: string | null }[], limit = 4): string {
  const counts = new Map<string, number>()
  rows.forEach((row) => {
    if (row.matched) return
    const info = unmatchedReason(row.reason)
    const label = info?.label || '其他'
    counts.set(label, (counts.get(label) || 0) + 1)
  })
  const sorted = Array.from(counts.entries()).sort((a, b) => b[1] - a[1])
  const shown = sorted.slice(0, limit).map(([label, n]) => `${label} ${n.toLocaleString('en-US')}`)
  return shown.join('、') + (sorted.length > limit ? ' 等' : '')
}
