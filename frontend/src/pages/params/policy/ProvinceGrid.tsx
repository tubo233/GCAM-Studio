import React from 'react'
import { PROVINCES, type ProvinceCellState } from './provinces'

const STATE_LABEL: Record<ProvinceCellState, string> = {
  linked: '已连接',
  unlinked: '未连接',
  na: '不适用',
}

/** 31 省的连接情况格子图（设计说明 §5.2） */
export default function ProvinceGrid({ states }: { states: Map<string, ProvinceCellState> }) {
  return (
    <div className="gs-policy__prov-grid" role="list" aria-label="省级连接情况">
      {PROVINCES.map((province) => {
        const state = states.get(province.code) || 'na'
        return (
          <span
            key={province.code}
            role="listitem"
            className={`gs-policy__prov gs-policy__prov--${state}`}
            title={`${province.name}（${province.code}）· ${STATE_LABEL[state]}`}
          >
            {province.name}
          </span>
        )
      })}
    </div>
  )
}

/** 格子图下方的一句结论 */
export function ProvinceConclusion({ states }: { states: Map<string, ProvinceCellState> }) {
  const linked = PROVINCES.filter((province) => states.get(province.code) === 'linked')
  const missing = PROVINCES.filter((province) => states.get(province.code) === 'unlinked')
  const na = PROVINCES.length - linked.length - missing.length

  if (!missing.length && !na) {
    return <span className="gs-policy__cov-text">{PROVINCES.length} 个省全部已连接。</span>
  }

  const missText =
    missing.length > 6
      ? `${missing.slice(0, 4).map((province) => province.name).join('、')} 等 ${missing.length} 个地区`
      : missing.map((province) => province.name).join('、')

  return (
    <span className="gs-policy__cov-text">
      {PROVINCES.length} 个省中 <strong>{linked.length}</strong> 个已连接
      {missing.length > 0 ? (
        <>
          ，<strong className="gs-policy__bad">{missText}未连接</strong>
        </>
      ) : null}
      {na > 0 ? `，另有 ${na} 个地区不适用` : ''}。
    </span>
  )
}
