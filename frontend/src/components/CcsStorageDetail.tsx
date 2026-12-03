import { useState } from 'react'
import type { CcsStorage, CcsStorageProvince } from '../types'
import { provinceName } from '../pages/params/sectors/regions'
import './CcsStorageDetail.css'

/**
 * 预检里的「省级陆上 CO₂ 封存容量」（后端 B11）。
 * 有风险的省份直接列出；其余省份收在「查看全部」里。老记录没有这个字段时不显示。
 * 这里只是提示，不影响能否提交运行。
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

function regionLabel(p: CcsStorageProvince): string {
  const name = provinceName(p.region)
  const code = String(p.region || '').trim()
  const base = name && name !== code ? `${name} ${code}` : code
  return p.market && p.market !== p.region ? `${base} · 市场 ${p.market}` : base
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

export default function CcsStorageDetail({ storage }: { storage?: CcsStorage | null }) {
  const [showAll, setShowAll] = useState(false)
  const provinces = storage?.provinces || []
  if (!storage || !provinces.length) return null
  const risky = provinces.filter((p) => p.risk)
  const rest = provinces.filter((p) => !p.risk)
  const shown = showAll ? [...risky, ...rest] : risky

  return (
    <div className="gs-ccs" aria-label="省级陆上 CO₂ 封存容量">
      <div className="gs-ccs__head">
        <span className="gs-ccs__title">陆上 CO₂ 封存容量</span>
        <span className="gs-ccs__sum">
          {provinces.length} 个省份
          {risky.length > 0 ? ` · ${risky.length} 个需留意` : ' · 未发现容量风险'}
          {storage.status === 'partial' ? ' · 部分省份无法可靠合计' : ''}
        </span>
        {rest.length > 0 && (
          <button
            type="button"
            className="gs-linkbtn gs-ccs__toggle"
            aria-expanded={showAll}
            onClick={() => setShowAll((v) => !v)}
          >
            {showAll ? '收起' : risky.length ? `查看全部 ${provinces.length} 个省份` : '查看各省容量'}
          </button>
        )}
      </div>
      {shown.length > 0 && <Rows items={shown} />}
      {shown.length > 0 && (
        <p className="gs-ccs__note">
          只是提示，不影响提交。容量取当前情景有效配置中各档位的初始值合计；会不会真的用完，还要看这次的求解结果。
        </p>
      )}
    </div>
  )
}
