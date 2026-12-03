/** 2.5 配置文件与关联页面的数据类型（§6）。 */

export type ConfigSetting = { name: string; value: string }

export type ConfigFileEntry = {
  name: string
  value: string
  write_output?: string
  append_scenario_name?: string
}

export type ConfigComponentEntry = { name: string; value: string }

/** `GET /api/profiles/{pid}/config` 的返回（只声明用到的字段） */
export type ConfigData = {
  files: ConfigFileEntry[]
  components: ConfigComponentEntry[]
  strings: ConfigSetting[]
  bools: ConfigSetting[]
  ints: ConfigSetting[]
  doubles: ConfigSetting[]
  revision?: string
  model_root?: string
  templates?: string[]
  [key: string]: unknown
}

/** B6 `GET /api/profiles/{pid}/config/components/detail` 的每一项 */
export type ComponentDetail = {
  index?: number
  name?: string
  file?: string
  group?: string
  exists?: boolean
  size?: number
  status?: string
  duplicate_of?: number[]
  commented?: boolean
  kind?: string
}

/** 组件列表的一行（由 config.components 或 B6 明细派生） */
export type CompRow = {
  /** 稳定标识，同时用作闪烁定位的 data-focus 后缀 */
  key: string
  /** 加载顺序（第几个加载，从 1 开始） */
  ordinal: number
  /** 在 config.components 中的下标；已注释 / 不在列表里时为 null */
  configIndex: number | null
  name: string
  file: string
  /** 分组 id，见 configGrouping.ts */
  group: string
  status: string
  /** null 表示后端没有告诉文件是否存在 */
  exists: boolean | null
  commented: boolean
  duplicates: number[]
  size?: number
  kind?: string
}

export type CompFilter = 'all' | 'changed' | 'added' | 'disabled' | 'issue'

/** §6.3 保存设置时回写给 `/config` 的五组标量 */
export type SettingsPatch = {
  files: ConfigFileEntry[]
  strings: ConfigSetting[]
  bools: ConfigSetting[]
  ints: ConfigSetting[]
  doubles: ConfigSetting[]
}
