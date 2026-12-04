import React, { useEffect, useState } from 'react'
import { Button, Input, Select, Table } from 'antd'
import { fieldLabel } from './categories'
import {
  isChanged,
  regionText,
  subSectorText,
  technologyText,
  yearText,
  type ParamRow,
} from './types'

export type BatchOp = 'set' | 'multiply' | 'add'

const BATCH_OPS: { value: BatchOp; label: string }[] = [
  { value: 'set', label: '设为' },
  { value: 'multiply', label: '乘以' },
  { value: 'add', label: '加上' },
]

/** 「当前值」单元格：回车保存，Esc 撤回（§4） */
function ValueInput({
  row,
  disabled,
  onSave,
}: {
  row: ParamRow
  disabled: boolean
  onSave: (row: ParamRow, value: string) => Promise<boolean>
}) {
  const serverValue = row.value == null ? '' : String(row.value)
  const [draft, setDraft] = useState(serverValue)

  useEffect(() => {
    setDraft(serverValue)
  }, [serverValue, row.id])

  const commit = () => {
    const next = draft.trim()
    if (!next || next === serverValue) {
      setDraft(serverValue)
      return
    }
    // 没存上（本机限制、情景在运行等）就退回原值，提示由保存方给出
    onSave(row, next).then((ok) => {
      if (!ok) setDraft(serverValue)
    })
  }

  return (
    <input
      className="gs-sct__val"
      aria-label="当前值"
      value={draft}
      disabled={disabled}
      onChange={(e) => setDraft(e.target.value)}
      onKeyDown={(e) => {
        if (e.key === 'Enter') e.currentTarget.blur()
        if (e.key === 'Escape') {
          setDraft(serverValue)
          e.currentTarget.blur()
        }
      }}
      onBlur={commit}
    />
  )
}

/** 中栏的参数表：行高 36、分页 60、可编辑、可多选批量修改 */
export default function RowsTable({
  rows,
  loading,
  loadingTip = '',
  error,
  emptyText,
  selectedId,
  selectedSource,
  selection,
  onSelectionChange,
  onSelectRow,
  onSaveRow,
  onBatch,
  busy,
  rangeText,
  page,
  more,
  onPage,
}: {
  rows: ParamRow[]
  loading: boolean
  /** 读得慢时盖在表上的说明（第一次读文件要建索引）；空字符串时只转圈 */
  loadingTip?: string
  error: string
  emptyText: string
  selectedId: string
  selectedSource: string
  selection: React.Key[]
  onSelectionChange: (keys: React.Key[]) => void
  onSelectRow: (row: ParamRow) => void
  onSaveRow: (row: ParamRow, value: string) => Promise<boolean>
  onBatch: (op: BatchOp, operand: string) => void
  busy: boolean
  rangeText: string
  page: number
  more: boolean
  onPage: (page: number) => void
}) {
  const [op, setOp] = useState<BatchOp>('multiply')
  const [operand, setOperand] = useState('')

  const applyBatch = () => {
    if (!selection.length || !operand.trim()) return
    onBatch(op, operand.trim())
  }

  const columns = [
    {
      title: '地区',
      width: 92,
      render: (_: unknown, row: ParamRow) => regionText(row),
    },
    {
      title: '子部门',
      width: 120,
      render: (_: unknown, row: ParamRow) => subSectorText(row) || '—',
    },
    {
      title: '技术',
      width: 160,
      render: (_: unknown, row: ParamRow) => (
        <span className="gs-mono gs-sct__tech" title={technologyText(row)}>
          {technologyText(row) || '—'}
        </span>
      ),
    },
    {
      title: '年份',
      width: 72,
      align: 'left' as const,
      render: (_: unknown, row: ParamRow) => <span className="gs-num">{yearText(row)}</span>,
    },
    {
      title: '字段',
      width: 132,
      render: (_: unknown, row: ParamRow) => fieldLabel(row.field, row.label),
    },
    {
      title: '原值',
      width: 104,
      align: 'right' as const,
      render: (_: unknown, row: ParamRow) => (
        <span className="gs-num gs-sct__orig">{row.original == null || row.original === '' ? '—' : String(row.original)}</span>
      ),
    },
    {
      title: '当前值',
      width: 130,
      align: 'right' as const,
      onCell: (row: ParamRow) => ({ className: isChanged(row) ? 'is-changed' : undefined }),
      render: (_: unknown, row: ParamRow) => (
        <ValueInput row={row} disabled={busy} onSave={onSaveRow} />
      ),
    },
  ]

  return (
    <>
      {error ? (
        <p className="gs-sct__error">{error}</p>
      ) : (
        <div className="gs-sct__tblwrap">
          <Table
            className="gs-sct__tbl"
            size="small"
            rowKey="id"
            loading={loadingTip ? { spinning: loading, tip: loadingTip } : loading}
            dataSource={rows}
            columns={columns as any}
            pagination={false}
            scroll={{ x: 'max-content', y: 'max(320px, calc(100vh - 470px))' }}
            locale={{ emptyText: loading ? '正在读取参数…' : emptyText }}
            rowClassName={(row) =>
              row.id === selectedId && (!selectedSource || row.__source === selectedSource) ? 'is-selected' : ''
            }
            onRow={(row) => ({
              onClick: (event) => {
                // 点复选框只做批量选择，不切换右侧图表的行
                if ((event.target as HTMLElement).closest('.ant-table-selection-column')) return
                onSelectRow(row)
              },
            })}
            rowSelection={{
              selectedRowKeys: selection,
              onChange: onSelectionChange,
              // §4 画板：表头是全选、每行是「选择此行」。
              // antd 的 Checkbox 属性表里没有 aria-*，只能在它渲染出的复选框上补无障碍名称，
              // 勾选 / 半选逻辑仍然是 antd 自己的。
              getTitleCheckboxProps: () => ({ 'aria-label': '全选' }),
              renderCell: (_checked, _record, _index, node) =>
                React.isValidElement(node)
                  ? React.cloneElement(node as React.ReactElement<Record<string, unknown>>, {
                      'aria-label': '选择此行',
                    })
                  : node,
            }}
          />
        </div>
      )}

      <div className="gs-sct__foot">
        <span className="gs-sct__hint">
          点「当前值」可直接输入数字，回车保存、Esc 取消；要一次改多行，先勾选再用下面的批量修改。
        </span>
        <div className="gs-sct__footrow">
          <span className="gs-sct__batch">
            <span>
              批量修改已选 <strong className="gs-num">{selection.length}</strong> 行：
            </span>
            <Select
              className="gs-sct__opsel"
              size="small"
              value={op}
              options={BATCH_OPS}
              onChange={(value: BatchOp) => setOp(value)}
              aria-label="批量修改方式"
            />
            <Input
              className="gs-sct__opinput"
              size="small"
              value={operand}
              placeholder={op === 'set' ? '新值' : op === 'multiply' ? '系数' : '增量'}
              onChange={(e) => setOperand(e.target.value)}
              onPressEnter={applyBatch}
              aria-label="批量修改数值"
            />
            <Button
              className="gs-sct__apply"
              type="primary"
              disabled={!selection.length || !operand.trim() || busy}
              loading={busy}
              onClick={applyBatch}
            >
              应用
            </Button>
          </span>
          <span className="gs-sct__pager">
            <span className="gs-num gs-sct__range">{rangeText}</span>
            <Button size="small" disabled={page === 0 || busy} onClick={() => onPage(page - 1)}>
              上一页
            </Button>
            <Button size="small" disabled={!more || busy} onClick={() => onPage(page + 1)}>
              下一页
            </Button>
          </span>
        </div>
      </div>
    </>
  )
}
