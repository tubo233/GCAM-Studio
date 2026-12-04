import React from 'react'
import { Dropdown } from 'antd'
import { EllipsisOutlined } from '@ant-design/icons'

/** 校正集（后端 B7：`/api/agent/corrections`） */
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

/** 报告模板（后端 B7：`/api/agent/templates`） */
export type TemplateItem = {
  id: string
  name: string
  source_file: string
  uploaded_at: string
  modes?: string[]
  sections?: string[]
  columns?: string[]
}

/** 列表行右侧的「⋯」菜单（预览 / 删除）。 */
export function MoreMenu({
  label, items, onSelect, disabled,
}: {
  label: string
  items: { key: string; label: string; danger?: boolean }[]
  onSelect: (key: string) => void
  disabled?: boolean
}) {
  return (
    <Dropdown
      trigger={['click']}
      disabled={disabled}
      menu={{ items, onClick: ({ key, domEvent }) => { domEvent.stopPropagation(); onSelect(key) } }}
    >
      <button type="button" className="gsagt-more" aria-label={label} disabled={disabled}>
        <EllipsisOutlined />
      </button>
    </Dropdown>
  )
}

export function DocIcon() {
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
      className="gsagt-row__icon"
    >
      <path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z" />
      <path d="M14 2v4a2 2 0 0 0 2 2h4" />
    </svg>
  )
}
