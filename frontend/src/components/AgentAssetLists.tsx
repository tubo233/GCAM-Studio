import React from 'react'
import { Button, Empty, Space, Switch, Tag, Tooltip, Typography } from 'antd'
import { DeleteOutlined } from '@ant-design/icons'

const { Text } = Typography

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

export function CorrectionList({
  items, onToggle, onDelete, busy,
}: {
  items: CorrectionItem[]
  onToggle: (id: string, enabled: boolean) => void
  onDelete: (id: string) => void
  busy?: boolean
}) {
  if (!items.length) {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="尚未上传校正数据" />
  }
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
      {items.map((item) => {
        const cov = item.coverage || {}
        const years = cov.years || []
        const regions = cov.regions || []
        return (
          <div
            key={item.id}
            style={{
              border: '1px solid #f0f0f0', borderRadius: 6, padding: '8px 10px',
              background: item.enabled ? '#fff' : '#fafafa', opacity: item.enabled ? 1 : 0.65,
            }}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
              <div style={{ minWidth: 0 }}>
                <Text strong style={{ fontSize: 13 }}>{item.name}</Text>
                <div style={{ fontSize: 11, color: '#8c8c8c', marginTop: 2, wordBreak: 'break-all' }}>
                  {item.source_file} · {item.rows} 条
                  {years.length ? ` · ${years[0]}–${years[years.length - 1]} 年` : ''}
                  {regions.length ? ` · ${regions.slice(0, 4).join('、')}` : ''}
                </div>
              </div>
              <Space size={4}>
                <Tooltip title={item.enabled ? '停用后不参与校正' : '启用后参与校正'}>
                  <Switch
                    size="small"
                    checked={item.enabled}
                    disabled={busy}
                    onChange={(checked) => onToggle(item.id, checked)}
                  />
                </Tooltip>
                <Button
                  size="small"
                  type="text"
                  danger
                  icon={<DeleteOutlined />}
                  disabled={busy}
                  onClick={() => onDelete(item.id)}
                />
              </Space>
            </div>
            {(item.notes || []).length > 0 && (
              <div style={{ marginTop: 4 }}>
                {(item.notes || []).map((note, i) => (
                  <Tag key={i} color="blue" style={{ fontSize: 11, marginInlineEnd: 4 }}>
                    {note}
                  </Tag>
                ))}
              </div>
            )}
          </div>
        )
      })}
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

export function TemplateList({
  items, onDelete, busy,
}: {
  items: TemplateItem[]
  onDelete: (id: string) => void
  busy?: boolean
}) {
  if (!items.length) {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="尚未上传输出模版" />
  }
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
      {items.map((item) => (
        <div
          key={item.id}
          style={{ border: '1px solid #f0f0f0', borderRadius: 6, padding: '8px 10px', background: '#fff' }}
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
            <div style={{ minWidth: 0 }}>
              <Text strong style={{ fontSize: 13 }}>{item.name}</Text>
              <div style={{ fontSize: 11, color: '#8c8c8c', marginTop: 2, wordBreak: 'break-all' }}>
                {item.source_file}
              </div>
            </div>
            <Button
              size="small"
              type="text"
              danger
              icon={<DeleteOutlined />}
              disabled={busy}
              onClick={() => onDelete(item.id)}
            />
          </div>
          <div style={{ marginTop: 4 }}>
            {(item.modes || ['reference']).map((mode) => (
              <Tag key={mode} color={mode === 'fill' ? 'purple' : 'cyan'} style={{ fontSize: 11, marginInlineEnd: 4 }}>
                {mode === 'fill' ? '可填充' : '可参考'}
              </Tag>
            ))}
          </div>
          {(item.sections || []).length > 0 && (
            <div style={{ fontSize: 11, color: '#595959', marginTop: 4 }}>
              章节：{(item.sections || []).slice(0, 4).join(' / ')}
            </div>
          )}
          {(item.columns || []).length > 0 && (
            <div style={{ fontSize: 11, color: '#595959', marginTop: 2, wordBreak: 'break-all' }}>
              表格列：{(item.columns || []).slice(0, 8).join('、')}
            </div>
          )}
        </div>
      ))}
    </div>
  )
}
