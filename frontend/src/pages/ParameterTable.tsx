import React, { useEffect, useRef, useState } from 'react'
import { Alert, Button, Card, Input, Modal, Select, Space, Table, Tabs, message } from 'antd'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { apiGet, apiPut } from '../api'
import { useProfiles } from '../context/ProfileContext'
import InputChanges, {
  changed,
  failure,
  filename,
  locationLabel,
  notifySaveFailure,
  useInputVersion,
} from '../components/InputChanges'
import PolicyFileEditor, { type PolicyDraft } from '../components/PolicyFileEditor'
import SeriesChartPanel, { type Series } from '../components/SeriesChartPanel'
import DataFiles from './DataFiles'
import './params/QuickChart.css'

export const fieldGroups: Record<string, string> = {
  设定人口: 'totalPop',
  '设定 GDP': 'GDP',
  排放与碳价: 'constraint,fixedTax',
  全球气候目标: 'target-value,target-type,tax-name,first-tax-year',
  技术成本: 'capital-overnight,OM-fixed,OM-var,input-cost',
  技术效率: 'efficiency',
  发电占比: 'share-of-sector-output',
}
type Row = {
  id: string
  field: string
  label: string
  value: string
  original: string
  specified: boolean
  unit?: string
  [k: string]: any
}
const regionLabel = (r?: string) => (r === 'SC' ? '四川 (SC)' : r === 'CQ' ? '重庆 (CQ)' : r)

/** GET /api/profiles/{pid}/parameter-series 的返回（B4 第 3 项，后端可能还没有） */
type ParamSeriesResponse = {
  field?: string
  label?: string
  unit?: string
  dims?: Record<string, any>
  points?: {
    year?: number | string
    value?: number | string | null
    original?: number | string | null
    specified?: boolean
  }[]
}

type RowChartState = { series: Series[]; loading: boolean; note?: string; title?: string; subtitle?: string }

/** 数值或 null（空串、非数字都当缺测） */
function toNumber(raw: unknown): number | null {
  if (raw == null) return null
  const text = String(raw).replace(/,/g, '').trim()
  if (!text) return null
  const value = Number(text)
  return Number.isFinite(value) ? value : null
}

/** 当前值与源文件原值不一样（改过的单元格用琥珀底 + 加粗） */
function rowChanged(row: Row): boolean {
  const now = toNumber(row.value)
  const orig = toNumber(row.original)
  if (now != null && orig != null) return now !== orig
  return String(row.value ?? '') !== String(row.original ?? '')
}

/** 图表小标题：地区 · 部门 · 子部门 · 技术（缺的不显示，重复的合并） */
function dimsTitle(dims?: Record<string, any>): string {
  const parts: string[] = []
  const push = (raw: unknown) => {
    const text = raw == null ? '' : String(raw).trim()
    if (text && parts[parts.length - 1] !== text) parts.push(text)
  }
  if (!dims) return ''
  push(dims.region)
  push(dims.supplysector ?? dims.sector)
  push(dims.subsector ?? dims.sector)
  push(dims.technology)
  return parts.join(' · ')
}

function rowDims(row: Row): Record<string, any> {
  return {
    region: row.region,
    supplysector: row.supplysector ?? row.sector,
    subsector: row.subsector ?? row.sector,
    technology: row.technology,
  }
}

/** 图表副标题：字段中文名 · 单位 */
function rowSubtitle(label?: string, unit?: string): string {
  return [label, unit].filter((t) => t != null && String(t).trim()).join(' · ')
}

/** 分组维度：除年份、编号、当前值、原值、是否指定之外的全部字段 */
const NOT_DIMENSION = new Set(['id', 'year', 'value', 'original', 'specified'])

function dimensionKey(row: Row): string {
  return Object.keys(row)
    .filter((k) => !NOT_DIMENSION.has(k) && row[k] != null && row[k] !== '')
    .sort()
    .map((k) => `${k}=${String(row[k])}`)
    .join('\u0001')
}

/** 后端没有 parameter-series 时的兜底：用当前已加载的行里除年份外维度相同的那些自己画 */
function seriesFromLoadedRows(rows: Row[], row: Row): Series[] {
  const key = dimensionKey(row)
  const points = rows
    .filter((r) => dimensionKey(r) === key)
    .map((r) => ({
      year: Number(r.year),
      value: toNumber(r.value),
      original: toNumber(r.original),
    }))
    .filter((p) => Number.isFinite(p.year))
    .sort((a, b) => a.year - b.year)
  if (!points.length) return []
  const changed = points.some((p) => p.original != null && p.original !== p.value)
  const series: Series[] = [
    { name: '当前值', points: points.map((p) => ({ year: p.year, value: p.value })) },
  ]
  if (changed) {
    series.unshift({
      name: '原值',
      points: points.map((p) => ({ year: p.year, value: p.original })),
      dashed: true,
    })
  }
  return series
}

/** 接口返回的年份点 → 两条线（改过的才有「原值」虚线） */
function seriesFromResponse(res: ParamSeriesResponse | undefined): Series[] {
  const points = Array.isArray(res?.points) ? res!.points! : []
  const rows = points
    .map((p) => ({
      year: Number(p?.year),
      value: toNumber(p?.value),
      original: toNumber(p?.original),
    }))
    .filter((p) => Number.isFinite(p.year))
    .sort((a, b) => a.year - b.year)
  if (!rows.length) return []
  const changed = rows.some((p) => p.original != null && p.original !== p.value)
  const series: Series[] = [
    { name: '当前值', points: rows.map((p) => ({ year: p.year, value: p.value })) },
  ]
  if (changed) {
    series.unshift({
      name: '原值',
      points: rows.map((p) => ({ year: p.year, value: p.original })),
      dashed: true,
    })
  }
  return series
}

export function ParameterGrid({
  pid,
  group = '',
  initialSource = '',
  initialQuery = '',
  onExpandFull,
}: {
  pid: string
  group?: string
  initialSource?: string
  initialQuery?: string
  onExpandFull?: (params: { source: string; query: string; group: string }) => void
}) {
  const [sources, setSources] = useState<string[]>([])
  const [source, setSource] = useState(initialSource)
  const [query, setQuery] = useState(initialQuery)
  const [draft, setDraft] = useState(initialQuery)
  const [offset, setOffset] = useState(0)
  const [data, setData] = useState<{ rows: Row[]; more: boolean; overrides: number }>()
  const [error, setError] = useState('')
  const [selection, setSelection] = useState<React.Key[]>([])
  const [editing, setEditing] = useState<Row[]>([])
  const [value, setValue] = useState('')
  const [busy, setBusy] = useState(false)
  const scanId = useRef(0)
  const [matches, setMatches] = useState<string[]>([])
  const [scanning, setScanning] = useState('')
  const [scanError, setScanError] = useState('')
  // §2.1.1 点一行 → 右侧画它随年份的变化
  const nav = useNavigate()
  const [picked, setPicked] = useState<Row | null>(null)
  const [chart, setChart] = useState<RowChartState>({ series: [], loading: false })
  const rowsRef = useRef<Row[]>([])
  // 当前值单元格：正在输入的草稿（按行 id）、保存中的行、刚保存的行（显示 1.6 s 的「✓ 已保存」）
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [savingId, setSavingId] = useState('')
  const [savedId, setSavedId] = useState('')
  const savedTimer = useRef(0)
  // Esc 取消时置上：随后触发的 blur 不要再提交
  const revertId = useRef('')
  // 保存成功后让右侧的图重新读一遍
  const [chartVersion, setChartVersion] = useState(0)
  useEffect(() => () => window.clearTimeout(savedTimer.current), [])
  useEffect(() => {
    setOffset(0)
    setScanning('')
    setMatches([])
    setScanError('')
    setPicked(null)
    return () => {
      ++scanId.current
    }
  }, [pid, group])
  useEffect(() => {
    setSource(initialSource)
    setOffset(0)
  }, [initialSource])
  useEffect(() => {
    setQuery(initialQuery)
    setDraft(initialQuery)
    setOffset(0)
  }, [initialQuery])
  const across = async () => {
    const id = ++scanId.current
    setMatches([])
    setScanError('')
    const q = draft.trim()
    for (const file of sources) {
      if (id !== scanId.current) return
      setScanning(filename(file))
      try {
        const result = await apiGet(`/api/profiles/${pid}/parameter-rows`, {
          source: file,
          query: q,
          fields: fieldGroups[group] || '',
          limit: 1,
        })
        if (id !== scanId.current) return
        if (result.rows.length) setMatches((prev) => [...prev, file])
      } catch (e) {
        if (id === scanId.current) setScanError(`${filename(file)} · ${failure(e)}`)
      }
    }
    if (id === scanId.current) setScanning('已查完')
  }
  const openMatch = (s: string) => {
    ++scanId.current
    setScanning('')
    setMatches([])
    setOffset(0)
    setQuery(draft.trim())
    setSource(s)
  }
  const [xml, setXml] = useState<PolicyDraft | null>(null)
  const version = useInputVersion()
  useEffect(() => {
    let live = true
    apiGet(`/api/profiles/${pid}/parameter-sources`, { fields: fieldGroups[group] || '' })
      .then((v: string[]) => {
        if (live) {
          setSources(v)
          setSource((s) => (v.includes(s) ? s : v[0] || ''))
        }
      })
      .catch((e) => {
        if (live) setError(failure(e))
      })
    return () => {
      live = false
    }
  }, [pid, group, version])
  // 换文件 / 换筛选 / 翻页 → 清空表格和选中行；只是重新读一遍（保存后、窗口回到前台）
  // 时保留当前内容，避免每改一个单元格整张表闪一下。
  const listKey = [pid, source, group, query, offset].join('\u0001')
  useEffect(() => {
    let live = true
    setError('')
    if (source)
      apiGet(`/api/profiles/${pid}/parameter-rows`, {
        source,
        query,
        fields: fieldGroups[group] || '',
        offset,
        limit: 30,
      })
        .then((v) => {
          if (!live) return
          setData(v)
          // 选中行换成本次读到的这一行（保存后显示的才是新值）
          setPicked((p) => (p ? v.rows.find((r: Row) => r.id === p.id) || null : null))
          // 丢掉不在本页的草稿，正在输入的行保留
          setDrafts((d) => {
            const ids = new Set(v.rows.map((r: Row) => r.id))
            const keep: Record<string, string> = {}
            let dropped = false
            for (const [id, text] of Object.entries(d)) {
              if (ids.has(id)) keep[id] = text
              else dropped = true
            }
            return dropped ? keep : d
          })
        })
        .catch((e) => {
          if (live) setError(failure(e))
        })
    return () => {
      live = false
    }
  }, [pid, source, group, query, offset, version])
  const listKeyRef = useRef(listKey)
  useEffect(() => {
    if (listKeyRef.current === listKey) return
    listKeyRef.current = listKey
    setData(undefined)
    setSelection([])
    setPicked(null)
  }, [listKey])
  rowsRef.current = data?.rows || []
  const pickedId = picked?.id || ''
  useEffect(() => {
    if (!pickedId || !source) {
      setChart({ series: [], loading: false })
      return
    }
    let live = true
    setChart({ series: [], loading: true })
    const row = () => rowsRef.current.find((r) => r.id === pickedId)
    apiGet<ParamSeriesResponse>(`/api/profiles/${pid}/parameter-series`, { source, row_id: pickedId })
      .then((res) => {
        if (!live) return
        const hit = row()
        setChart({
          series: seriesFromResponse(res),
          loading: false,
          title: dimsTitle(res?.dims) || (hit ? dimsTitle(rowDims(hit)) : ''),
          subtitle: rowSubtitle(res?.label ?? hit?.label, res?.unit ?? hit?.unit),
        })
      })
      .catch(() => {
        // 后端还没有 parameter-series（404 / 405）：用已加载的行自己画
        if (!live) return
        const hit = row()
        setChart({
          series: hit ? seriesFromLoadedRows(rowsRef.current, hit) : [],
          loading: false,
          note: '仅显示已加载的年份',
          title: hit ? dimsTitle(rowDims(hit)) : '',
          subtitle: rowSubtitle(hit?.label, hit?.unit),
        })
      })
    return () => {
      live = false
    }
  }, [pid, source, pickedId, chartVersion])
  const setCellDraft = (id: string, text: string) => setDrafts((d) => ({ ...d, [id]: text }))
  const dropDraft = (id: string) =>
    setDrafts((d) => {
      if (d[id] === undefined) return d
      const next = { ...d }
      delete next[id]
      return next
    })
  /** 当前值单元格：回车 / 失焦保存这一行（沿用批量修改的 PUT，只带这一行） */
  const commitCell = async (row: Row) => {
    if (revertId.current === row.id) {
      revertId.current = ''
      return
    }
    const text = drafts[row.id]
    if (text === undefined) return
    const next = toNumber(text)
    if (next == null) {
      message.warning('请输入数字')
      dropDraft(row.id)
      return
    }
    if (next === toNumber(row.value)) {
      dropDraft(row.id)
      return
    }
    const saved = String(next)
    // 保存期间显示规范化后的数字，不要闪回旧值
    setCellDraft(row.id, saved)
    setSavingId(row.id)
    try {
      await apiPut(`/api/profiles/${pid}/parameter-rows`, {
        source,
        updates: [{ id: row.id, before: row.value, value: saved }],
      })
      setData((d) =>
        d
          ? {
              ...d,
              rows: d.rows.map((r) => (r.id === row.id ? { ...r, value: saved, specified: true } : r)),
            }
          : d,
      )
      setPicked((p) => (p && p.id === row.id ? { ...p, value: saved, specified: true } : p))
      if (picked?.id === row.id) setChartVersion((v) => v + 1)
      setSavedId(row.id)
      window.clearTimeout(savedTimer.current)
      savedTimer.current = window.setTimeout(() => setSavedId(''), 1600)
      changed()
    } catch (e: any) {
      // 局域网写入（403）或有任务在跑（409）时提示原因，并退回原值
      notifySaveFailure(e)
    } finally {
      dropDraft(row.id)
      setSavingId((cur) => (cur === row.id ? '' : cur))
    }
  }
  const start = (r: Row[]) => {
    setEditing(r)
    setValue(r.length === 1 ? r[0].value : '')
  }
  const write = async (rows: Row[], v: string | null) => {
    setBusy(true)
    try {
      await apiPut(`/api/profiles/${pid}/parameter-rows`, {
        source,
        updates: rows.map((r) => ({ id: r.id, before: r.value, value: v })),
      })
      setEditing([])
      changed()
      message.success('已保存到当前情景')
    } catch (e) {
      notifySaveFailure(e)
    } finally {
      setBusy(false)
    }
  }
  const raw = async () => {
    try {
      const v = await apiGet(`/api/profiles/${pid}/parameter-source`, { source })
      setXml({ path: v.path, kind: v.kind, text: v.text, source: v.source, overlay: v.overlay })
    } catch (e) {
      message.error(failure(e))
    }
  }
  return (
    <Space direction="vertical" className="gs-param-grid" style={{ width: '100%' }}>
      <Space wrap>
        <Select
          aria-label="参数来源"
          showSearch
          placeholder="选择来源文件"
          style={{ width: 330 }}
          value={source || undefined}
          options={sources.map((s) => ({ value: s, label: filename(s), title: s }))}
          optionFilterProp="label"
          onChange={(s) => {
            setOffset(0)
            setSource(s)
          }}
        />
        <Input.Search
          aria-label="筛选参数"
          placeholder="地区、年份、技术、市场或参数"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onSearch={(q) => {
            setQuery(q)
            setOffset(0)
          }}
          allowClear
          style={{ width: 270 }}
        />
        <Button disabled={!draft.trim()} onClick={across}>
          跨文件查找
        </Button>
        {source && <Button onClick={raw}>查看源 XML</Button>}
        {onExpandFull && (
          <Button type="link" onClick={() => onExpandFull({ source, query, group })}>
            在 ② 参数与数据中展开完整视图 →
          </Button>
        )}
      </Space>
      {scanning && (
        <Space wrap>
          <span>
            {scanning} · {matches.length} 个来源匹配
          </span>
          <Button
            size="small"
            onClick={() => {
              ++scanId.current
              setScanning('')
              setMatches([])
            }}
          >
            结束查找
          </Button>
          {matches.map((s) => (
            <Button key={s} size="small" onClick={() => openMatch(s)}>
              <span className="gs-mono">{filename(s)}</span>
            </Button>
          ))}
        </Space>
      )}
      {scanError && <Alert type="warning" message={scanError} />}
      {error && <Alert type="warning" message={error} />}
      <div className="gs-quickchart">
        <div className="gs-quickchart__main">
          <Table
            className="gs-param-tbl"
            size="small"
            rowKey="id"
            dataSource={data?.rows || []}
            loading={!!source && !data && !error}
            pagination={false}
            locale={{ emptyText: '当前筛选下没有参数' }}
            scroll={{ x: 'max-content' }}
            rowSelection={{ selectedRowKeys: selection, onChange: setSelection }}
            rowClassName={(r) => (picked && r.id === picked.id ? 'gs-quickchart__row--picked' : '')}
            onRow={(r) => ({
              onClick: (e) => {
                // 勾选框、按钮和输入框不算「点行」
                const target = e.target as HTMLElement
                if (target?.closest && target.closest('button, a, input, label, .ant-table-selection-column')) return
                setPicked(r)
              },
            })}
            columns={[
              {
                title: '地区 / 市场',
                render: (_, r) => [regionLabel(r.region), r.market && `市场 ${r.market}`].filter(Boolean).join(' · ') || '—',
              },
              {
                title: '部门 / 技术 / 政策',
                render: (_, r) => [r.sector, r.technology, r.input, r.policy].filter(Boolean).join(' · ') || '—',
              },
              { title: '参数', dataIndex: 'label' },
              { title: '年份', dataIndex: 'year', align: 'right', className: 'gs-num' },
              {
                title: '当前值',
                align: 'right',
                onCell: () => ({ className: 'gs-param-cell-td' }),
                render: (_, r) => (
                  <span className="gs-param-cellwrap" title={`原值：${r.original ?? '—'}`}>
                    {savedId === r.id && <span className="gs-param-cellwrap__saved">✓ 已保存</span>}
                    <input
                      className={'gs-param-cell' + (rowChanged(r) ? ' gs-param-cell--changed' : '')}
                      inputMode="decimal"
                      autoComplete="off"
                      spellCheck={false}
                      aria-label={`${locationLabel(r)} 当前值`}
                      value={drafts[r.id] === undefined ? String(r.value ?? '') : drafts[r.id]}
                      disabled={savingId === r.id}
                      onClick={(e) => {
                        // 点单元格不算勾选，只把这一行交给右侧的图
                        e.stopPropagation()
                        setPicked(r)
                      }}
                      onChange={(e) => setCellDraft(r.id, e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') {
                          e.preventDefault()
                          e.currentTarget.blur()
                        } else if (e.key === 'Escape') {
                          e.preventDefault()
                          revertId.current = r.id
                          dropDraft(r.id)
                          e.currentTarget.blur()
                        }
                      }}
                      onBlur={() => commitCell(r)}
                    />
                    {r.unit && <span className="gs-param-cellwrap__unit">{r.unit}</span>}
                  </span>
                ),
              },
              {
                title: '',
                align: 'right',
                render: (_, r) => (
                  <Space>
                    <Button size="small" onClick={() => start([r])}>
                      编辑
                    </Button>
                    {r.specified && (
                      <Button size="small" onClick={() => write([r], null)}>
                        随源数据更新
                      </Button>
                    )}
                  </Space>
                ),
              },
            ]}
          />
          <p className="gs-quickchart__hint">
            点「当前值」直接输入数字，回车保存、Esc 取消；要一次改多行，勾选后用批量修改。点任一行可在右侧看它随年份的变化
          </p>
        </div>
        <aside className="gs-quickchart__aside" aria-label="所选参数的年份变化">
          <SeriesChartPanel
            sticky
            title={picked ? chart.title || dimsTitle(rowDims(picked)) : undefined}
            subtitle={picked ? chart.subtitle || rowSubtitle(picked.label, picked.unit) : undefined}
            series={chart.series}
            loading={chart.loading}
            note={chart.note}
            footer={
              picked && source ? (
                <button
                  type="button"
                  className="gs-linkbtn"
                  onClick={() =>
                    nav(`/parameters?view=quick&tab=raw-xml&file=${encodeURIComponent(source)}`)
                  }
                >
                  在原始 XML 中查看
                </button>
              ) : undefined
            }
          />
        </aside>
      </div>
      <Space wrap>
        {!!data?.overrides && (
          <Button
            onClick={() =>
              Modal.confirm({
                title: `清除 ${filename(source)} 的 ${data.overrides} 项指定值？`,
                okText: '恢复随源数据更新',
                onOk: async () => {
                  try {
                    await apiPut(`/api/profiles/${pid}/parameter-rows`, { source, clear: true })
                    changed()
                  } catch (e) {
                    notifySaveFailure(e)
                  }
                },
              })
            }
          >
            清除此文件指定值
          </Button>
        )}
        <Button
          disabled={!selection.length}
          onClick={() => start((data?.rows || []).filter((r) => selection.includes(r.id)))}
        >
          修改所选 {selection.length || ''} 项
        </Button>
        <Button disabled={!offset} onClick={() => setOffset(offset - 30)}>
          上一页
        </Button>
        <Button disabled={!data?.more} onClick={() => setOffset(offset + 30)}>
          下一页
        </Button>
      </Space>
      <Modal
        open={editing.length > 0}
        title={editing.length === 1 ? locationLabel(editing[0]) : `批量修改 ${editing.length} 项`}
        onCancel={() => setEditing([])}
        confirmLoading={busy}
        onOk={() => write(editing, value)}
        okText="保存指定值"
        okButtonProps={{ disabled: !value.trim() }}
      >
        <Input aria-label="指定值" value={value} onChange={(e) => setValue(e.target.value)} />
      </Modal>
      {xml && (
        <PolicyFileEditor
          profileId={pid}
          file={xml}
          close={() => setXml(null)}
          saved={async () => {
            setXml(null)
            changed()
          }}
          rawSource={source}
        />
      )}
    </Space>
  )
}
export default function ParameterTable() {
  const { activeId } = useProfiles()
  const [params] = useSearchParams()
  return activeId ? (
    <div key={activeId} className="gs-param-page">
      <h2 className="gs-page__title">统一参数表</h2>
      <InputChanges pid={activeId} />
      <Card>
        <Tabs
          defaultActiveKey={params.has('file') ? 'csv' : 'xml'}
          items={[
            {
              key: 'xml',
              label: '当前模型参数',
              children: (
                <ParameterGrid
                  pid={activeId}
                  group={params.get('group') || ''}
                  initialSource={params.get('source') || ''}
                  initialQuery={params.get('query') || ''}
                />
              ),
            },
            { key: 'csv', label: '源数据表', children: <DataFiles /> },
          ]}
        />
      </Card>
    </div>
  ) : (
    <Alert message="请先选择情景" />
  )
}
