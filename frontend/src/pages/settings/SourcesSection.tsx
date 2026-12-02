import React, { useState } from 'react'
import { apiPost } from '../../api'
import type { EnvDetect } from '../../types'
import PathBrowser from './PathBrowser'
import {
  Note,
  UNSUPPORTED_TEXT,
  errorText,
  isUnsupported,
  sourceLabel,
  type Drafts,
} from './shared'

interface Props {
  settings: any
  detect: EnvDetect | null
  detectUnsupported: boolean
  canEdit: boolean
  drafts: Drafts
  onDraft: (patch: Partial<Drafts>) => void
}

type ProbeState = {
  loading?: boolean
  sources?: { id: string; status?: string; latency_ms?: number | null; message?: string | null }[]
  error?: string
  unsupported?: boolean
}

const STRATEGIES = [
  { id: 'auto', label: '自动（官方优先）' },
  { id: 'official', label: '只用官方' },
  { id: 'mirror', label: '只用镜像' },
]

const COMPONENTS: { key: 'gcam' | 'java' | 'r'; name: string; official: string }[] = [
  { key: 'gcam', name: 'GCAM-China', official: 'GitHub Release' },
  { key: 'java', name: 'Java', official: 'Microsoft' },
  { key: 'r', name: 'R', official: 'CRAN' },
]

const BUILTIN_MIRRORS = [
  { id: 'tuna', label: '清华 TUNA' },
  { id: 'ustc', label: '中科大 USTC' },
]

export default function SourcesSection({ settings, detect, detectUnsupported, canEdit, drafts, onDraft }: Props) {
  const [probes, setProbes] = useState<Record<string, ProbeState>>({})
  const [picker, setPicker] = useState<{ initial: string; onSelect: (path: string) => void } | null>(null)

  const artifactOf = (component: string) =>
    (detect?.downloads ?? []).find((item) => item.component === component)

  const probe = async (component: string) => {
    const artifact = artifactOf(component)
    if (!artifact) return
    setProbes((prev) => ({ ...prev, [component]: { loading: true } }))
    try {
      const result = await apiPost<any>('/api/env/probe', { artifact_id: artifact.artifact_id })
      setProbes((prev) => ({
        ...prev,
        [component]: { loading: false, sources: Array.isArray(result?.sources) ? result.sources : [] },
      }))
    } catch (err) {
      setProbes((prev) => ({
        ...prev,
        [component]: {
          loading: false,
          unsupported: isUnsupported(err),
          error: isUnsupported(err) ? '' : errorText(err, '测速失败'),
        },
      }))
    }
  }

  const probeAll = () => {
    COMPONENTS.forEach((row) => {
      if (artifactOf(row.key)) void probe(row.key)
    })
  }

  const mirrorList = drafts.download_mirrors.r || []
  const toggleMirror = (id: string, checked: boolean) => {
    const next = checked ? [...mirrorList, id] : mirrorList.filter((item) => item !== id)
    onDraft({ download_mirrors: { ...drafts.download_mirrors, r: next } })
  }
  const moveMirror = (id: string, direction: -1 | 1) => {
    const index = mirrorList.indexOf(id)
    const target = index + direction
    if (index < 0 || target < 0 || target >= mirrorList.length) return
    const next = [...mirrorList]
    next[index] = mirrorList[target]
    next[target] = id
    onDraft({ download_mirrors: { ...drafts.download_mirrors, r: next } })
  }

  const setCustom = (component: 'gcam' | 'java' | 'r', value: string) => {
    onDraft({
      download_custom_urls: { ...drafts.download_custom_urls, [component]: value },
    })
  }

  const probeLines = (state?: ProbeState) => {
    if (!state) return null
    if (state.loading) return <span className="gs-set-help">测试中…</span>
    if (state.unsupported) return <span className="gs-set-help">{UNSUPPORTED_TEXT}</span>
    return (
      <>
        {state.error && <span className="gs-set-probe__line gs-set-probe__line--err">{state.error}</span>}
        {state.sources?.map((source) => {
          const status = String(source.status || '')
          const tone = status === 'ok' ? 'ok' : status === 'slow' ? 'warn' : 'err'
          const text =
            status === 'ok'
              ? `${source.latency_ms != null ? `${source.latency_ms} ms` : '可连接'}`
              : status === 'slow'
                ? `慢${source.latency_ms != null ? ` · ${source.latency_ms} ms` : ''}`
                : status === 'timeout'
                  ? `超时${source.message ? `：${source.message}` : ''}`
                  : `失败${source.message ? `：${source.message}` : ''}`
          return (
            <span key={source.id} className={`gs-set-probe__line gs-set-probe__line--${tone}`}>
              {`${sourceLabel(source.id) || '来源'} · ${text}`}
            </span>
          )
        })}
      </>
    )
  }

  const renderMirror = (component: 'gcam' | 'java' | 'r') => {
    const isR = component === 'r'
    return (
      <div className="gs-set-mirror-cell">
        {isR ? (
          <div className="gs-set-mirrors">
            {BUILTIN_MIRRORS.map((mirror) => {
              const checked = mirrorList.includes(mirror.id)
              const index = mirrorList.indexOf(mirror.id)
              return (
                <div key={mirror.id} className="gs-set-mirror-row">
                  <label className="gs-set-check-line gs-set-check-line--sm">
                    <input
                      type="checkbox"
                      checked={checked}
                      disabled={!canEdit}
                      onChange={(event) => toggleMirror(mirror.id, event.target.checked)}
                    />
                    {mirror.label}
                  </label>
                  {checked && (
                    <span className="gs-set-mirror-arrows">
                      <button
                        type="button"
                        className="gs-set-arrow"
                        aria-label="上移"
                        disabled={!canEdit || index <= 0}
                        onClick={() => moveMirror(mirror.id, -1)}
                      >
                        ↑
                      </button>
                      <button
                        type="button"
                        className="gs-set-arrow"
                        aria-label="下移"
                        disabled={!canEdit || index >= mirrorList.length - 1}
                        onClick={() => moveMirror(mirror.id, 1)}
                      >
                        ↓
                      </button>
                    </span>
                  )}
                </div>
              )
            })}
          </div>
        ) : (
          <span className="gs-set-table__muted">自定义</span>
        )}
        <div className="gs-set-mirror-custom">
          <input
            type="url"
            className="gs-set-field gs-set-field--sm gs-set-field--mono"
            placeholder="自定义地址（HTTPS）"
            value={drafts.download_custom_urls[component]}
            disabled={!canEdit}
            onChange={(event) => setCustom(component, event.target.value)}
          />
          <button
            type="button"
            className="gs-set-linkbtn"
            disabled={!artifactOf(component) || probes[component]?.loading}
            title={artifactOf(component) ? undefined : '当前没有可测速的安装包'}
            onClick={() => void probe(component)}
          >
            {probes[component]?.loading ? '测试中…' : '测速'}
          </button>
        </div>
      </div>
    )
  }

  return (
    <section id="sources" aria-labelledby="gs-set-sources-title" className="gs-card gs-card--lg gs-set-section">
      <div className="gs-set-section__head gs-set-section__head--stack">
        <h2 id="gs-set-sources-title" className="gs-set-section__title">下载源</h2>
        <p className="gs-set-section__desc">
          默认先连官方地址，失败或太慢时自动换镜像。不管从哪里下载，都会按官方校验值核对文件。
        </p>
      </div>

      <div className="gs-set-seg" role="radiogroup" aria-label="下载策略">
        {STRATEGIES.map((strategy) => {
          const on = drafts.download_strategy === strategy.id
          return (
            <button
              key={strategy.id}
              type="button"
              aria-pressed={on}
              disabled={!canEdit}
              className={`gs-set-seg__btn${on ? ' gs-set-seg__btn--on' : ''}`}
              onClick={() => onDraft({ download_strategy: strategy.id })}
            >
              {strategy.label}
            </button>
          )
        })}
      </div>

      <div className="gs-set-table">
        <div className="gs-set-table__head">
          <span>组件</span>
          <span>官方</span>
          <span>镜像</span>
          <span className="gs-set-table__right">连通</span>
        </div>
        {COMPONENTS.map((row) => {
          const state = probes[row.key]
          return (
            <div key={row.key} className="gs-set-table__row">
              <span className="gs-set-table__name">{row.name}</span>
              <span className="gs-set-table__src">{row.official}</span>
              {renderMirror(row.key)}
              <div className="gs-set-probe">
                {probeLines(state)}
              </div>
            </div>
          )
        })}
      </div>

      <div className="gs-set-download-row">
        <div className="gs-set-field-col gs-set-field-col--cache">
          <label className="gs-set-label">下载缓存目录</label>
          <div className="gs-set-inline">
            <input
              className="gs-set-field gs-set-field--mono"
              value={drafts.download_cache_dir}
              disabled={!canEdit}
              onChange={(event) => onDraft({ download_cache_dir: event.target.value })}
            />
            <button
              type="button"
              className="gs-set-btn gs-set-btn--lg"
              disabled={!canEdit}
              onClick={() =>
                setPicker({
                  initial: drafts.download_cache_dir,
                  onSelect: (path) => onDraft({ download_cache_dir: path }),
                })
              }
            >
              浏览
            </button>
          </div>
        </div>
        <div className="gs-set-field-col gs-set-field-col--proxy">
          <label className="gs-set-label">HTTP 代理（可选）</label>
          <input
            className="gs-set-field gs-set-field--mono"
            placeholder="http://127.0.0.1:7890"
            value={drafts.download_proxy}
            disabled={!canEdit}
            onChange={(event) => onDraft({ download_proxy: event.target.value })}
          />
          {settings?.download_proxy_has_credentials && <span className="gs-set-help">已保存账号密码</span>}
        </div>
        <button
          type="button"
          className="gs-set-btn gs-set-btn--lg"
          disabled={detectUnsupported || COMPONENTS.every((row) => !artifactOf(row.key))}
          onClick={probeAll}
        >
          测试连通性
        </button>
      </div>

      <span className="gs-set-help">镜像文件必须和官方文件的 SHA-256 完全一致才会安装。</span>

      {detectUnsupported && <Note tone="muted">{UNSUPPORTED_TEXT}</Note>}
      {!detectUnsupported && !detect && <Note tone="muted">正在读取安装包清单…</Note>}

      {picker && (
        <PathBrowser
          key={`cache:${picker.initial}`}
          mode="folder"
          title="选择下载缓存目录"
          initial={picker.initial}
          onCancel={() => setPicker(null)}
          onSelect={(path) => {
            picker.onSelect(path)
            setPicker(null)
          }}
        />
      )}
    </section>
  )
}
