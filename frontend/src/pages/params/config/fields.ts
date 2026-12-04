/**
 * 「这个文件里能改的参数」（§6.2 右栏）用到的字段中文名，
 * 以及每个字段该跳到 2.3 部门与技术（分类参数表）还是 2.1 模型参数。
 */

const FIELD_LABELS: Record<string, string> = {
  // 2.3 的五个参数类别
  'capital-overnight': '隔夜投资成本',
  'OM-fixed': '固定运维成本',
  'OM-var': '可变运维成本',
  'input-cost': '投入成本',
  'efficiency': '技术效率',
  'coefficient': '投入产出系数',
  'share-weight': '份额权重',
  'lifetime': '寿命',
  'income-elasticity': '收入弹性',
  'price-elasticity': '价格弹性',
  // 2.1 模型参数里的其他字段
  'totalPop': '人口',
  'GDP': 'GDP',
  'constraint': '排放或数量上限',
  'fixedTax': '固定碳价',
  'target-value': '全球目标值',
  'target-type': '目标类型',
  'tax-name': '目标碳市场',
  'share-of-sector-output': '部门产出占比',
  'first-tax-year': '首个碳税年',
}

/** 2.3 部门与技术页支持的参数类别 */
const SECTORS_FIELDS = new Set([
  'capital-overnight',
  'OM-fixed',
  'OM-var',
  'input-cost',
  'efficiency',
  'coefficient',
  'share-weight',
  'lifetime',
  'income-elasticity',
  'price-elasticity',
])

export function fieldLabel(field: string, fallback?: string): string {
  const key = String(field || '')
  return FIELD_LABELS[key] || String(fallback || key || '')
}

/** 该字段在哪个子页编辑：2.3 部门与技术，或 2.1 模型参数 */
export function fieldView(field: string): 'sectors' | 'quick' {
  return SECTORS_FIELDS.has(String(field || '')) ? 'sectors' : 'quick'
}
