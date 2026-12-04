/**
 * 2.2「模型全景」的静态数据：12 个功能模块、技术清单、数据目录映射与规模指标默认值。
 * 依据 GCAM-China v8（基于 GCAM v8.2 框架）的模型参考卡整理。
 * 后端 `GET /api/model/overview`（B3）可用时，计数与规模数字以接口返回为准；这里只作兜底与文案来源。
 */

export type AtlasIconName =
  | 'TeamOutlined'
  | 'GoldOutlined'
  | 'ThunderboltOutlined'
  | 'ToolOutlined'
  | 'HomeOutlined'
  | 'CarOutlined'
  | 'ExperimentOutlined'
  | 'EnvironmentOutlined'
  | 'CloudOutlined'
  | 'FireOutlined'
  | 'GlobalOutlined'
  | 'SafetyCertificateOutlined'

/** 模块详情卡右上角「去编辑」链接落到的子页：2.3 / 2.4 / 2.5 */
export type AtlasEditView = 'sectors' | 'policy' | 'config'

export type AtlasModule = {
  id: string
  name: string
  /** 分辨率标签：省级 / 电网级 / 全国 / 流域 / 全球 */
  resolution: string
  desc: string
  keywords: string[]
  /** 卡片上「+N」提示片里的 N：关键词表之外的同类技术数（画板给的固定值，缺省时按关键词表长度算） */
  more?: number
  icon: AtlasIconName
  editView: AtlasEditView
  /** catalog 文件的所属模块（与 `CatalogFile.module` 对应），为空表示该模块不来自 gcamdata CSV */
  fileModules: string[]
  /** 路径关键词匹配（小写子串），同时用于匹配配置里的情景组件文件 */
  patterns: string[]
}

/** 一次能源资源领域的关键词（2.1 的 CSV 领域筛选与 resources 模块共用） */
const ENERGY_PATTERNS = [
  'resource', 'supply', 'price', 'trade', 'refin', 'liquids', 'gas', 'coal', 'oil', 'uranium', 'hydro', 'wind', 'solar', 'geo', 'bio',
]

export const ATLAS_MODULES: AtlasModule[] = [
  {
    id: 'socio',
    name: '社会经济',
    resolution: '省级',
    desc: '人口、GDP、城镇化与收入路径（SSP1–5），驱动全部需求',
    keywords: ['SSP1–5', '人口', 'GDP', '城镇化', '劳动生产率', '收入弹性'],
    more: 0,
    icon: 'TeamOutlined',
    editView: 'sectors',
    fileModules: ['socioeconomics'],
    // 'socio' 也出现在目录名里，因此不会漏掉 catalog 文件；它让配置里 socioeconomics_*.xml 组件能对上
    patterns: ['socio', 'population', 'gdp', 'ssp'],
  },
  {
    id: 'resources',
    name: '一次能源资源',
    resolution: '省级 / 全国',
    desc: '煤油气铀的储量与成本曲线；省级风、光、水与碳封存潜力',
    keywords: ['煤炭', '石油', '天然气', '铀', '风能曲线', '光伏曲线'],
    more: 2,
    icon: 'GoldOutlined',
    editView: 'sectors',
    fileModules: ['energy'],
    patterns: ENERGY_PATTERNS,
  },
  {
    id: 'electricity',
    name: '电力',
    resolution: '省级 + 6 电网',
    desc: '20 余种发电技术、煤电按建设年代分批退役、负荷分段、电网内省间贸易',
    keywords: ['煤电 vintage', 'CCS', '核电二 / 三代', '陆上 / 海上风电', '集中 / 分布式光伏', '光热'],
    more: 2,
    icon: 'ThunderboltOutlined',
    editView: 'sectors',
    fileModules: ['gcam-china', 'energy'],
    patterns: ['elec', 'load', 'grid', 'nuclear', 'vintage', 'A23.elec'],
  },
  {
    id: 'industry',
    name: '工业',
    resolution: '省级',
    desc: '钢铁、水泥、化工、铝、造纸、食品加工、化肥与其他工业的产量、工艺与燃料',
    keywords: ['钢铁 BF / EAF / DRI', '氢基 DRI', '水泥', '化工', '铝', '造纸'],
    more: 2,
    icon: 'ToolOutlined',
    editView: 'sectors',
    fileModules: ['gcam-china', 'energy'],
    patterns: ['industry', 'cement', 'steel', 'chemical', 'aluminum', 'paper', 'food_processing', 'Fert', 'A323'],
  },
  {
    id: 'buildings',
    name: '建筑',
    resolution: '省级',
    desc: '城镇 / 农村住宅与商业建筑的面积、采暖制冷度日和五类终端服务',
    keywords: ['住宅', '商业', '采暖', '制冷', '热水炊事', '照明'],
    more: 2,
    icon: 'HomeOutlined',
    editView: 'sectors',
    fileModules: ['gcam-china', 'energy'],
    patterns: ['A44', 'building', 'floorspace', 'HDDCDD', 'L245'],
  },
  {
    id: 'transport',
    name: '交通',
    resolution: '省级',
    desc: '客运与货运的方式、车型与燃料，含出行时间价值与方式份额',
    keywords: ['轻型车', '大巴', '高铁', '航空', '重型卡车', '电动 / 氢燃料车'],
    more: 2,
    icon: 'CarOutlined',
    editView: 'sectors',
    fileModules: ['gcam-china', 'energy'],
    patterns: ['transport', 'trn', 'A54', 'UCD'],
  },
  {
    id: 'hydrogen_fuels',
    name: '氢能与燃料转换',
    resolution: '全国',
    desc: '制氢、炼油、煤 / 气 / 生物质制液、燃气加工与区域供热',
    keywords: ['煤制氢', '天然气制氢', '电解水', '炼油', '煤制油', '生物燃料'],
    more: 2,
    icon: 'ExperimentOutlined',
    editView: 'sectors',
    fileModules: ['energy', 'gcam-china'],
    patterns: ['hydrogen', 'h2', 'refin', 'liquids', 'gas_processing', 'district', 'heat'],
  },
  {
    id: 'aglu',
    name: '农业与土地利用',
    resolution: '流域 × 区域',
    desc: '作物、畜牧、林业与能源作物，灌溉与管理水平，土地竞争与碳汇',
    keywords: ['小麦', '水稻', '畜牧', '林地', '能源作物', '灌溉'],
    more: 3,
    icon: 'EnvironmentOutlined',
    editView: 'sectors',
    fileModules: ['aglu'],
    patterns: ['aglu', 'land', 'crop', 'forest'],
  },
  {
    id: 'water',
    name: '水资源',
    resolution: '22 流域',
    desc: '地表水、地下水、海水淡化，农业 / 工业 / 市政 / 电力冷却用水',
    keywords: ['流域供水', '地下水', '淡化', '灌溉需水', '电厂冷却', '市政用水'],
    more: 0,
    icon: 'CloudOutlined',
    editView: 'sectors',
    fileModules: ['water'],
    patterns: ['water'],
  },
  {
    id: 'emissions',
    name: '排放',
    resolution: '省级',
    desc: 'CO₂ 与 CH₄、N₂O 等非 CO₂ 温室气体，排放因子与边际减排成本曲线',
    keywords: ['化石 CO₂', '工业过程', '土地 CO₂', 'CH₄', 'N₂O', 'MAC 曲线'],
    more: 1,
    icon: 'FireOutlined',
    editView: 'sectors',
    fileModules: ['emissions'],
    patterns: ['emission', 'ghg', 'co2'],
  },
  {
    id: 'climate',
    name: '气候',
    resolution: '全球',
    desc: 'Hector 简化气候模型：浓度、辐射强迫、温升',
    keywords: ['Hector', '辐射强迫', '温升', '强迫目标'],
    more: 0,
    icon: 'GlobalOutlined',
    editView: 'config',
    fileModules: [],
    patterns: ['hector', 'climate', 'forcing'],
  },
  {
    id: 'policy',
    name: '政策与市场',
    resolution: '省级 / 全国 / 全球',
    desc: '碳税、总量控制、净零、目标搜索、省级碳市场与联动、补贴与配额',
    keywords: ['碳税', '总量上限', '2060 净零', '目标搜索', 'UCT / FFICT', '省级碳市场'],
    more: 2,
    icon: 'SafetyCertificateOutlined',
    editView: 'policy',
    fileModules: [],
    patterns: ['policy', 'carbon_tax', 'tax', 'cap', 'uct', 'ffict', 'linked', 'target'],
  },
]

/** 2.1 底层源数据 CSV 的领域筛选：与 12 个模块共用同一套目录 / 关键词规则。 */
export const CSV_DOMAINS: { id: string; label: string; modules: string[]; patterns: string[] }[] = [
  { id: 'all', label: '全部领域', modules: [], patterns: [] },
  { id: 'gcam-china', label: '中国省级', modules: ['gcam-china'], patterns: [] },
  { id: 'socio', label: '社会经济', modules: ['socioeconomics'], patterns: [] },
  { id: 'energy', label: '能源资源', modules: ['energy'], patterns: ENERGY_PATTERNS },
  {
    id: 'electricity',
    label: '电力',
    modules: ['gcam-china', 'energy'],
    patterns: ['elec', 'load', 'grid', 'nuclear', 'vintage', 'A23.elec'],
  },
  {
    id: 'industry',
    label: '工业',
    modules: ['gcam-china', 'energy'],
    patterns: ['industry', 'cement', 'steel', 'chemical', 'aluminum', 'paper', 'food_processing', 'Fert', 'A323'],
  },
  {
    id: 'buildings',
    label: '建筑',
    modules: ['gcam-china', 'energy'],
    patterns: ['A44', 'building', 'floorspace', 'HDDCDD', 'L245'],
  },
  {
    id: 'transport',
    label: '交通',
    modules: ['gcam-china', 'energy'],
    patterns: ['transport', 'trn', 'A54', 'UCD'],
  },
  { id: 'aglu', label: '农业与土地', modules: ['aglu'], patterns: [] },
  { id: 'water', label: '水资源', modules: ['water'], patterns: [] },
  { id: 'emissions', label: '排放', modules: ['emissions'], patterns: [] },
]

/**
 * 模块匹配：catalog 文件按「所属模块 + 关键词」判断；
 * 配置里的情景组件没有 catalog 模块名，只按关键词判断。
 */
export function moduleMatches(mod: AtlasModule, path: string, fileModule?: string): boolean {
  if (fileModule !== undefined) {
    if (!mod.fileModules.includes(fileModule)) return false
    if (!mod.patterns.length) return true
  } else if (!mod.patterns.length) {
    return false
  }
  const haystack = path.toLowerCase()
  return mod.patterns.some((p) => haystack.includes(p.toLowerCase()))
}

export function findModule(id: string): AtlasModule | undefined {
  return ATLAS_MODULES.find((m) => m.id === id)
}

// ---------------------------------------------------------------- 3.4 技术清单

export type TechGroup = { id: string; name: string; module: string; items: string[] }

/** 依据 GCAM-China v8 模型参考卡整理的技术清单，按部门分组。 */
export const TECH_GROUPS: TechGroup[] = [
  {
    id: 'power',
    name: '发电',
    module: 'electricity',
    items: [
      '常规煤电', 'IGCC 煤电', '煤电 + CCS', 'IGCC + CCS', '联合循环气电', '蒸汽轮机气电', '燃气轮机', '气电 + CCS',
      '油电联合循环', '油电蒸汽 / 燃机', '油电 + CCS', '生物质常规', '生物质 IGCC', '生物质 + CCS', '地热',
      '核电二代', '核电三代', '集中式光伏', '分布式光伏', '光热', '陆上风电', '海上风电', '水电',
    ],
  },
  {
    id: 'hydrogen',
    name: '制氢',
    module: 'hydrogen_fuels',
    items: [
      '煤制氢', '煤制氢 + CCS', '天然气制氢', '天然气制氢 + CCS', '生物质制氢', '生物质制氢 + CCS',
      '核能制氢', '电解水制氢', '风电制氢', '光伏制氢',
    ],
  },
  {
    id: 'liquids',
    name: '液体燃料',
    module: 'hydrogen_fuels',
    items: ['原油炼制', '煤制油', '煤制油 + CCS', '气制油', '生物液体燃料', '生物液体燃料 + CCS'],
  },
  {
    id: 'gas',
    name: '燃气',
    module: 'hydrogen_fuels',
    items: ['天然气', '煤制气', '油制气', '生物质制气'],
  },
  {
    id: 'passenger',
    name: '客运',
    module: 'transport',
    items: [
      '轻型车（燃油 / 混动 / 纯电 / 氢燃料 / LPG·CNG）', '大巴', 'CNG 大巴', '铁路（燃油 / 电力）',
      '高铁', '航空', '三轮车（柴油 / 电动）',
    ],
  },
  {
    id: 'freight',
    name: '货运',
    module: 'transport',
    items: ['轻型卡车', '中型卡车', '重型卡车（燃油 / LPG·CNG）', '铁路（煤 / 燃油 / 电力）', '船舶'],
  },
  {
    id: 'industry',
    name: '工业',
    module: 'industry',
    items: [
      '高炉转炉', '电炉', 'DRI 电炉', '氢基 DRI', '高炉 + CCS', '水泥熟料', '水泥 + CCS',
      '化工原料与能源', '铝冶炼', '造纸', '食品加工', '化肥（煤 / 气 / 氢）', '热电联产',
    ],
  },
  {
    id: 'residential',
    name: '住宅建筑',
    module: 'buildings',
    items: [
      '采暖（电炉、燃气、高效燃气、燃油、高效燃油、生物质炉、燃煤炉、集中供热）',
      '制冷（标准 / 高效）',
      '热水炊事（燃气、高效燃气、电阻、高效电阻、燃油、燃煤、生物质）',
      '照明',
      '电器',
    ],
  },
  {
    id: 'commercial',
    name: '商业建筑',
    module: 'buildings',
    items: [
      '采暖（电炉、热泵、燃气、高效燃气、燃油、生物质、燃煤、集中供热）',
      '制冷（标准 / 高效 / 燃气）',
      '热水炊事',
      '照明',
      '电器',
    ],
  },
  {
    id: 'land',
    name: '土地类型',
    module: 'aglu',
    items: [
      '耕地（灌溉 / 雨养，高 / 低管理水平）', '粮食作物', '饲料作物', '能源作物', '人工林',
      '天然林', '草场', '灌丛', '建设用地',
    ],
  },
  {
    id: 'agriculture',
    name: '农产品',
    module: 'aglu',
    items: [
      '小麦', '水稻', '其他谷物', '油料', '糖料作物', '反刍肉', '非反刍肉与蛋', '奶制品',
      '工业原木', '薪柴', '农林残余物',
    ],
  },
  {
    id: 'ghg',
    name: '温室气体',
    module: 'emissions',
    items: [
      '化石 CO₂', '水泥 CO₂', '土地 CO₂', '能源 CH₄', '土地 CH₄', '其他 CH₄',
      '能源 N₂O', '土地 N₂O', '其他 N₂O',
    ],
  },
  {
    id: 'negative',
    name: '负排放与碳移除',
    module: 'emissions',
    items: ['生物质 + CCS', '造林', '再造林'],
  },
]

export const TECH_TOTAL = TECH_GROUPS.reduce((n, g) => n + g.items.length, 0)

/** 某个功能模块包含的技术数（技术清单里归属它的分组条目合计） */
export function techCount(moduleId: string): number {
  return TECH_GROUPS.filter((g) => g.module === moduleId).reduce((n, g) => n + g.items.length, 0)
}

export function techGroupsFor(moduleId: string): TechGroup[] {
  return TECH_GROUPS.filter((g) => g.module === moduleId)
}

// ---------------------------------------------------------------- 3.5 数据目录

/** 数据目录 → 功能模块（点击条形图打开对应模块详情）。 */
export const CATALOG_DIRECTORIES: { id: string; label: string; module: string }[] = [
  { id: 'gcam-china', label: '中国省级', module: 'socio' },
  { id: 'energy', label: '能源供应与转换', module: 'resources' },
  { id: 'aglu', label: '农业与土地利用', module: 'aglu' },
  { id: 'emissions', label: '排放', module: 'emissions' },
  { id: 'water', label: '水资源', module: 'water' },
  { id: 'socioeconomics', label: '社会经济', module: 'socio' },
  { id: 'common', label: '通用映射', module: 'socio' },
]

/** 中国模型不使用的目录（只在图下方用灰字说明，不画条形） */
export const CATALOG_EXCLUDED: { id: string; label: string; files: number }[] = [
  { id: 'gcam-usa', label: '美国模块', files: 201 },
  { id: 'tests', label: '测试数据', files: 2 },
]

// ---------------------------------------------------------------- 3.1 规模默认值

/** 后端 `/api/model/overview`（B3）不可用时的兜底数字（GCAM-China v8）。 */
export const SCALE_DEFAULTS = {
  provinces: 31,
  globalRegions: 32,
  grids: 6,
  basins: 22,
  /**
   * 模型期：1975、1990、2005、2010、2015、2021 六个历史校准期 + 2025–2100 每 5 年 16 期，共 22 期
   * （与 B3 的 time.period_years 一致；接口给 period_years 时以它为准）
   */
  periods: 22,
  calibPeriods: 6,
  calibYear: 2021,
  finalYear: 2100,
  components: 125,
  xmlFiles: 304,
  xmlBytes: 12_900_000_000,
  /** 与 B3-polish 的 overview 一致：不含 gcam-usa、tests，只计 CSV */
  sourceFiles: 920,
  sourceRows: 21_200_831,
}
