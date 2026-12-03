/**
 * gcamdata 源数据表的中文字典（2.2 模块面板用）。
 *
 * `gcamdataZh.json` 由脚本生成，键是相对 gcamdata `extdata` 的目录路径（与 `CatalogFile.path` 一致，
 * 例如 `gcam-china/Nuclear_incremental_fixed.csv`），值是 `{ t, u, m, y }`：
 * `t` 中文表名、`u` 短单位、`m` 所属 2.2 模块 id（空串表示不属于任何模块）、`y` 1 表示表里有年份列。
 *
 * 字典可能只有部分条目（早期只有几条），所以所有读取都必须容忍「查不到」。
 * 用动态 import 载入，字典单独成 chunk，不进入首屏包体。
 */

export type GcamdataZhEntry = {
  /** 中文表名 */
  t: string
  /** 短单位（EJ、Mt、无量纲…） */
  u: string
  /** 所属模块 id；空串表示该表不属于任何模块 */
  m: string
  /** 1 = 表里有年份列（能画折线图），0 = 没有 */
  y: number
}

/** 统一斜杠方向、去掉 `./` 与前导斜杠，让字典键与 `CatalogFile.path` 能对上 */
export function normalizeTablePath(path: string): string {
  return String(path ?? '')
    .replace(/\\/g, '/')
    .trim()
    .replace(/^\.\//, '')
    .replace(/^\/+/, '')
}

let dictPromise: Promise<Record<string, GcamdataZhEntry>> | null = null

/** 载入（并缓存）中文字典；失败时由调用方兜底为空对象 */
export function loadGcamdataZh(): Promise<Record<string, GcamdataZhEntry>> {
  if (!dictPromise) {
    dictPromise = import('./gcamdataZh.json').then((loaded: any) => {
      const raw = loaded?.default && typeof loaded.default === 'object' ? loaded.default : loaded
      const dict: Record<string, GcamdataZhEntry> = {}
      if (raw && typeof raw === 'object') {
        Object.keys(raw).forEach((key) => {
          const item = raw[key]
          if (!item || typeof item !== 'object') return
          const path = normalizeTablePath(key)
          if (!path) return
          dict[path] = {
            t: typeof item.t === 'string' ? item.t : '',
            u: typeof item.u === 'string' ? item.u : '',
            m: typeof item.m === 'string' ? item.m : '',
            y: Number(item.y) > 0 ? 1 : 0,
          }
        })
      }
      return dict
    })
  }
  return dictPromise
}

/**
 * 取一张表的中文条目；字典里没有这张表时返回 null（调用方回退到英文标题 / 文件名）。
 * 注意：条目存在但 `t` 为空也算「有条目」——模块归属仍以 `m` 为准，不再按关键词匹配。
 */
export function zhFor(
  dict: Record<string, GcamdataZhEntry> | null | undefined,
  path: string,
): GcamdataZhEntry | null {
  if (!dict) return null
  const key = normalizeTablePath(path)
  if (!key) return null
  return dict[key] || null
}
