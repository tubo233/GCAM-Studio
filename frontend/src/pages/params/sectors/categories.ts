/** §4 的参数类别切换：每个类别对应 parameter-rows / parameter-sources 的 fields 参数。 */
export type ParamCategory = { key: string; label: string; fields: string[] }

export const PARAM_CATEGORIES: ParamCategory[] = [
  { key: 'cost', label: '成本', fields: ['capital-overnight', 'OM-fixed', 'OM-var', 'input-cost'] },
  { key: 'efficiency', label: '效率', fields: ['efficiency', 'coefficient'] },
  { key: 'share', label: '份额权重', fields: ['share-weight'] },
  { key: 'lifetime', label: '寿命', fields: ['lifetime'] },
  { key: 'elasticity', label: '弹性', fields: ['income-elasticity', 'price-elasticity'] },
]

/** 字段中文名兜底（后端没有给 label、或后端 label 就是标签名时用）。 */
const FIELD_LABELS: Record<string, string> = {
  'capital-overnight': '隔夜投资成本',
  'OM-fixed': '固定运维成本',
  'OM-var': '可变运维成本',
  'input-cost': '投入成本',
  efficiency: '技术效率',
  coefficient: '转换系数',
  'share-weight': '份额权重',
  lifetime: '寿命',
  'income-elasticity': '收入弹性',
  'price-elasticity': '价格弹性',
}

/** 行的字段中文名：优先用后端给的 label，缺失或等于标签名时用本地映射。 */
export function fieldLabel(field?: string | null, label?: string | null, fallback = '参数值'): string {
  const key = String(field || '')
  if (label && label !== key) return String(label)
  return FIELD_LABELS[key] || key || fallback
}

export const CATEGORY_FIELDS = PARAM_CATEGORIES.flatMap((c) => c.fields)
