import React from 'react'

export const UNSUPPORTED_TEXT = '当前后端版本还不支持此功能'

export type NoteTone = 'ok' | 'warn' | 'err' | 'muted' | 'run' | 'plain'
export type InlineNoteState = { text: string; tone: NoteTone } | null

export function errorText(err: any, fallback: string): string {
  const detail = err?.response?.data?.detail
  return typeof detail === 'string' && detail.trim() ? detail : fallback
}

export function errorCode(err: any): string {
  return String(err?.response?.data?.code ?? '')
}

export function isBusy(err: any): boolean {
  return err?.response?.status === 409 && errorCode(err) === 'busy'
}

/** 后端未交付的新接口（404 / 网络错误）都按“不支持”降级。 */
export function isUnsupported(err: any): boolean {
  const status = err?.response?.status
  if (status === 404 || status === 405 || status === 501) return true
  return !err?.response
}

export function samePath(a?: string | null, b?: string | null): boolean {
  const norm = (value?: string | null) =>
    String(value ?? '')
      .trim()
      .replace(/\//g, '\\')
      .replace(/\\+$/, '')
      .toLowerCase()
  const left = norm(a)
  return left !== '' && left === norm(b)
}

const SOURCE_LABELS: Record<string, string> = {
  java_home: 'JAVA_HOME',
  path: 'PATH',
  registry: '注册表',
  common_dirs: '常用目录',
  common_dir: '常用目录',
  common: '常用目录',
  settings: '当前设置',
  config: '当前设置',
  official: '官方',
  tuna: '清华 TUNA',
  ustc: '中科大 USTC',
  custom: '自定义',
}

export function sourceLabel(id?: string | null): string {
  const key = String(id ?? '').trim()
  if (!key) return ''
  return SOURCE_LABELS[key.toLowerCase()] || key
}

const PHASE_LABELS: Record<string, string> = {
  preparing: '准备中',
  downloading: '下载中',
  verifying: '校验 SHA-256',
  extracting: '解压中',
  installing: '安装中',
  restoring_packages: '补装依赖包',
  activating: '切换中',
  done: '完成',
}

export function phaseLabel(phase?: string | null): string {
  const key = String(phase ?? '')
  return PHASE_LABELS[key] || key
}

export function fmtSpeed(bps?: number | null): string {
  if (bps == null || !Number.isFinite(bps)) return ''
  if (bps < 1024) return `${Math.round(bps)} B/s`
  const units = ['KB/s', 'MB/s', 'GB/s']
  let value = bps
  let unit = 'B/s'
  for (const next of units) {
    value /= 1024
    unit = next
    if (value < 1024) break
  }
  return `${value.toFixed(1)} ${unit}`
}

export function Status({
  tone = 'muted',
  title,
  children,
}: {
  tone?: NoteTone
  title?: string
  children: React.ReactNode
}) {
  return (
    <span className={`gs-set-status gs-set-status--${tone}`} title={title}>
      <span className="gs-set-status__dot" />
      {children}
    </span>
  )
}

export function Note({
  tone = 'muted',
  children,
  className = '',
}: {
  tone?: NoteTone
  children: React.ReactNode
  className?: string
}) {
  return <div className={`gs-set-note gs-set-note--${tone}${className ? ` ${className}` : ''}`}>{children}</div>
}

export function CheckMark({ state }: { state: 'ok' | 'err' | 'muted' }) {
  if (state === 'ok') {
    return (
      <svg className="gs-set-check__icon" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M20 6 9 17l-5-5" />
      </svg>
    )
  }
  if (state === 'err') {
    return (
      <svg className="gs-set-check__icon" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M18 6 6 18" />
        <path d="m6 6 12 12" />
      </svg>
    )
  }
  return (
    <svg className="gs-set-check__icon" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <circle cx="12" cy="12" r="4" />
    </svg>
  )
}

/* ---------- 设置草稿：只有改过的字段才进入 PUT 请求 ---------- */

export interface Drafts {
  max_builds: number | undefined
  max_runs_kept: number | undefined
  llm_base_url: string
  llm_model: string
  llm_temperature: number | undefined
  llm_max_tool_rounds: number | undefined
  llm_max_rows: number | undefined
  download_strategy: string
  download_mirrors: { java: string[]; r: string[]; gcam: string[] }
  download_custom_urls: { java: string; r: string; gcam: string }
  download_cache_dir: string
  download_proxy: string
}

const asNumber = (value: unknown): number | undefined =>
  typeof value === 'number' && Number.isFinite(value) ? value : undefined

const asString = (value: unknown): string => (typeof value === 'string' ? value : '')

const asList = (value: unknown): string[] =>
  Array.isArray(value) ? value.map((item) => String(item)).filter(Boolean) : []

export function draftsFromSettings(settings: any): Drafts {
  const s = settings || {}
  return {
    max_builds: asNumber(s.max_builds),
    max_runs_kept: asNumber(s.max_runs_kept),
    llm_base_url: asString(s.llm_base_url),
    llm_model: asString(s.llm_model),
    llm_temperature: asNumber(s.llm_temperature),
    llm_max_tool_rounds: asNumber(s.llm_max_tool_rounds),
    llm_max_rows: asNumber(s.llm_max_rows),
    download_strategy: asString(s.download_strategy) || 'auto',
    download_mirrors: {
      java: asList(s.download_mirrors?.java),
      r: asList(s.download_mirrors?.r),
      gcam: asList(s.download_mirrors?.gcam),
    },
    download_custom_urls: {
      java: asString(s.download_custom_urls?.java),
      r: asString(s.download_custom_urls?.r),
      gcam: asString(s.download_custom_urls?.gcam),
    },
    download_cache_dir: asString(s.download_cache_dir),
    download_proxy: asString(s.download_proxy),
  }
}

const sameList = (a: string[], b: string[]) => a.length === b.length && a.every((item, i) => item === b[i])

export function buildSettingsPatch(drafts: Drafts, settings: any): Record<string, any> {
  if (!settings) return {}
  const patch: Record<string, any> = {}

  if (drafts.max_builds !== undefined && drafts.max_builds !== settings.max_builds) {
    patch.max_builds = drafts.max_builds
  }
  if (drafts.max_runs_kept !== undefined && drafts.max_runs_kept !== settings.max_runs_kept) {
    patch.max_runs_kept = drafts.max_runs_kept
  }

  const baseUrl = asString(settings.llm_base_url)
  if (drafts.llm_base_url.trim() !== baseUrl.trim()) patch.llm_base_url = drafts.llm_base_url.trim()
  const model = asString(settings.llm_model)
  if (drafts.llm_model.trim() !== model.trim()) patch.llm_model = drafts.llm_model.trim()

  const numbers: { key: 'llm_temperature' | 'llm_max_tool_rounds' | 'llm_max_rows'; saved: unknown }[] = [
    { key: 'llm_temperature', saved: settings.llm_temperature },
    { key: 'llm_max_tool_rounds', saved: settings.llm_max_tool_rounds },
    { key: 'llm_max_rows', saved: settings.llm_max_rows },
  ]
  numbers.forEach(({ key, saved }) => {
    const value = drafts[key]
    if (value !== undefined && value !== saved) patch[key] = value
  })

  const strategy = asString(settings.download_strategy) || 'auto'
  if (drafts.download_strategy !== strategy) patch.download_strategy = drafts.download_strategy

  const savedMirrors = {
    java: asList(settings.download_mirrors?.java),
    r: asList(settings.download_mirrors?.r),
    gcam: asList(settings.download_mirrors?.gcam),
  }
  if (
    !sameList(drafts.download_mirrors.java, savedMirrors.java) ||
    !sameList(drafts.download_mirrors.r, savedMirrors.r) ||
    !sameList(drafts.download_mirrors.gcam, savedMirrors.gcam)
  ) {
    patch.download_mirrors = {
      java: drafts.download_mirrors.java,
      r: drafts.download_mirrors.r,
      gcam: drafts.download_mirrors.gcam,
    }
  }

  const savedCustom = {
    java: asString(settings.download_custom_urls?.java),
    r: asString(settings.download_custom_urls?.r),
    gcam: asString(settings.download_custom_urls?.gcam),
  }
  if (
    drafts.download_custom_urls.java.trim() !== savedCustom.java.trim() ||
    drafts.download_custom_urls.r.trim() !== savedCustom.r.trim() ||
    drafts.download_custom_urls.gcam.trim() !== savedCustom.gcam.trim()
  ) {
    patch.download_custom_urls = {
      java: drafts.download_custom_urls.java.trim() || null,
      r: drafts.download_custom_urls.r.trim() || null,
      gcam: drafts.download_custom_urls.gcam.trim() || null,
    }
  }

  const savedCache = asString(settings.download_cache_dir)
  if (drafts.download_cache_dir.trim() !== savedCache.trim()) {
    patch.download_cache_dir = drafts.download_cache_dir.trim() || null
  }

  // 后端返回的是脱敏代理串；没改就原样保留，清空时显式传 null。
  const savedProxy = asString(settings.download_proxy)
  if (drafts.download_proxy !== savedProxy) {
    patch.download_proxy = drafts.download_proxy.trim() || null
  }

  return patch
}

export function llmSettingsPatch(drafts: Drafts, settings: any): Record<string, any> {
  const patch = buildSettingsPatch(drafts, settings)
  const keys = ['llm_base_url', 'llm_model', 'llm_temperature', 'llm_max_tool_rounds', 'llm_max_rows']
  const out: Record<string, any> = {}
  keys.forEach((key) => {
    if (patch[key] !== undefined) out[key] = patch[key]
  })
  return out
}
