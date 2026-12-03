import React, { useMemo } from 'react'
import { Input } from 'antd'
import {
  ArrowDownOutlined,
  ArrowUpOutlined,
  CheckCircleOutlined,
  FileTextOutlined,
  StopOutlined,
  SwapOutlined,
} from '@ant-design/icons'
import { COMPONENT_GROUPS, groupName, middleEllipsis } from './configGrouping'
import type { CompFilter, CompRow } from './types'

type RowTag = { text: string; cls: string }

/** 状态标签（基线不显示标签） */
function rowTag(row: CompRow): RowTag | null {
  if (row.exists === false) return { text: '文件不存在', cls: 'gs-chip--err' }
  if (row.commented) return { text: '已注释', cls: 'gs-chip--muted' }
  if (row.status === 'disabled') return { text: '已停用', cls: 'gs-chip--muted' }
  if (row.status === 'added') return { text: '本情景新增', cls: 'gs-chip--run' }
  if (row.status === 'overlay') return { text: '已改动', cls: 'gs-chip--warn' }
  return null
}

/**
 * 组名右侧的小旗标：同一组只显示最重要的一条。
 * 同名不是问题（GCAM 按列表顺序逐个加载每个文件，name 只是标签），所以排在最后、用灰色。
 * 依据：GCAM-China v8 configuration.cpp:128、single_scenario_runner.cpp:126–131。
 */
function groupFlag(items: CompRow[]): RowTag | null {
  const dupNames = new Set<string>()
  items.forEach((row) => {
    if (row.duplicates.length) dupNames.add(row.name)
  })
  const added = items.filter((row) => row.status === 'added').length
  if (added) return { text: `${added} 个本情景新增`, cls: 'gs-chip--run' }
  const muted = items.filter((row) => row.commented || row.status === 'disabled').length
  if (muted) return { text: `${muted} 个已注释`, cls: 'gs-chip--muted' }
  const changed = items.filter((row) => row.status === 'overlay').length
  if (changed) return { text: `${changed} 个已改动`, cls: 'gs-chip--warn' }
  if (dupNames.size) return { text: `${dupNames.size} 组同名`, cls: 'gs-chip--muted' }
  return null
}

function DuplicateIcon({ row }: { row: CompRow }) {
  const tip = `与第 ${row.duplicates.join('、')} 行同名。GCAM 按列表顺序逐个加载；如果多个文件改了同一参数，后加载的值会生效。`
  return (
    <span className="gs-cfg__dup" title={tip} aria-label={tip}>
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <rect x="8" y="8" width="13" height="13" rx="2" />
        <path d="M4 16V5a2 2 0 0 1 2-2h11" />
      </svg>
    </span>
  )
}

const FILTERS: { key: CompFilter; label: string; test: (row: CompRow) => boolean }[] = [
  { key: 'all', label: '全部', test: () => true },
  { key: 'changed', label: '已改动', test: (row) => row.status === 'overlay' },
  { key: 'added', label: '本情景新增', test: (row) => row.status === 'added' },
  { key: 'disabled', label: '已停用', test: (row) => row.commented || row.status === 'disabled' },
  // 同名不算问题：GCAM 按文件逐个加载，官方模板本身就大量同名
  { key: 'issue', label: '有问题', test: (row) => row.exists === false },
]

export default function ComponentList({
  rows,
  selectedKey,
  onSelect,
  filter,
  onFilterChange,
  query,
  onQueryChange,
  openGroups,
  onToggleGroup,
  componentCount,
  busy,
  onDisable,
  onEnable,
  onMove,
  onReplace,
  onOpenXml,
}: {
  rows: CompRow[]
  selectedKey: string
  onSelect: (row: CompRow) => void
  filter: CompFilter
  onFilterChange: (next: CompFilter) => void
  query: string
  onQueryChange: (next: string) => void
  openGroups: string[]
  onToggleGroup: (group: string) => void
  componentCount: number
  busy: boolean
  onDisable: (row: CompRow) => void
  onEnable: (row: CompRow) => void
  onMove: (row: CompRow, step: -1 | 1) => void
  onReplace: (row: CompRow) => void
  onOpenXml: (row: CompRow) => void
}) {
  const searched = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    if (!keyword) return rows
    return rows.filter(
      (row) => row.name.toLowerCase().includes(keyword) || row.file.toLowerCase().includes(keyword),
    )
  }, [rows, query])

  const counts = useMemo(() => {
    const map: Record<string, number> = {}
    FILTERS.forEach((entry) => {
      map[entry.key] = searched.filter(entry.test).length
    })
    return map
  }, [searched])

  const visible = useMemo(() => {
    const entry = FILTERS.find((f) => f.key === filter) || FILTERS[0]
    return searched.filter(entry.test)
  }, [searched, filter])

  const grouped = useMemo(() => {
    const buckets = new Map<string, CompRow[]>()
    COMPONENT_GROUPS.forEach((group) => buckets.set(group.id, []))
    visible.forEach((row) => {
      const bucket = buckets.get(row.group)
      if (bucket) bucket.push(row)
      else buckets.set(row.group, [row])
    })
    return COMPONENT_GROUPS.map((group) => ({ group, items: buckets.get(group.id) || [] })).filter(
      (entry) => entry.items.length > 0,
    )
  }, [visible])

  return (
    <section className="gs-card gs-cfg__comps" aria-labelledby="cfg-comps-title">
      <div className="gs-cfg__filters">
        <h2 id="cfg-comps-title" className="gs-cfg__comps-title">
          情景组件
        </h2>
        {FILTERS.map((entry) => (
          <button
            key={entry.key}
            type="button"
            className="gs-cfg__chip"
            aria-pressed={filter === entry.key}
            onClick={() => onFilterChange(entry.key)}
          >
            {`${entry.label} ${counts[entry.key] ?? 0}`}
          </button>
        ))}
        <Input
          allowClear
          className="gs-cfg__search"
          value={query}
          placeholder="搜索组件或文件…"
          onChange={(event) => onQueryChange(event.target.value)}
        />
      </div>

      {!grouped.length && <p className="gs-cfg__empty">没有符合条件的组件。</p>}

      {grouped.map(({ group, items }) => {
        const open = openGroups.includes(group.id)
        const flag = groupFlag(items)
        return (
          <div className="gs-cfg__group" key={group.id}>
            <button
              type="button"
              className="gs-cfg__group-head"
              aria-expanded={open}
              onClick={() => onToggleGroup(group.id)}
            >
              <span className="gs-cfg__caret" aria-hidden="true">
                {open ? '▾' : '▸'}
              </span>
              <strong className="gs-cfg__group-name">{groupName(group.id)}</strong>
              <span className="gs-cfg__group-count gs-num">{items.length}</span>
              {flag && <span className={`gs-chip ${flag.cls}`}>{flag.text}</span>}
            </button>

            {open && (
              <div className="gs-cfg__rows">
                {items.map((row) => {
                  const tag = rowTag(row)
                  const editable = row.configIndex !== null
                  const canUp = editable && (row.configIndex as number) > 0
                  const canDown = editable && (row.configIndex as number) < componentCount - 1
                  return (
                    <div
                      key={row.key}
                      role="button"
                      tabIndex={0}
                      data-focus={`cfg-${row.key}`}
                      className={`gs-cfg__row${selectedKey === row.key ? ' is-selected' : ''}`}
                      aria-pressed={selectedKey === row.key}
                      onClick={() => onSelect(row)}
                      onKeyDown={(event) => {
                        if (event.key === 'Enter' || event.key === ' ') {
                          event.preventDefault()
                          onSelect(row)
                        }
                      }}
                    >
                      <span className="gs-cfg__idx gs-mono gs-num">{row.ordinal || '—'}</span>
                      <span className="gs-cfg__name" title={row.name}>
                        {row.name}
                      </span>
                      <span className="gs-cfg__file gs-mono" title={row.file}>
                        {middleEllipsis(row.file)}
                      </span>
                      <span className="gs-cfg__tag">
                        {tag ? <span className={`gs-chip ${tag.cls}`}>{tag.text}</span> : null}
                      </span>
                      <span className="gs-cfg__dup-slot">
                        {row.duplicates.length ? <DuplicateIcon row={row} /> : null}
                      </span>
                      <span className="gs-cfg__acts" onClick={(event) => event.stopPropagation()}>
                        <button
                          type="button"
                          className="gs-cfg__act"
                          title="上移"
                          aria-label={`上移 ${row.name}`}
                          disabled={busy || !canUp}
                          onClick={() => onMove(row, -1)}
                        >
                          <ArrowUpOutlined />
                        </button>
                        <button
                          type="button"
                          className="gs-cfg__act"
                          title="下移"
                          aria-label={`下移 ${row.name}`}
                          disabled={busy || !canDown}
                          onClick={() => onMove(row, 1)}
                        >
                          <ArrowDownOutlined />
                        </button>
                        <button
                          type="button"
                          className="gs-cfg__act"
                          title="替换文件…"
                          aria-label={`替换 ${row.name} 的文件`}
                          disabled={busy || !editable}
                          onClick={() => onReplace(row)}
                        >
                          <SwapOutlined />
                        </button>
                        <button
                          type="button"
                          className="gs-cfg__act"
                          title="在 XML 中打开"
                          aria-label={`在 XML 中打开 ${row.file}`}
                          onClick={() => onOpenXml(row)}
                        >
                          <FileTextOutlined />
                        </button>
                        <button
                          type="button"
                          className="gs-cfg__act gs-cfg__act--danger"
                          title={editable ? '停用（仅本情景移除）' : '该组件已不在加载列表里'}
                          aria-label={`停用 ${row.name}`}
                          disabled={busy || !editable}
                          onClick={() => onDisable(row)}
                        >
                          <StopOutlined />
                        </button>
                        {!editable && (
                          <button
                            type="button"
                            className="gs-cfg__act"
                            title="启用（重新加入本情景的加载列表）"
                            aria-label={`启用 ${row.name}`}
                            disabled={busy || !row.file}
                            onClick={() => onEnable(row)}
                          >
                            <CheckCircleOutlined />
                          </button>
                        )}
                      </span>
                    </div>
                  )
                })}
              </div>
            )}
          </div>
        )
      })}
    </section>
  )
}
