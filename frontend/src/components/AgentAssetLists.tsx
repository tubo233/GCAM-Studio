import React from 'react'
import { Tooltip } from 'antd'
import { DeleteOutlined } from '@ant-design/icons'

export type CorrectionItem = {
  id: string
  name: string
  source_file: string
  uploaded_at: string
  enabled: boolean
  rows: number
  notes?: string[]
  coverage?: { years?: number[]; regions?: string[]; metrics?: string[]; metric_count?: number }
}

function DeleteButton({ label, disabled, onClick }: { label: string; disabled?: boolean; onClick: () => void }) {
  return (
    <Tooltip title={label}>
      <button
        type="button"
        className="gs-agent__del"
        aria-label={label}
        disabled={disabled}
        onClick={onClick}
      >
        <DeleteOutlined />
      </button>
    </Tooltip>
  )
}

function coverageText(item: CorrectionItem): string {
  const cov = item.coverage || {}
  const years = cov.years || []
  const regions = cov.regions || []
  const parts: string[] = []
  if (regions.length) parts.push(`${regions.length} 省`)
  if (years.length) parts.push(years.length > 1 ? `${years[0]}–${years[years.length - 1]}` : String(years[0]))
  if (!parts.length && item.rows) parts.push(`${item.rows} 条`)
  return parts.join(' · ') || item.source_file
}

export function CorrectionList({
  items, onToggle, onDelete, busy,
}: {
  items: CorrectionItem[]
  onToggle: (id: string, enabled: boolean) => void
  onDelete: (id: string) => void
  busy?: boolean
}) {
  if (!items.length) {
    return <span className="gs-agent__libempty">尚未上传校正数据</span>
  }
  return (
    <div className="gs-agent__liblist">
      {items.map((item) => (
        <div key={item.id} className={`gs-agent__libitem${item.enabled ? '' : ' is-off'}`}>
          <button
            type="button"
            role="switch"
            aria-checked={item.enabled}
            aria-label={`${item.enabled ? '停用' : '启用'} ${item.name}`}
            className="gs-agent-switch"
            disabled={busy}
            onClick={() => onToggle(item.id, !item.enabled)}
          />
          <span className="gs-agent__libtext">
            <span className="gs-agent__libname" title={item.name}>{item.name}</span>
            <span className="gs-agent__libsub">{item.enabled ? coverageText(item) : '已停用'}</span>
          </span>
          <DeleteButton
            label={`删除 ${item.name}`}
            disabled={busy}
            onClick={() => onDelete(item.id)}
          />
        </div>
      ))}
    </div>
  )
}

export type TemplateItem = {
  id: string
  name: string
  source_file: string
  uploaded_at: string
  modes?: string[]
  sections?: string[]
  columns?: string[]
}

function DocIcon() {
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className="gs-agent__docicon"
    >
      <path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z" />
      <path d="M14 2v4a2 2 0 0 0 2 2h4" />
    </svg>
  )
}

export function TemplateList({
  items, onDelete, busy, activeId,
}: {
  items: TemplateItem[]
  onDelete: (id: string) => void
  busy?: boolean
  activeId?: string
}) {
  if (!items.length) {
    return <span className="gs-agent__libempty">尚未上传报告模板</span>
  }
  return (
    <div className="gs-agent__liblist">
      {items.map((item) => {
        const active = activeId === item.id
        return (
          <div
            key={item.id}
            className={`gs-agent__libitem gs-agent__libitem--template${active ? ' is-active' : ''}`}
          >
            <DocIcon />
            <span className="gs-agent__libtext">
              <span className="gs-agent__libname" title={item.name}>{item.name}</span>
            </span>
            {active && <span className="gs-agent__using">使用中</span>}
            <DeleteButton
              label={`删除 ${item.name}`}
              disabled={busy}
              onClick={() => onDelete(item.id)}
            />
          </div>
        )
      })}
    </div>
  )
}
