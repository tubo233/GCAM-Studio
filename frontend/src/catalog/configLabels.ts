/**
 * §6.3「全部运行设置」的中文名映射。
 *
 * 配置 XML 里的 Bools / Ints / Doubles / Strings / Files 都用英文键名；这里给常见键名配中文名，
 * 页面在有映射时显示「中文名 + 原始键名」，没有映射时只显示键名（不编造中文）。
 */

export const CONFIG_LABELS: Record<string, string> = {
  // 运行与停止
  'stop-period': '停止期',
  'stop-year': '停止年份（-1 = 跑完全部）',
  'restart': '从上次结果继续',
  'restart-period': '继续起始期',
  'BatchMode': '批量模式',
  'QuitFirstFailure': '首次求解失败即停止',
  'max-parallelism': '最大并行线程（-1 = 自动）',
  'parallel-grain-size': '并行粒度',
  'PrintPrices': '输出市场价格',
  'debugCheckPointOn': '调试检查点',
  'debug-files': '调试输出目录',
  'scenarioName': '情景名',
  'scenario-name': '情景名',

  // 校准与气候
  'CalibrationActive': '校准（基年数据对齐）',
  'climateOutputInterval': '气候输出间隔（年）',
  'climate-mode': '气候模型',
  'hector': '启用 Hector 气候模型',
  'temperature': '目标温升（°C）',
  'radiative-forcing': '辐射强迫目标',

  // 目标搜索与求解器
  'find-path': '政策目标搜索',
  'solver-config': '求解器配置',
  'solver-type': '求解器类型',
  'target-finder-type': '目标搜索算法',
  'policy-target-file': '政策目标文件',
  'policy-target-type': '目标类型',
  'policy-target-value': '目标值',
  'policy-target-market': '目标碳市场',

  // 文件与路径
  'xmldb-location': '结果数据库位置',
  'xmlInputFileName': '基准 XML 输入文件',
  'GHGInputFileName': '温室气体输入文件',
  'configurationFile': '主配置文件',
  'output-file': '输出文件',
  'dbFileName': '结果数据库文件名',

  // 碳税（其余 carbon-tax-* 见 configLabel 的前缀规则）
  'carbon-tax': '启用碳税',
  'CarbonTaxActive': '启用碳税',
}

/** `carbon-tax-*` 后缀的中文名 */
const CARBON_TAX_LABELS: Record<string, string> = {
  'name': '名称',
  'rate': '税率',
  'start-year': '起始年',
  'end-year': '结束年',
  'unit': '单位',
  'gas': '气体',
  'market': '市场',
  'tax-name': '市场名称',
  'linked-policy': '联动政策',
  'input-file': '政策文件',
  'value': '数值',
  'active': '启用',
}

/**
 * 键名 → 中文名。没有映射时返回空字符串，调用方只显示键名。
 */
export function configLabel(key: string): string {
  const raw = String(key ?? '').trim()
  if (!raw) return ''
  if (CONFIG_LABELS[raw]) return CONFIG_LABELS[raw]
  const lower = raw.toLowerCase()
  if (lower.startsWith('carbon-tax')) {
    const rest = raw.slice('carbon-tax'.length).replace(/^[-_]/, '').toLowerCase()
    const zh = CARBON_TAX_LABELS[rest]
    return zh ? `碳税：${zh}` : ''
  }
  if (lower.startsWith('ghg-policy')) {
    const rest = raw.slice('ghg-policy'.length).replace(/^[-_]/, '').toLowerCase()
    const zh = CARBON_TAX_LABELS[rest]
    return zh ? `温室气体政策：${zh}` : ''
  }
  return ''
}
