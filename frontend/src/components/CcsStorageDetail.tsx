import { useState } from 'react'
import type { CcsStorage, CcsStorageProvince, PreflightIssue } from '../types'
import { provinceName } from '../pages/params/sectors/regions'
import './CcsStorageDetail.css'

/**
 * 预检里的「省级陆上 CO₂ 封存容量」（后端 B11）。
 * 曾有耗尽记录的省份列成表；模型文件写明零容量的省份合成一行；其余收在「查看全部」里。
 * 老记录没有这个字段时不显示。这里只是提示，不影响能否提交运行。
 */

function formatAmount(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(Number(value))) return ''
  return Number(value).toLocaleString('en-US', { maximumFractionDigits: 2 })
}

function capacityText(p: CcsStorageProvince): string {
  const amount = formatAmount(p.available)
  if (!amount) return '无法可靠合计'
  return p.unit ? `${amount} ${p.unit}` : `${amount}（单位不明）`
}

function riskText(p: CcsStorageProvince): string {
  if (p.risk === 'historical_exhaustion') {
    const ref = formatAmount(p.reference_available)
    const unit = p.unit ? ` ${p.unit}` : ''
    return ref ? `曾有耗尽记录（同事试算，参考 ${ref}${unit}）` : '曾有耗尽记录（同事试算）'
  }
  if (p.risk === 'zero_capacity') return '模型文件写明零容量'
  return ''
}

function shortName(p: CcsStorageProvince): string {
  return provinceName(p.region) || String(p.region || '')
}

function regionLabel(p: CcsStorageProvince): string {
  const name = provinceName(p.region)
  const code = String(p.region || '').trim()
  const base = name && name !== code ? `${name} ${code}` : code
  return p.market && p.market !== p.region ? `${base} · 市场 ${p.market}` : base
}

const RISK_ORDER: Record<string, number> = { historical_exhaustion: 0, zero_capacity: 1 }
const byRisk = (a: CcsStorageProvince, b: CcsStorageProvince) =>
  (RISK_ORDER[a.risk || ''] ?? 2) - (RISK_ORDER[b.risk || ''] ?? 2)

/**
 * 预检提醒列表里 `ccs_storage_capacity_risk` 那一条的文字：用中文省名概括；
 * 没有 ccs_storage 明细时沿用后端原文。
 */
export function ccsReminderText(issue: PreflightIssue, storage?: CcsStorage | null): string {
  if (issue.code !== 'ccs_storage_capacity_risk' || !storage?.provinces?.length) return issue.message
  const exhausted = storage.provinces.filter((p) => p.risk === 'historical_exhaustion').map(shortName)
  const zero = storage.provinces.filter((p) => p.risk === 'zero_capacity').map(shortName)
  const parts: string[] = []
  if (exhausted.length) parts.push(`${exhausted.join('、')}的容量不高于同事 SSP3 试算中耗尽时的水平`)
  if (zero.length) parts.push(`${zero.length} 个省份在模型文件里写明零容量`)
  if (!parts.length) return issue.message
  return `陆上 CO₂ 封存容量：${parts.join('；')}。如果本情景依赖 CCS，请核对封存需求。`
}

function Rows({ items }: { items: CcsStorageProvince[] }) {
  return (
    <table className="gs-ccs__table">
      <thead>
        <tr>
          <th scope="col">省份</th>
          <th scope="col">陆上封存容量</th>
          <th scope="col">来源文件</th>
          <th scope="col">提示</th>
        </tr>
      </thead>
      <tbody>
        {items.map((p) => {
          const risk = riskText(p)
          return (
            <tr key={`${p.region}-${p.market || ''}`} className={p.risk ? 'gs-ccs__row--risk' : undefined}>
              <td>{regionLabel(p)}</td>
              <td className="gs-num">{capacityText(p)}</td>
              <td className="gs-ccs__files">{(p.source_files || []).join('、') || '—'}</td>
              <td>{risk ? <span className="gs-ccs__risk">{risk}</span> : <span className="gs-ccs__muted">—</span>}</td>
            </tr>
          )
        })}
      </tbody>
    </table>
  )
}

export default function CcsStorageDetail({
  storage,
  alert = false,
}: {
  storage?: CcsStorage | null
  /** 后端这次是否发了 ccs_storage_capacity_risk 提醒；没发时只留一行概况，点开才看明细。 */
  alert?: boolean
}) {
  const [showAll, setShowAll] = useState(false)
  const provinces = storage?.provinces || []
  if (!storage || !provinces.length) return null
  const exhausted = provinces.filter((p) => p.risk === 'historical_exhaustion')
  const zero = provinces.filter((p) => p.risk === 'zero_capacity')
  const summary = [`${provinces.length} 个省份`]
  if (exhausted.length) summary.push(`${exhausted.length} 个曾有耗尽记录`)
  if (zero.length) summary.push(`${zero.length} 个零容量`)
  if (!exhausted.length && !zero.length) summary.push('未发现容量风险')
  if (storage.status === 'partial') summary.push('部分省份无法可靠合计')
  const showFlagged = alert && !showAll && (exhausted.length > 0 || zero.length > 0)

  return (
    <div className={`gs-ccs${alert ? '' : ' gs-ccs--quiet'}`} aria-label="省级陆上 CO₂ 封存容量">
      <div className="gs-ccs__head">
        <span className="gs-ccs__title">陆上 CO₂ 封存容量</span>
        <span className="gs-ccs__sum">{summary.join(' · ')}</span>
        <button
          type="button"
          className="gs-linkbtn gs-ccs__toggle"
          aria-expanded={showAll}
          onClick={() => setShowAll((v) => !v)}
        >
          {showAll ? '收起' : alert ? `查看全部 ${provinces.length} 个省份` : '查看各省容量'}
        </button>
      </div>
      {showAll && <Rows items={[...provinces].sort(byRisk)} />}
      {showFlagged && (
        <>
          {exhausted.length > 0 && <Rows items={exhausted} />}
          {zero.length > 0 && (
            <p className="gs-ccs__zero">
              <span className="gs-ccs__risk">模型文件写明零容量</span>
              {`（${zero.length} 个）：${zero.map(shortName).join('、')}`}
            </p>
          )}
        </>
      )}
      {(showAll || showFlagged) && (
        <p className="gs-ccs__note">
          只是提示，不影响提交。容量取当前情景有效配置中各档位的初始值合计；会不会真的用完，还要看这次的求解结果。
        </p>
      )}
    </div>
  )
}
