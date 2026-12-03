import React, { useEffect, useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { apiGet } from '../../../api'
import { fileNameOf, sourceKeyOf } from './configGrouping'
import { fieldLabel, fieldView } from './fields'
import type { CompRow } from './types'

type LineageInput = { path?: string; in_catalog?: boolean }
type LineageData = { xml?: string; chunk?: string; inputs?: LineageInput[]; available?: boolean; reason?: string }
type LineageState = { state: 'idle' | 'loading' | 'ok' | 'unavailable'; data?: LineageData; reason?: string }

type FieldChip = { field: string; label: string }
type MarketChip = { name: string; kind?: string }

type ChainNode = {
  kind: string
  name: string
  badge: string
  tone: 'muted' | 'accent' | 'warn'
  to?: string
  subs?: { label: string; to: string }[]
  subTotal?: number
}

const CSV_LINK = (path: string) => `/parameters?view=quick&tab=csv&file=${encodeURIComponent(path)}`
const XML_LINK = (path: string) => `/parameters?view=quick&tab=raw-xml&file=${encodeURIComponent(path)}`

/** 政策类组件：文件在 policy 目录、名字像政策，或 B6 标了 kind=policy */
function isPolicyComponent(row: CompRow): boolean {
  if (row.group === 'policy') return true
  if (String(row.kind || '') === 'policy') return true
  return /policy|carbon_tax|_tax|cap_|linked_ghg|uct|ffict|renewable/i.test(`${row.file} ${row.name}`)
}

export default function LineagePanel({
  pid,
  row,
  configFile,
  busy,
  onOpenXml,
  onReplace,
  onDisable,
  onEnable,
}: {
  pid: string
  row: CompRow | null
  configFile: string
  busy: boolean
  onOpenXml: (row: CompRow) => void
  onReplace: (row: CompRow) => void
  onDisable: (row: CompRow) => void
  onEnable: (row: CompRow) => void
}) {
  const nav = useNavigate()
  const [lineage, setLineage] = useState<LineageState>({ state: 'idle' })
  const [fields, setFields] = useState<FieldChip[]>([])
  const [fieldsFailed, setFieldsFailed] = useState(false)
  const [markets, setMarkets] = useState<MarketChip[] | null>(null)

  const xmlName = row ? fileNameOf(row.file) : ''
  const sourceKey = row ? sourceKeyOf(row.file) : ''
  const policyLike = !!row && isPolicyComponent(row)

  // 数据链路（B6）：后端没有这个接口时只画后三个节点
  useEffect(() => {
    if (!pid || !xmlName) {
      setLineage({ state: 'idle' })
      return
    }
    let live = true
    setLineage({ state: 'loading' })
    apiGet<LineageData>('/api/model/lineage', { xml: xmlName })
      .then((data) => {
        if (!live) return
        if (data && data.available !== false) setLineage({ state: 'ok', data })
        else setLineage({ state: 'unavailable', reason: String(data?.reason || '') })
      })
      .catch(() => {
        if (live) setLineage({ state: 'unavailable', reason: '' })
      })
    return () => {
      live = false
    }
  }, [pid, xmlName])

  // 「这个文件里能改的参数」：用参数行接口取该文件里出现的字段
  useEffect(() => {
    if (!pid || !sourceKey) {
      setFields([])
      setFieldsFailed(false)
      return
    }
    let live = true
    setFieldsFailed(false)
    apiGet<any>(`/api/profiles/${pid}/parameter-rows`, { source: sourceKey, limit: 120 })
      .then((res) => {
        if (!live) return
        const seen: FieldChip[] = []
        const rows: any[] = Array.isArray(res?.rows) ? res.rows : []
        for (const item of rows) {
          const field = String(item?.field || '')
          if (!field || seen.some((entry) => entry.field === field)) continue
          seen.push({ field, label: fieldLabel(field, item?.label) })
          if (seen.length >= 8) break
        }
        setFields(seen)
      })
      .catch(() => {
        if (!live) return
        setFields([])
        setFieldsFailed(true)
      })
    return () => {
      live = false
    }
  }, [pid, sourceKey])

  // 政策类组件的「声明的市场」（B5；没上线时不显示）
  useEffect(() => {
    if (!pid || !policyLike || !row) {
      setMarkets(null)
      return
    }
    let live = true
    const compName = row.name
    const compFile = fileNameOf(row.file)
    apiGet<any>(`/api/profiles/${pid}/policies`)
      .then((res) => {
        if (!live) return
        const items: any[] = Array.isArray(res?.items) ? res.items : []
        const hit = items.find(
          (item) =>
            String(item?.component || '') === compName || fileNameOf(String(item?.path || '')) === compFile,
        )
        const list: MarketChip[] = Array.isArray(hit?.markets)
          ? hit.markets
              .map((market: any) => ({ name: String(market?.name || ''), kind: String(market?.kind || '') }))
              .filter((market: MarketChip) => market.name)
          : []
        setMarkets(list)
      })
      .catch(() => {
        if (live) setMarkets(null)
      })
    return () => {
      live = false
    }
  }, [pid, policyLike, row?.key])

  const nodes = useMemo<ChainNode[]>(() => {
    if (!row) return []
    const chain: ChainNode[] = []
    if (lineage.state === 'ok') {
      const inputs: LineageInput[] = Array.isArray(lineage.data?.inputs) ? lineage.data!.inputs! : []
      const list = inputs.map((item) => String(item?.path || '')).filter(Boolean)
      chain.push({
        kind: `源数据 CSV（${list.length} 张）`,
        name: list[0] || '未匹配到源数据表',
        badge: 'CSV',
        tone: 'muted',
        subs: list.slice(1, 5).map((path) => ({ label: path, to: CSV_LINK(path) })),
        subTotal: list.length,
        to: list[0] ? CSV_LINK(list[0]) : undefined,
      })
      chain.push({
        kind: 'R 构建模块',
        name: String(lineage.data?.chunk || '未从 gcamdata 里找到对应模块'),
        badge: 'R',
        tone: 'accent',
      })
    }
    chain.push({
      kind: 'XML 输入',
      name: xmlName || '（未填写文件）',
      badge: 'XML',
      tone: 'accent',
      to: row.file ? XML_LINK(row.file) : undefined,
    })
    chain.push({
      kind: row.ordinal ? `情景组件 · 第 ${row.ordinal} 个加载` : '情景组件 · 已注释，不加载',
      name: row.name,
      badge: row.ordinal ? String(row.ordinal) : '—',
      tone: 'warn',
    })
    chain.push({ kind: '运行配置', name: configFile, badge: 'CFG', tone: 'muted' })
    return chain
  }, [row, lineage, xmlName, configFile])

  if (!row) {
    return (
      <aside className="gs-card gs-cfg__aside" aria-label="组件关联链路">
        <p className="gs-cfg__aside-empty">点左侧任一组件，这里显示它从源数据到配置文件的关联链路。</p>
      </aside>
    )
  }

  const lineageNote =
    lineage.state === 'unavailable'
      ? lineage.reason || '后端暂不提供数据来源（需要后端 0.3 的 /api/model/lineage）'
      : ''

  return (
    <aside className="gs-card gs-cfg__aside" aria-label="组件关联链路">
      <div className="gs-cfg__aside-head">
        <strong className="gs-cfg__aside-name">{row.name}</strong>
        <span className="gs-cfg__aside-file gs-mono">{row.file || '（未填写文件）'}</span>
      </div>

      <ol className="gs-cfg__chain" aria-label="关联链路">
        {nodes.map((node, index) => (
          <li className="gs-cfg__chain-item" key={`${node.badge}-${index}`}>
            <span className="gs-cfg__chain-rail">
              <span className={`gs-cfg__badge gs-cfg__badge--${node.tone}`}>{node.badge}</span>
              {index < nodes.length - 1 && <span className="gs-cfg__chain-line" aria-hidden="true" />}
            </span>
            <span className="gs-cfg__chain-body">
              <span className="gs-cfg__chain-kind">{node.kind}</span>
              {node.to ? (
                <button type="button" className="gs-cfg__chain-name gs-mono" onClick={() => nav(node.to as string)}>
                  {node.name}
                </button>
              ) : (
                <span className="gs-cfg__chain-name gs-mono">{node.name}</span>
              )}
              {!!node.subs?.length && (
                <span className="gs-cfg__chain-subs">
                  {node.subs.map((sub) => (
                    <button
                      type="button"
                      key={sub.label}
                      className="gs-cfg__chain-sub gs-mono"
                      onClick={() => nav(sub.to)}
                    >
                      {sub.label}
                    </button>
                  ))}
                  <span className="gs-cfg__chain-more">等共 {node.subTotal} 张</span>
                </span>
              )}
            </span>
          </li>
        ))}
      </ol>

      {lineage.state === 'loading' && <p className="gs-cfg__aside-note">正在查询这个文件的源数据来源…</p>}
      {!!lineageNote && <p className="gs-cfg__aside-note">{lineageNote}（只显示后三个节点）</p>}

      <div className="gs-cfg__aside-block">
        <strong className="gs-cfg__aside-title">这个文件里能改的参数</strong>
        {fields.length ? (
          <span className="gs-cfg__fieldchips">
            {fields.map((chip) => (
              <button
                type="button"
                key={chip.field}
                className="gs-cfg__fieldchip"
                title={`${fieldView(chip.field) === 'sectors' ? '在 2.3 部门与技术中编辑' : '在 2.1 模型参数中编辑'} · ${chip.field}`}
                onClick={() =>
                  nav(
                    fieldView(chip.field) === 'sectors'
                      ? `/parameters?view=sectors&source=${encodeURIComponent(sourceKey)}`
                      : `/parameters?view=quick&source=${encodeURIComponent(sourceKey)}`,
                  )
                }
              >
                {chip.label}
              </button>
            ))}
          </span>
        ) : (
          <span className="gs-cfg__aside-note">
            {!sourceKey
              ? '这个组件还没有填写文件路径。'
              : fieldsFailed
                ? '暂时读不到这个文件的可改参数（可能是政策或额外组件，只能改 XML 源码）。'
                : '这个文件没有可在线编辑的参数，只能改 XML 源码。'}
          </span>
        )}
      </div>

      {!!markets?.length && (
        <div className="gs-cfg__aside-block">
          <strong className="gs-cfg__aside-title">声明的市场</strong>
          <span className="gs-cfg__fieldchips">
            {markets.map((market) => (
              <button
                type="button"
                key={market.name}
                className="gs-cfg__fieldchip"
                onClick={() => nav(`/parameters?view=policy&market=${encodeURIComponent(market.name)}`)}
              >
                {market.name}
              </button>
            ))}
          </span>
        </div>
      )}

      <div className="gs-cfg__aside-acts">
        <button type="button" className="gs-cfg__btn" onClick={() => onOpenXml(row)}>
          在 XML 中打开
        </button>
        <button
          type="button"
          className="gs-cfg__btn"
          disabled={busy || row.configIndex === null}
          onClick={() => onReplace(row)}
        >
          替换文件…
        </button>
        {row.configIndex === null ? (
          <button
            type="button"
            className="gs-cfg__btn"
            disabled={busy || !row.file}
            onClick={() => onEnable(row)}
          >
            启用
          </button>
        ) : (
          <button type="button" className="gs-cfg__btn" disabled={busy} onClick={() => onDisable(row)}>
            停用
          </button>
        )}
      </div>
    </aside>
  )
}
