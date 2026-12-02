import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Alert, Button, Card, Modal, Radio, Select, Space, Tag, Typography, message } from 'antd'
import { apiPost, apiPut } from '../api'
import { changed } from './InputChanges'
import type { ProvincialCoverage } from '../types'

const { Text } = Typography

const EMPTY_COUNTS = { expected: 0, direct: 0, indirect: 0, covered: 0, missing: 0, uncertain: 0 }

function detailText(error: any, fallback: string) {
  const detail = error?.response?.data?.detail
  if (typeof detail === 'string') return detail
  if (detail?.message) return String(detail.message)
  return error?.message || fallback
}

export default function ProvincialCoveragePanel({
  profileId,
  config,
  setConfig,
  coverage,
  refreshPolicies,
}: {
  profileId: string
  config: any
  setConfig: React.Dispatch<React.SetStateAction<any>>
  coverage?: ProvincialCoverage | null
  refreshPolicies: () => Promise<void>
}) {
  const [mode, setMode] = useState<'custom' | 'national_uniform'>('custom')
  const [startYear, setStartYear] = useState<number | undefined>()
  const [preview, setPreview] = useState<ProvincialCoverage | null>(null)
  const [loading, setLoading] = useState(false)
  const [applying, setApplying] = useState(false)
  const [modalOpen, setModalOpen] = useState(false)
  const [checkedSignature, setCheckedSignature] = useState('')
  const touched = useRef(false)
  const autoLoaded = useRef(false)

  const signature = useMemo(
    () => JSON.stringify([config.components, config.files, config.bools, config.ints]),
    [config.components, config.files, config.bools, config.ints],
  )

  useEffect(() => {
    if (touched.current) return
    if (coverage?.mode) setMode(coverage.mode)
    if (coverage?.target_year) setStartYear(coverage.target_year)
  }, [coverage?.mode, coverage?.target_year])

  const loadPreview = async (nextMode = mode, nextYear = startYear) => {
    setLoading(true)
    try {
      const result = await apiPost<ProvincialCoverage>(
        `/api/profiles/${profileId}/provincial-coverage/preview`,
        { config, mode: nextMode, start_year: nextYear },
      )
      setPreview(result)
      setCheckedSignature(signature)
      if (result.target_year) setStartYear(result.target_year)
      if (!touched.current) {
        setMode(result.mode || nextMode)
      }
      return result
    } catch (error: any) {
      message.error(detailText(error, '省级覆盖检查失败'))
      return null
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    if (!coverage?.applicable || autoLoaded.current) return
    autoLoaded.current = true
    void loadPreview(coverage.mode || 'custom', coverage.target_year)
    // The explicit check runs once when the panel becomes applicable. Later
    // edits are marked stale instead of triggering a scan on every UI refresh.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [coverage?.applicable])

  if (!coverage?.applicable) return null

  const stale = !!preview && !!checkedSignature && checkedSignature !== signature
  const active = stale && coverage?.assessed ? coverage : preview || coverage
  const counts = active?.counts || EMPTY_COUNTS
  const targetYear = active?.target_year || coverage.target_year || startYear || 2025
  const options = active?.start_year_options || coverage.start_year_options || [2025]
  const locked = active?.start_year_locked ?? coverage.start_year_locked ?? options.length === 1
  const missing = active?.missing || []
  const unknown = active?.unknown || []
  const sourceLabel = preview?.source?.label || coverage.source?.label || ''

  const changeMode = async (value: 'custom' | 'national_uniform') => {
    touched.current = true
    setMode(value)
    setPreview(null)
    setCheckedSignature('')
    try {
      await apiPut(`/api/profiles/${profileId}/provincial-coverage`, {
        mode: value,
        start_year: startYear,
      })
      changed()
      await loadPreview(value, startYear)
    } catch (error: any) {
      message.error(detailText(error, '保存省级覆盖模式失败'))
    }
  }

  const changeYear = async (value: number) => {
    touched.current = true
    setStartYear(value)
    setPreview(null)
    setCheckedSignature('')
    try {
      await apiPut(`/api/profiles/${profileId}/provincial-coverage`, {
        mode,
        start_year: value,
      })
      changed()
      await loadPreview(mode, value)
    } catch (error: any) {
      message.error(detailText(error, '保存起始年失败'))
    }
  }

  const openPreview = async () => {
    if (!preview || stale) {
      const result = await loadPreview(mode, startYear)
      if (!result) return
    }
    setModalOpen(true)
  }

  const apply = async () => {
    setApplying(true)
    try {
      const result = await apiPost<any>(`/api/profiles/${profileId}/provincial-coverage/apply`, {
        config,
        revision: config.revision,
        mode,
        start_year: preview?.target_year || startYear,
      })
      if (result?.applied && result.component) {
        setConfig((current: any) => ({
          ...current,
          components: [...current.components, result.component],
          revision: result.revision,
        }))
        message.success(result.message || '已加入当前情景（实验候选，尚未经真实运行验证）')
        setModalOpen(false)
        changed()
        await refreshPolicies()
      } else {
        message.info(
          result?.message ||
            (result?.reason === 'already_covered'
              ? '当前省级覆盖已完整，无需再加入连接。'
              : '当前没有需要加入的省级连接。'),
        )
        setModalOpen(false)
      }
    } catch (error: any) {
      message.error(detailText(error, '加入当前情景失败'))
    } finally {
      setApplying(false)
    }
  }

  return (
    <Card
      size="small"
      title={
        <Space wrap>
          <span>政策覆盖范围（省级 CO2 连接）</span>
          <Tag color="gold">实验候选</Tag>
          <Tag>{mode === 'national_uniform' ? '缺失将阻止运行' : '仅提醒'}</Tag>
        </Space>
      }
      extra={<Text type="secondary" style={{ fontSize: 12 }}>仅静态 XML 检查 · 不验证减排效果</Text>}
    >
      <Space direction="vertical" size={10} style={{ width: '100%' }}>
        <Alert
          type="info"
          showIcon
          message="依据本次生效文件逐省检查 CO2 → CO2_LTG 连接；已确认/预期/缺失/未知只说明静态政策连接，不代表模型实际价格传导或减排效果。"
        />
        <Space wrap size={[8, 6]}>
          <Tag color="green">已确认 {counts.direct}</Tag>
          <Tag color="cyan">预期 {counts.indirect}</Tag>
          <Tag color="red">缺失 {counts.missing}</Tag>
          <Tag color="orange">未知 {counts.uncertain}</Tag>
          <Tag>共 {preview?.province_count ?? coverage.province_count ?? counts.expected} 个省级地区</Tag>
          <Tag color="blue">{targetYear} 年起</Tag>
        </Space>
        <Text type="secondary" style={{ fontSize: 12 }}>
          适用范围：{sourceLabel ? `${sourceLabel.split(/[\\/]/).pop()} · ` : ''}
          中国省级地区 · 目标市场 CO2_LTG · {targetYear} 年。
          {locked ? ` 目标文件/标准连接只支持 ${options[0]} 起，其他起始年已禁用生成。` : ''}
        </Text>
        <Space wrap align="center">
          <Text strong>研究假设模式：</Text>
          <Radio.Group value={mode} onChange={(event) => void changeMode(event.target.value)}>
            <Radio.Button value="custom">自定义 / 试点（仅提醒）</Radio.Button>
            <Radio.Button value="national_uniform">全国统一省级能源CO2碳价</Radio.Button>
          </Radio.Group>
          <Text strong>起始年：</Text>
          <Select
            style={{ width: 120 }}
            value={startYear || targetYear}
            disabled={locked || loading}
            onChange={(value) => void changeYear(value)}
            options={options.map((year) => ({ value: year, label: `${year} 年起` }))}
          />
        </Space>
        {mode === 'custom' ? (
          <Alert
            type="warning"
            showIcon
            message="当前为自定义 / 试点模式：省级缺失只提醒、不强制 31 省，也不会阻止 /run。若研究假设是全国统一省级能源碳价，请明确切换模式并生成连接。"
          />
        ) : (
          <Alert
            type={missing.length ? 'error' : 'success'}
            showIcon
            message={
              missing.length
                ? `已明确选择全国统一省级能源CO2碳价：${missing.length} 个已确认缺失地区将阻止保存配置和 /run，直到加入省级连接或改回提醒模式。`
                : '全国统一省级能源CO2碳价模式：当前没有已确认缺失的省级地区。'
            }
          />
        )}
        {unknown.length > 0 && (
          <Alert
            type="warning"
            showIcon
            message={`${unknown.length} 个地区无法确认（未知不等同于缺失，不会阻止运行）：${unknown.slice(0, 12).join('、')}${unknown.length > 12 ? '…' : ''}`}
          />
        )}
        {stale && (
          <Alert
            type="warning"
            showIcon
            message="配置已更改，下面的覆盖结果来自上一次检查。点击“重新检查”后再预览或加入。"
          />
        )}
        <Space wrap>
          <Button loading={loading} onClick={() => void loadPreview(mode, startYear)}>
            重新检查
          </Button>
          <Button type="primary" loading={loading} onClick={() => void openPreview()}>
            预览 {targetYear} 省级连接
          </Button>
        </Space>
      </Space>

      <Modal
        open={modalOpen}
        width={880}
        title={`预览 ${targetYear} 省级连接（实验候选）`}
        onCancel={() => setModalOpen(false)}
        footer={[
          <Button key="cancel" onClick={() => setModalOpen(false)}>取消</Button>,
          <Button
            key="apply"
            type="primary"
            loading={applying}
            disabled={!preview?.preview_xml || stale}
            onClick={() => void apply()}
          >
            加入当前情景
          </Button>,
        ]}
      >
        <Space direction="vertical" size={10} style={{ width: '100%' }}>
          <Alert
            type="warning"
            showIcon
            message="实验候选：不会自动应用，也不修改 GCAM 安装目录；加入后仅写当前 Profile 的覆盖文件。省级连接尚未经真实 GCAM 运行验证，不声称减排效果成立。"
          />
          <Space wrap>
            <Tag color="green">已确认 {counts.direct}</Tag>
            <Tag color="cyan">预期 {counts.indirect}</Tag>
            <Tag color="red">缺失 {counts.missing}</Tag>
            <Tag color="orange">未知 {counts.uncertain}</Tag>
            <Tag>{preview?.preview_filename || `${targetYear} 省级连接`}</Tag>
          </Space>
          {preview?.preview_xml ? (
            <pre
              style={{
                maxHeight: 380,
                overflow: 'auto',
                fontSize: 12,
                background: '#f8fafc',
                border: '1px solid #e2e8f0',
                borderRadius: 6,
                padding: 12,
                margin: 0,
              }}
            >
              {preview.preview_xml}
            </pre>
          ) : (
            <Alert
              type="success"
              showIcon
              message={loading ? '正在生成预览…' : '当前没有需要生成的新省级连接。'}
            />
          )}
          {(preview?.generation_notes || []).length > 0 && (
            <Alert
              type="info"
              showIcon
              message="生成说明"
              description={
                <ul style={{ margin: 0, paddingInlineStart: 18 }}>
                  {preview?.generation_notes?.map((note, index) => <li key={index}>{note}</li>)}
                </ul>
              }
            />
          )}
        </Space>
      </Modal>
    </Card>
  )
}
