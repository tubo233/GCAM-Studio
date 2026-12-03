import React, { useEffect, useMemo, useState } from 'react'
import { Modal, Select, Spin, Table } from 'antd'
import { apiGet } from '../../api'
import { CorrectionItem } from '../../components/AgentAssetLists'
import { isMissingEndpoint } from './sessions'
import { cleanText, fmtNum, fmtSignedPct } from './format'
import type { RunInfo } from '../../types'

type PreviewRow = {
  metric?: string
  region?: string
  year?: number | string
  unit?: string
  actual?: number | null
  model?: number | null
  diff_pct?: number | null
  matched?: boolean
}

type PreviewData = {
  total?: number
  matched?: number
  unmatched?: number
  rows?: PreviewRow[]
}

type CorrectionDetail = {
  id?: string
  name?: string
  coverage?: { metrics?: number; regions?: number; years?: number[] }
  rows?: {
    metric?: string
    region?: string
    year?: number | string
    value?: number | null
    unit?: string
    source?: string
  }[]
}

const SUCCESS_STATUS = new Set(['success', 'succeeded', 'completed', 'complete'])

const MISSING_PREVIEW_NOTE = '需要后端 0.3 才能对比模型预测值'

function runLabel(run: RunInfo): string {
  const name = cleanText(run.scenario_name || run.run_id)
  const when = run.created_at ? ` · ${String(run.created_at).replace('T', ' ').slice(0, 16)}` : ''
  return `${name}${when}`
}

/**
 * 校正集预览（§8.4）：选一个运行，看「可替换 N / M」，以及模型预测值与真实值的差异。
 * 预览接口还没上线时（404）退回校正集本身的数据行。
 */
export default function CorrectionPreviewModal({
  open, item, onClose,
}: {
  open: boolean
  item: CorrectionItem | null
  onClose: () => void
}) {
  const [runs, setRuns] = useState<RunInfo[]>([])
  const [runsReady, setRunsReady] = useState(false)
  const [runId, setRunId] = useState('')
  const [state, setState] = useState<'idle' | 'loading' | 'preview' | 'fallback' | 'unavailable' | 'error'>('idle')
  const [preview, setPreview] = useState<PreviewData | null>(null)
  const [detail, setDetail] = useState<CorrectionDetail | null>(null)

  const itemId = item?.id || ''

  // 打开时载入运行列表，默认最近一次成功运行
  useEffect(() => {
    if (!open || !itemId) return
    let alive = true
    setRunsReady(false)
    setRunId('')
    setPreview(null)
    setDetail(null)
    setState('idle')
    apiGet<RunInfo[]>('/api/runs')
      .then((list) => {
        if (!alive) return
        const all = Array.isArray(list) ? list : []
        setRuns(all)
        const successful = all.find((run) => SUCCESS_STATUS.has(String(run.status || '').toLowerCase()) && run.results_available !== false)
        setRunId((successful || all[0])?.run_id || '')
      })
      .catch(() => {
        if (alive) setRuns([])
      })
      .finally(() => {
        if (alive) setRunsReady(true)
      })
    return () => { alive = false }
  }, [open, itemId])

  // 运行变化后取预览；404 时退回校正集数据
  useEffect(() => {
    if (!open || !itemId || !runsReady) return
    let alive = true
    setState('loading')
    const load = async () => {
      try {
        const data = await apiGet<PreviewData>(`/api/agent/corrections/${encodeURIComponent(itemId)}/preview`, {
          run_id: runId || undefined,
        })
        if (!alive) return
        setPreview(data && typeof data === 'object' ? data : {})
        setState('preview')
        return
      } catch (err) {
        if (!alive) return
        if (!isMissingEndpoint(err)) {
          setState('error')
          return
        }
      }
      try {
        const plain = await apiGet<CorrectionDetail>(`/api/agent/corrections/${encodeURIComponent(itemId)}`)
        if (!alive) return
        setDetail(plain && typeof plain === 'object' ? plain : null)
        setState('fallback')
      } catch (err) {
        if (!alive) return
        setState(isMissingEndpoint(err) ? 'unavailable' : 'error')
      }
    }
    void load()
    return () => { alive = false }
  }, [open, itemId, runsReady, runId])

  const runOptions = useMemo(() => runs.map((run) => ({ value: run.run_id, label: runLabel(run) })), [runs])

  const previewRows = preview?.rows || []
  const fallbackRows = detail?.rows || []
  const total = Number(preview?.total ?? previewRows.length)
  const matched = Number(preview?.matched ?? previewRows.filter((row) => row.matched).length)
  const unmatched = Number(preview?.unmatched ?? Math.max(0, total - matched))

  return (
    <Modal
      open={open}
      title={`校正效果预览${item ? ` · ${cleanText(item.name)}` : ''}`}
      width={900}
      footer={null}
      onCancel={onClose}
      destroyOnHidden
    >
      <div className="gsagt-preview">
        <div className="gsagt-preview__top">
          <span className="gsagt-preview__label">对比运行</span>
          <Select
            className="gsagt-preview__run"
            value={runId || undefined}
            onChange={setRunId}
            loading={!runsReady}
            disabled={!runs.length}
            placeholder={runsReady ? '没有可对比的运行' : '正在读取运行列表…'}
            options={runOptions}
            popupMatchSelectWidth={false}
            showSearch
            optionFilterProp="label"
          />
          <span className="gsagt-preview__hint">默认最近一次成功运行；预览只读，不写任何模型或结果文件。</span>
        </div>

        {state === 'loading' && (
          <div className="gsagt-preview__loading">
            <Spin size="small" />
            <span>正在匹配该运行的结果…</span>
          </div>
        )}

        {state === 'preview' && (
          <>
            <p className="gsagt-preview__summary">
              可替换 <b>{matched.toLocaleString('en-US')}</b> / <b>{total.toLocaleString('en-US')}</b>
              <span className="gsagt-preview__unmatched"> · {unmatched.toLocaleString('en-US')} 个在结果中找不到对应项</span>
            </p>
            <Table<PreviewRow>
              size="small"
              rowKey={(row, index) => `${row.metric || ''}-${row.region || ''}-${row.year || ''}-${index}`}
              dataSource={previewRows}
              pagination={false}
              scroll={{ y: 420 }}
              locale={{ emptyText: '这次运行里没有可以匹配的项' }}
              columns={[
                { title: '指标', dataIndex: 'metric', render: (value) => cleanText(value || '—') },
                { title: '地区', dataIndex: 'region', width: 90, render: (value) => cleanText(value || '—') },
                { title: '年份', dataIndex: 'year', width: 80, render: (value) => (value == null || value === '' ? '—' : String(value)) },
                { title: '单位', dataIndex: 'unit', width: 90, render: (value) => cleanText(value || '—') },
                { title: '模型预测', dataIndex: 'model', width: 110, align: 'right', render: (value) => fmtNum(value) },
                { title: '真实值', dataIndex: 'actual', width: 110, align: 'right', render: (value) => fmtNum(value) },
                {
                  title: '差异 %',
                  dataIndex: 'diff_pct',
                  width: 96,
                  align: 'right',
                  render: (value) => {
                    const big = value != null && Number.isFinite(Number(value)) && Math.abs(Number(value)) > 20
                    return <span className={big ? 'gsagt-num--warn' : undefined}>{fmtSignedPct(value)}</span>
                  },
                },
                {
                  title: '是否匹配',
                  dataIndex: 'matched',
                  width: 104,
                  render: (value) => (
                    <span className={`gs-chip ${value ? 'gs-chip--ok' : 'gs-chip--muted'}`}>{value ? '已匹配' : '未匹配'}</span>
                  ),
                },
              ]}
            />
          </>
        )}

        {(state === 'fallback' || state === 'unavailable' || (state === 'idle' && runsReady && !runs.length)) && (
          <>
            <p className="gsagt-empty">{MISSING_PREVIEW_NOTE}</p>
            {fallbackRows.length > 0 ? (
              <Table
                size="small"
                rowKey={(row: any, index) => `${row.metric || ''}-${row.region || ''}-${row.year || ''}-${index}`}
                dataSource={fallbackRows}
                pagination={false}
                scroll={{ y: 420 }}
                columns={[
                  { title: '指标', dataIndex: 'metric', render: (value) => cleanText(value || '—') },
                  { title: '地区', dataIndex: 'region', width: 90, render: (value) => cleanText(value || '—') },
                  { title: '年份', dataIndex: 'year', width: 80, render: (value) => (value == null || value === '' ? '—' : String(value)) },
                  { title: '单位', dataIndex: 'unit', width: 90, render: (value) => cleanText(value || '—') },
                  { title: '真实值', dataIndex: 'value', width: 120, align: 'right', render: (value) => fmtNum(value) },
                  { title: '来源', dataIndex: 'source', render: (value) => cleanText(value || '—') },
                ]}
              />
            ) : (
              <p className="gsagt-empty">这个校正集还没有解析出数据行。</p>
            )}
          </>
        )}

        {state === 'error' && (
          <p className="gsagt-empty">读取校正预览失败，请稍后重试。</p>
        )}
      </div>
    </Modal>
  )
}
