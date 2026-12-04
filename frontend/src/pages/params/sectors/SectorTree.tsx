import React, { useEffect, useMemo, useState } from 'react'
import { SearchOutlined } from '@ant-design/icons'
import type { SectorNode } from './types'

export type TreeState = 'loading' | 'ready' | 'unavailable'

/** 从树里找出某个节点的路径（含自身），找不到返回 null */
export function findNodePath(nodes: SectorNode[], id: string): SectorNode[] | null {
  for (const node of nodes) {
    if (node.id === id) return [node]
    const inside = findNodePath(node.children || [], id)
    if (inside) return [node, ...inside]
  }
  return null
}

function subtreeMatches(node: SectorNode, keyword: string): boolean {
  return (node.children || []).some(
    (child) =>
      child.label.toLowerCase().includes(keyword) ||
      child.id.toLowerCase().includes(keyword) ||
      subtreeMatches(child, keyword),
  )
}

type Item = { node: SectorNode; depth: number; open: boolean; hasChildren: boolean }

/** 左栏：可搜索的部门树（§4） */
export default function SectorTree({
  nodes,
  state,
  selectedId,
  onSelect,
  query,
  onQueryChange,
}: {
  nodes: SectorNode[]
  state: TreeState
  selectedId: string
  onSelect: (id: string) => void
  query: string
  onQueryChange: (value: string) => void
}) {
  const [expanded, setExpanded] = useState<string[]>([])

  // 默认展开第一个有子节点的根节点
  useEffect(() => {
    const first = nodes.find((n) => (n.children || []).length > 0)
    setExpanded(first ? [first.id] : [])
  }, [nodes])

  // 选中的节点自动展开它的上级
  useEffect(() => {
    if (!selectedId) return
    const path = findNodePath(nodes, selectedId)
    if (!path || path.length < 2) return
    const ancestors = path.slice(0, -1).map((n) => n.id)
    setExpanded((prev) => Array.from(new Set([...prev, ...ancestors])))
  }, [nodes, selectedId])

  const items = useMemo<Item[]>(() => {
    const keyword = query.trim().toLowerCase()
    const openSet = new Set(expanded)
    const out: Item[] = []
    const walk = (list: SectorNode[], depth: number) => {
      list.forEach((node) => {
        if (keyword) {
          const self =
            node.label.toLowerCase().includes(keyword) || node.id.toLowerCase().includes(keyword)
          if (!self && !subtreeMatches(node, keyword)) return
        }
        const children = node.children || []
        const open = keyword ? true : openSet.has(node.id)
        out.push({ node, depth, open, hasChildren: children.length > 0 })
        if (children.length && open) walk(children, depth + 1)
      })
    }
    walk(nodes, 0)
    return out
  }, [nodes, expanded, query])

  const toggle = (id: string) => {
    setExpanded((prev) => (prev.includes(id) ? prev.filter((v) => v !== id) : [...prev, id]))
  }

  return (
    <nav className="gs-card gs-sct__rail" aria-label="部门树">
      <label className="gs-sct__search">
        <SearchOutlined aria-hidden="true" />
        <input
          type="search"
          aria-label="搜索部门"
          placeholder="搜索部门或技术"
          value={query}
          onChange={(e) => onQueryChange(e.target.value)}
        />
      </label>

      {state === 'loading' && <p className="gs-sct__railnote">正在读取部门树…</p>}
      {state === 'unavailable' && (
        <p className="gs-sct__railnote">
          部门树需要后端 0.3 支持
          <br />
          可先用右边的来源文件选择浏览参数。
        </p>
      )}
      {state === 'ready' && items.length === 0 && (
        <p className="gs-sct__railnote">没有匹配「{query.trim()}」的部门</p>
      )}

      {state === 'ready' && items.length > 0 && (
        <div className="gs-sct__list">
          {items.map((item) => (
            <button
              key={item.node.id}
              type="button"
              className={`gs-sct__node${item.depth === 0 ? ' gs-sct__node--top' : ''}`}
              aria-current={selectedId === item.node.id}
              aria-expanded={item.hasChildren ? item.open : undefined}
              onClick={() => {
                if (item.hasChildren) toggle(item.node.id)
                onSelect(item.node.id)
              }}
              style={{ paddingLeft: item.depth === 0 ? 8 : 26 }}
            >
              <span className="gs-sct__caret" aria-hidden="true">
                {item.hasChildren ? (item.open ? '▾' : '▸') : ''}
              </span>
              <span className="gs-sct__label" title={item.node.label}>
                {item.node.label}
              </span>
              {typeof item.node.technologies === 'number' && (
                <span className="gs-sct__count">{item.node.technologies.toLocaleString()}</span>
              )}
            </button>
          ))}
        </div>
      )}
    </nav>
  )
}
