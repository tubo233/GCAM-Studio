import React, { useEffect, useMemo, useState } from 'react'
import { Modal, Select, Spin, Table, Tooltip } from 'antd'
import { apiGet } from '../../api'
import { CorrectionItem } from '../../components/AgentAssetLists'
import { isMissingEndpoint, serverError } from './sessions'
import { reasonBreakdown, unmatchedReason } from './correctionReasons'
import { cleanText, fmtLocalTime, fmtNum, fmtSignedPct } from './format'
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
  /** 未匹配时的原因代码（B7），见 correctionReasons.ts */
  reason?: string | null
  /** 模型值取自哪份已归档结果（B7-fix） */
  source_result_name?: string | null
  source_created_at?: string | null
}

type PreviewData = {
  total?: number
  matched?: number
  unmatched?: number
  /** 明细最多 2000 行；统计（total / matched / unmatched）始终按全部行算 */
  rows?: PreviewRow[]
  truncated?: boolean
  /** 读不了的已归档结果文件（已跳过） */
  issues?: { result_id?: string; code?: string; detail?: string }[]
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

/** 明细最多 2000 行（校正集本身的行数不设上限），一次全画出来会卡住页面，按页显示。 */
const PAGE_SIZE = 100

function pageOptions(count: number) {
  if (count <= PAGE_SIZE) return false as const
  return {
    pageSize: PAGE_SIZE,
    size: 'small' as const,
    showSizeChanger: false,
    showTotal: (total: number, [from, to]: [number, number]) =>
      `第 ${from.toLocaleString('en-US')}–${to.toLocaleString('en-US')} 行 · 共 ${total.toLocaleString('en-US')} 行`,
  }
}

const MISSING_PREVIEW_NOTE = '需要后端 0.3 才能对比模型预测值'
const NO_RUN_NOTE = '还没有可以对比的运行。下面先列出校正集本身的数据。'
const RUN_NO_DB_HINT = '请换一个正常算完、有结果库的运行。'
const RUN_NO_QUERY_HINT = '可以换一个运行，或先在结果页对这个运行做一次查询。'

/**
 * 这个运行没法对比时给的建议（B7-fix 的三个代码）：
 * run_results_missing（运行没有结果库）、no_archived_results（有结果库但还没做过查询）、
 * results_unavailable（有结果但这次运行的结果不能用于诊断，比如没正常算完）。
 */
function unavailableHint(code: string): string {
  if (code === 'run_results_missing' || code === 'results_unavailable') return RUN_NO_DB_HINT
  if (code === 'no_archived_results') return RUN_NO_QUERY_HINT
  return ''
}

function runLabel(run: RunInfo): string {
  const name = cleanText(run.scenario_name || run.run_id)
  const when = run.created_at ? ` · ${fmtLocalTime(run.created_at)}` : ''
  const noDb = run.results_available === false ? ' · 无结果库' : ''
  return `${name}${when}${noDb}`
}

/**
 * 校正集预览（§8.4）：选一个运行，看「可替换 N / M」，以及模型预测值与真实值的差异。
 * 对比只读该运行已归档的查询结果。这个运行没法对比时（后端说明原因，如没有已归档结果），
 * 显示原因并退回校正集本身的数据行；旧后端没有预览接口时同样退回。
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
  /** 退回校正集数据或出错时，给用户看的原因 */
  const [note, setNote] = useState('')

  const itemId = item?.id || ''

  // 打开时载入运行列表，默认最近一次成功运行
  useEffect(() => {
    // 关闭时清掉「运行列表已就绪」，免得下次打开先用上一次的运行多发一次预览请求
    if (!open || !itemId) {
      setRunsReady(false)
      return
    }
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

  // 运行变化后取预览；这个运行没法对比时退回校正集数据
  useEffect(() => {
    if (!open || !itemId || !runsReady) return
    let alive = true
    setState('loading')
    setNote('')
    const loadDetail = async (fallbackNote: string, endpointMayBeMissing: boolean) => {
      try {
        const plain = await apiGet<CorrectionDetail>(`/api/agent/corrections/${encodeURIComponent(itemId)}`)
        if (!alive) return
        setDetail(plain && typeof plain === 'object' ? plain : null)
        setNote(fallbackNote)
        setState('fallback')
      } catch (err) {
        if (!alive) return
        const known = serverError(err)
        if (known) {
          setNote(known.detail)
          setState('error')
          return
        }
        setState(endpointMayBeMissing && isMissingEndpoint(err) ? 'unavailable' : 'error')
      }
    }
    const load = async () => {
      // 预览必须指定运行（run_id 必填）；一个运行都没有时直接看校正集本身
      if (!runId) {
        await loadDetail(NO_RUN_NOTE, true)
        return
      }
      try {
        const data = await apiGet<PreviewData>(`/api/agent/corrections/${encodeURIComponent(itemId)}/preview`, {
          run_id: runId,
        })
        if (!alive) return
        setPreview(data && typeof data === 'object' ? data : {})
        setState('preview')
        return
      } catch (err) {
        if (!alive) return
        const known = serverError(err)
        if (known?.code === 'correction_not_found') {
          setNote(known.detail)
          setState('error')
          return
        }
        if (known) {
          // 如「该运行没有已归档的查询结果」：说明原因、给出建议，再列校正集本身的数据
          const hint = unavailableHint(known.code)
          await loadDetail(`${known.detail}${hint}下面先列出校正集本身的数据。`, false)
          return
        }
        if (isMissingEndpoint(err)) {
          await loadDetail(MISSING_PREVIEW_NOTE, true)
          return
        }
        setState('error')
      }
    }
    void load()
    return () => { alive = false }
  }, [open, itemId, runsReady, runId, runs])

  const runOptions = useMemo(() => runs.map((run) => ({ value: run.run_id, label: runLabel(run) })), [runs])

  // 行没有唯一 id（校正集里允许重复行），按位置给一个稳定 key
  const previewRows = useMemo(() => (preview?.rows || []).map((row, index) => ({ ...row, key: index })), [preview])
  const fallbackRows = useMemo(() => (detail?.rows || []).map((row, index) => ({ ...row, key: index })), [detail])
  const total = Number(preview?.total ?? previewRows.length)
  const matched = Number(preview?.matched ?? previewRows.filter((row) => row.matched).length)
  const unmatched = Number(preview?.unmatched ?? Math.max(0, total - matched))
  const truncated = Boolean(preview?.truncated) || previewRows.length < total
  // 原因分布只在明细是全量时给出，免得只按前 2000 行算出误导的数字
  const breakdown = unmatched > 0 && !truncated ? reasonBreakdown(previewRows) : ''
  const skippedResults = (preview?.issues || []).length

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
              {unmatched > 0 && (
                <span className="gsagt-preview__unmatched">
                  {' · '}{unmatched.toLocaleString('en-US')} 个未匹配{breakdown ? `（${breakdown}）` : ''}
                </span>
              )}
            </p>
            {(truncated || skippedResults > 0) && (
              <p className="gsagt-preview__hint">
                {truncated && `明细只列前 ${previewRows.length.toLocaleString('en-US')} 行，上面的统计按全部 ${total.toLocaleString('en-US')} 行计算。`}
                {skippedResults > 0 && `有 ${skippedResults} 份已归档结果的文件缺失或无法解析，已跳过。`}
              </p>
            )}
            <Table<PreviewRow & { key: number }>
              size="small"
              dataSource={previewRows}
              pagination={pageOptions(previewRows.length)}
              scroll={{ y: 420 }}
              locale={{ emptyText: '这次运行里没有可以匹配的项' }}
              columns={[
                { title: '指标', dataIndex: 'metric', render: (value) => cleanText(value || '—') },
                { title: '地区', dataIndex: 'region', width: 76, render: (value) => cleanText(value || '—') },
                { title: '年份', dataIndex: 'year', width: 64, render: (value) => (value == null || value === '' ? '—' : String(value)) },
                { title: '单位', dataIndex: 'unit', width: 84, render: (value) => cleanText(value || '—') },
                {
                  title: '模型预测',
                  dataIndex: 'model',
                  width: 110,
                  align: 'right',
                  render: (value, row) => {
                    // 悬停说明模型值取自哪份已归档结果：「来自 查询 1 条 · 2026-11-11 17:12」
                    const from = [cleanText(row.source_result_name || ''), fmtLocalTime(row.source_created_at)]
                      .filter(Boolean)
                      .join(' · ')
                    if (!from || value == null) return fmtNum(value)
                    return (
                      <Tooltip title={`来自 ${from}`}>
                        <span className="gsagt-preview__src" tabIndex={0}>
                          {fmtNum(value)}
                        </span>
                      </Tooltip>
                    )
                  },
                },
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
                  title: '匹配情况',
                  dataIndex: 'matched',
                  width: 132,
                  render: (value, row) => {
                    if (value) return <span className="gs-chip gs-chip--ok">已匹配</span>
                    const why = unmatchedReason(row.reason)
                    const body = (
                      <span className="gsagt-preview__why" tabIndex={why ? 0 : undefined}>
                        <span className="gs-chip gs-chip--muted">未匹配</span>
                        {why?.label && <span className="gsagt-preview__why-label">{why.label}</span>}
                      </span>
                    )
                    return why ? <Tooltip title={why.detail}>{body}</Tooltip> : body
                  },
                },
              ]}
            />
          </>
        )}

        {(state === 'fallback' || state === 'unavailable') && (
          <>
            <p className="gsagt-empty">{note || MISSING_PREVIEW_NOTE}</p>
            {fallbackRows.length > 0 ? (
              <Table
                size="small"
                dataSource={fallbackRows}
                pagination={pageOptions(fallbackRows.length)}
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
          <p className="gsagt-empty">{note || '读取校正预览失败，请稍后重试。'}</p>
        )}
      </div>
    </Modal>
  )
}
