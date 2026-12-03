import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Alert, Button, Card, Descriptions, Drawer, Dropdown, Empty, Input, InputNumber, List, Modal, Radio, Select, Space, Table, Tooltip, Typography, message,
} from 'antd'
import { DiffOutlined, DownOutlined, DownloadOutlined, EditOutlined, ReloadOutlined, SearchOutlined, UndoOutlined } from '@ant-design/icons'
import { changed } from '../components/InputChanges'
import { apiGet, apiPatch, apiPost, fmtSize } from '../api'
import { useProfiles } from '../context/ProfileContext'
import SeriesChartPanel, { type Series } from '../components/SeriesChartPanel'
import type { CatalogFile, FileInfo } from '../types'
import './params/QuickChart.css'

const { Title, Text } = Typography

type DataContext = { key: string; profileId: string; path: string; page: number; pageSize: number }

/** 数值或 null（空串、非数字都当缺测） */
function toNumber(raw: unknown): number | null {
  if (raw == null) return null
  const text = String(raw).replace(/,/g, '').trim()
  if (!text) return null
  const value = Number(text)
  return Number.isFinite(value) ? value : null
}

function cellText(row: string[] | undefined, columns: string[], name: string): string {
  if (!row) return ''
  const idx = columns.indexOf(name)
  return idx < 0 ? '' : String(row[idx] ?? '').trim()
}

/** 年份列名 → 公历年（"2015"、"X2015" 都认） */
function yearOf(name: string): number {
  return Number(String(name).replace(/[^\d]/g, ''))
}

type FileChart = { series: Series[]; title?: string; subtitle?: string; emptyHint?: string }

/**
 * §2.1.1 CSV 页签的画图数据（都在前端算）：
 * 宽表（有年份列）直接取该行的年份列；长表（有 year、value 列）把维度相同的已加载行合成一条线。
 */
function fileChart(info: FileInfo | null, rows: string[][], index: number | null): FileChart | null {
  if (!info || index == null || !rows[index]) return null
  const row = rows[index]
  const units = (info.units || '').trim()
  const yearColumns = info.year_columns || []
  if (yearColumns.length) {
    const points = yearColumns
      .map((column) => ({ year: yearOf(column), value: toNumber(cellText(row, info.columns, column)) }))
      .filter((point) => Number.isFinite(point.year) && point.year > 0)
      .sort((a, b) => a.year - b.year)
    const keys =
      info.key_columns && info.key_columns.length
        ? info.key_columns
        : info.columns.filter((column) => !yearColumns.includes(column)).slice(0, 3)
    return {
      series: [{ name: '当前值', points }],
      title: keys.map((column) => cellText(row, info.columns, column)).filter(Boolean).join(' · '),
      subtitle: units,
      emptyHint: '这一行没有可画的年份数值',
    }
  }
  const yearIdx = info.columns.findIndex((column) => column.trim().toLowerCase() === 'year')
  const valueIdx = info.columns.findIndex((column) => column.trim().toLowerCase() === 'value')
  if (yearIdx >= 0 && valueIdx >= 0) {
    const dimIdx = info.columns.map((_, i) => i).filter((i) => i !== yearIdx && i !== valueIdx)
    const keyOf = (cells: string[]) => dimIdx.map((i) => String(cells[i] ?? '').trim()).join('\u0001')
    const key = keyOf(row)
    const points = rows
      .filter((cells) => keyOf(cells) === key)
      .map((cells) => ({
        year: toNumber(cells[yearIdx]),
        value: toNumber(cells[valueIdx]),
      }))
      .filter((point) => point.year != null && Number.isFinite(point.year))
      .map((point) => ({ year: point.year as number, value: point.value }))
      .sort((a, b) => a.year - b.year)
    return {
      series: [{ name: '当前值', points }],
      title: dimIdx.map((i) => String(row[i] ?? '').trim()).filter(Boolean).join(' · '),
      subtitle: units,
      emptyHint: '这一行没有可画的年份数值',
    }
  }
  const keys =
    info.key_columns && info.key_columns.length ? info.key_columns : info.columns.slice(0, 3)
  return {
    series: [],
    title: keys.map((column) => cellText(row, info.columns, column)).filter(Boolean).join(' · '),
    subtitle: units,
    emptyHint: '这张表没有按年份排列的数值',
  }
}

function EditableCell({ value, onSave, disabled }: { value: string; onSave: (v: string) => void; disabled: boolean }) {
  const [editing, setEditing] = useState(false)
  const [v, setV] = useState(value)
  const committed = useRef(false)
  useEffect(() => setV(value), [value])
  if (!editing) {
    return (
      <div className="editable-cell" onDoubleClick={() => { if (!disabled) { committed.current = false; setV(value); setEditing(true) } }} title="双击编辑">
        {value}
      </div>
    )
  }
  const save = () => {
    if (committed.current || disabled) return
    committed.current = true
    setEditing(false)
    if (v !== value) onSave(v)
  }
  return (
    <Input
      size="small"
      disabled={disabled}
      autoFocus
      value={v}
      onChange={(e) => setV(e.target.value)}
      onBlur={save}
      onPressEnter={save}
    />
  )
}

export default function DataFiles({
  chinaInput,
  embedded = false,
  initialModule,
  initialFile,
  initialSearch,
  logicalModules,
  patternFilter,
}: {
  chinaInput?: string
  embedded?: boolean
  initialModule?: string
  initialFile?: string
  initialSearch?: string
  logicalModules?: string[]
  patternFilter?: string[]
} = {}) {
  const ssp = chinaInput?.match(/^socioeconomics_CHINA_(SSP[1-5])\.xml$/i)?.[1].toUpperCase()
  const shortcuts = ssp ? [
    [`${ssp} 人口和 GDP 路径`, 'socioeconomics/SSP/SSP_database_2024.csv.gz'], ['省级人口增速', 'gcam-china/Population_Growth_Rates.csv'],
  ] : chinaInput === 'socioeconomics_CHINA.xml' ? [
    ['省级人口增速', 'gcam-china/Population_Growth_Rates.csv'], ['全国人口增速（SSP2 列）', 'gcam-china/SSPS_Population.csv'],
    ['全国 GDP 增速（SSP2 列）', 'gcam-china/SSPS_GDP.csv'],
  ] : []
  const { activeId } = useProfiles()
  const urlParams = new URLSearchParams(window.location.search)
  const resolvedInitModule = initialModule !== undefined ? initialModule : (urlParams.get('module') || '')
  const resolvedInitFile = initialFile !== undefined ? initialFile : (urlParams.get('file') || '')
  const resolvedInitSearch = initialSearch !== undefined ? initialSearch : (urlParams.get('search') || '')
  const [files, setFiles] = useState<CatalogFile[]>([])
  const [module, setModule] = useState(resolvedInitModule)
  const [search, setSearch] = useState(resolvedInitSearch)
  const [selected, setSelected] = useState<CatalogFile | null>(null)
  const [info, setInfo] = useState<FileInfo | null>(null)
  const [rows, setRows] = useState<string[][]>([])
  const [rowIds, setRowIds] = useState<number[]>([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(80)
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState('')
  const [diffOpen, setDiffOpen] = useState(false)
  const [diff, setDiff] = useState<any[]>([])
  const [bulkOpen, setBulkOpen] = useState(false)
  const [bulkCol, setBulkCol] = useState('')
  const [bulkOp, setBulkOp] = useState('scale')
  const [bulkValue, setBulkValue] = useState(1.1)
  const [dirty, setDirty] = useState(0)
  const [revision, setRevision] = useState(0)
  const [rowSearch, setRowSearch] = useState('')
  const [searchDraft, setSearchDraft] = useState('')
  const [yearColumn, setYearColumn] = useState<string>()
  // §2.1.1 点一行 → 右侧画这一行的年份曲线
  const [pickedRow, setPickedRow] = useState<number | null>(null)
  const [loaded, setLoaded] = useState<DataContext | null>(null)
  const [writing, setWriting] = useState(false)
  const writingRef = useRef(false)
  const generation = useRef(0)
  const contextKey = JSON.stringify([activeId, selected?.path || '', page, pageSize, rowSearch])
  const currentContext = useRef(contextKey)
  currentContext.current = contextKey
  const loadedRef = useRef(loaded)
  loadedRef.current = loaded
  const ready = !!loaded && loaded.key === contextKey && !loading

  const loadFiles = async () => {
    const list = await apiGet<CatalogFile[]>('/api/catalog/files')
    setFiles(list)
    if (!selected && list.length) {
      setSelected(
        (resolvedInitFile ? list.find((f) => f.path === resolvedInitFile) : undefined) ||
          list.find((f) => f.path === (shortcuts[0]?.[1] || 'gcam-china/Population_Growth_Rates.csv')) ||
          list.find((f) => f.module === 'gcam-china' && f.rows > 0) ||
          list.find((f) => f.rows > 0) ||
          list[0],
      )
    }
  }

  useEffect(() => { loadFiles() }, [])

  useEffect(() => {
    if (initialModule !== undefined) setModule(initialModule)
  }, [initialModule])

  useEffect(() => {
    if (initialSearch !== undefined) setSearch(initialSearch)
  }, [initialSearch])

  useEffect(() => {
    if (!initialFile || !files.length || writingRef.current) return
    const target = files.find((f) => f.path === initialFile)
    if (target) setSelected(target)
  }, [initialFile, files])

  const modules = useMemo(() => {
    const m = new Map<string, { label: string; count: number }>()
    files.forEach((f) => {
      const cur = m.get(f.module) || { label: f.module_label, count: 0 }
      cur.count++
      m.set(f.module, cur)
    })
    return Array.from(m.entries()).sort((a, b) => b[1].count - a[1].count)
  }, [files])

  const filtered = useMemo(() => {
    let list = files
    if (logicalModules && logicalModules.length) {
      list = list.filter((f) => logicalModules.includes(f.module))
    }
    if (patternFilter && patternFilter.length) {
      const patterns = patternFilter.map((p) => p.toLowerCase())
      list = list.filter((f) => patterns.some((p) => f.path.toLowerCase().includes(p)))
    }
    if (module) list = list.filter((f) => f.module === module)
    if (search.trim()) {
      const s = search.toLowerCase()
      list = list.filter((f) => f.path.toLowerCase().includes(s) || (f.title || '').toLowerCase().includes(s) || (f.columns || []).some((c) => c.toLowerCase().includes(s)))
    }
    return list
  }, [files, logicalModules, patternFilter, module, search])

  // A table is one immutable identity: profile, file and page. Never mix responses.
  useEffect(() => {
    setPage(1)
    setRowSearch('')
    setSearchDraft('')
    setYearColumn(undefined)
    setPickedRow(null)
    setBulkOpen(false)
    setDiffOpen(false)
  }, [activeId, selected?.path])

  useEffect(() => {
    const request = ++generation.current
    let cancelled = false
    setLoaded(null)
    loadedRef.current = null
    setInfo(null)
    setRows([])
    setRowIds([])
    setTotal(0)
    setLoadError('')
    if (!activeId || !selected) { setLoading(false); return }
    const snapshot: DataContext = { key: contextKey, profileId: activeId, path: selected.path, page, pageSize }
    setLoading(true)
    const receive = (nextInfo: FileInfo, result: any) => {
      if (cancelled || generation.current !== request || currentContext.current !== snapshot.key) return
      setInfo(nextInfo)
      setRows(result.rows)
      setRowIds(result.row_ids)
      setTotal(result.total)
      setLoaded(snapshot)
      setLoading(false)
    }
    if (selected.file_type === 'xlsx') {
      receive({ kind: 'data', path: selected.path, resolved_path: selected.path, is_overlay: false,
        title: selected.title, units: '', description: '', columns: [], key_columns: [], year_columns: [],
        column_types: {}, long_format: false, rows: 0, size: selected.size, diff_count: 0 },
        { rows: [], row_ids: [], total: 0 })
      return () => { cancelled = true }
    }
    Promise.all([
      apiGet<FileInfo>('/api/files/info', { profile_id: snapshot.profileId, kind: 'data', path: snapshot.path }),
      apiGet<any>('/api/files/page', { profile_id: snapshot.profileId, kind: 'data', path: snapshot.path,
        offset: (snapshot.page - 1) * snapshot.pageSize, limit: snapshot.pageSize, search: rowSearch || undefined }),
    ]).then(([nextInfo, result]) => receive(nextInfo, result)).catch(() => {
      if (!cancelled && currentContext.current === snapshot.key) {
        setLoading(false)
        setLoadError('无法加载所选数据文件，请刷新重试')
        message.error('无法加载所选数据文件')
      }
    })
    return () => { cancelled = true }
  }, [activeId, selected?.path, page, pageSize, rowSearch, revision])

  const loadPage = (p = page, ps = pageSize) => {
    setPickedRow(null)
    setPage(p)
    setPageSize(ps)
    setRevision((value) => value + 1)
  }

  const writeSnapshot = useCallback(async (snapshot: DataContext | null, action: () => Promise<any>, title: string) => {
    if (!snapshot || currentContext.current !== snapshot.key || loadedRef.current?.key !== snapshot.key || writingRef.current) return false
    writingRef.current = true
    setWriting(true)
    try {
      await action()
      changed()
      if (currentContext.current === snapshot.key) {
        loadedRef.current = null
        setLoaded(null)
        setLoading(true)
        setDirty((value) => value + 1)
        setRevision((value) => value + 1)
        message.success({ content: title, duration: 1 })
      }
      return true
    } catch (error: any) {
      const detail = error?.response?.data?.detail
      message.error(typeof detail === 'string' ? detail : '保存失败，请查看运行任务或输入值')
      return false
    } finally {
      writingRef.current = false
      setWriting(false)
    }
  }, [])

  const saveCell = useCallback((snapshot: DataContext | null, rowId: number, column: string, value: string) => {
    if (!snapshot || !Number.isInteger(rowId)) return
    return writeSnapshot(snapshot, () => apiPatch('/api/files/cells', {
      profile_id: snapshot.profileId, kind: 'data', path: snapshot.path, edits: [{ row: rowId, column, value }],
    }), '已保存')
  }, [writeSnapshot])

  const openDiff = async () => {
    const snapshot = loaded
    if (!ready || !snapshot || writing) return
    const result = await apiGet<any[]>('/api/profiles/' + snapshot.profileId + '/diff', { kind: 'data', path: snapshot.path })
    if (currentContext.current === snapshot.key) { setDiff(result); setDiffOpen(true) }
  }

  const revert = async () => {
    const snapshot = loaded
    if (!ready || !snapshot) return
    const done = await writeSnapshot(snapshot, () => apiPost('/api/files/revert', {
      profile_id: snapshot.profileId, kind: 'data', path: snapshot.path,
    }), '已恢复到基线')
    if (done && currentContext.current === snapshot.key) setPage(1)
  }

  const runBulk = async () => {
    const snapshot = loaded
    if (!ready || !snapshot || !bulkCol) return
    const done = await writeSnapshot(snapshot, () => apiPost('/api/files/bulk', {
      profile_id: snapshot.profileId, kind: 'data', path: snapshot.path, operation: bulkOp, column: bulkCol,
      factor: bulkOp === 'scale' ? bulkValue : undefined, value: bulkOp === 'set' ? String(bulkValue) : undefined,
    }), '批量修改完成')
    if (done && currentContext.current === snapshot.key) setBulkOpen(false)
  }

  const columns = useMemo(() => {
    if (!info) return []
    const visible = yearColumn ? info.columns.filter(c => !info.year_columns.includes(c) || c === yearColumn) : info.columns
    return visible.map((c) => ({
      title: c,
      dataIndex: c,
      key: c,
      width: Math.max(110, Math.min(240, c.length * 12 + 40)),
      ellipsis: true,
      align: info.year_columns.includes(c) ? ('right' as const) : undefined,
      className: info.year_columns.includes(c) ? 'gs-num' : undefined,
      render: (_: any, __: any, idx: number) => {
        const colIdx = info.columns.indexOf(c)
        const value = rows[idx]?.[colIdx] ?? ''
        return <EditableCell key={`${contextKey}:${rowIds[idx]}:${c}`} disabled={!ready || writing} value={value} onSave={(v) => saveCell(loaded, rowIds[idx], c, v)} />
      },
    }))
  }, [info, rows, rowIds, loaded, ready, writing, contextKey, saveCell, yearColumn])

  const dataSource = rows.map((r, i) => ({ key: rowIds[i] ?? i, ...Object.fromEntries(info?.columns.map((c, j) => [c, r[j]]) || []) }))
  const chart = useMemo(() => (ready ? fileChart(info, rows, pickedRow) : null), [ready, info, rows, pickedRow])
  const chartHint =
    chart?.emptyHint ??
    (selected?.file_type === 'xlsx' ? 'Excel 文件暂以原文件方式管理，没有可画的年份数值' : undefined)

  return (
    <div className={embedded ? 'gs-data' : 'gs-page gs-data'}>
      {!embedded && (
        <>
          <Title level={3} className="page-title">数据文件</Title>
          <p className="page-sub">全部 1,123 个 gcamdata 输入文件；双击单元格编辑，改动只写入当前 Profile 的覆盖层。</p>
        </>
      )}

      {!activeId && <Alert type="warning" showIcon message="请先在顶部选择一个参数环境（Profile）" />}

      {!!shortcuts.length && (
        <div className="gs-data__shortcuts">
          <Text className="gs-help">本情景常用输入</Text>
          {[...shortcuts, ['省级能源平衡', 'gcam-china/en_balance_Mtce_Yh_province.csv']].map(([label, name]) => {
            const target = files.find(f => f.path === name)
            return target && (
              <Button
                key={name}
                size="small"
                title={name}
                disabled={writing}
                onClick={() => {
                  setModule(target.module)
                  setSearch(target.name)
                  if (!writingRef.current) setSelected(target)
                }}
              >
                {label}
              </Button>
            )
          })}
        </div>
      )}
      <div style={{ display: 'flex', gap: 16, alignItems: 'flex-start' }}>
        <Card style={{ width: 340, flex: '0 0 340px' }} styles={{ body: { padding: 12 } }}>
          <Input
            prefix={<SearchOutlined />}
            placeholder="搜索文件名 / 标题 / 列名"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            allowClear
            style={{ marginBottom: 10 }}
          />
          <Select
            style={{ width: '100%', marginBottom: 10 }}
            value={module || undefined}
            placeholder="全部模块"
            allowClear
            onChange={setModule}
            options={modules.map(([id, m]) => ({ value: id, label: `${m.label} (${m.count})` }))}
          />
          <div className="split-list">
            <List
              size="small"
              dataSource={filtered}
              pagination={{ pageSize: 30, size: 'small', showSizeChanger: false }}
              renderItem={(f) => (
                <div
                  className={`file-row ${selected?.path === f.path ? 'active' : ''}`}
                  onClick={() => { if (!writingRef.current) setSelected(f) }}
                >
                  <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                    <Text ellipsis className="gs-mono" style={{ maxWidth: 220 }}>{f.name}</Text>
                    <span className="gs-chip gs-chip--muted">{f.file_type}</span>
                  </div>
                  <div className="muted" style={{ marginTop: 2 }}>{f.title || <span className="gs-mono">{f.path}</span>}</div>
                  <div className="muted">{f.rows?.toLocaleString()} 行 · {fmtSize(f.size)}</div>
                </div>
              )}
            />
          </div>
        </Card>

        <div style={{ flex: 1, minWidth: 0 }}>
          <div className="gs-quickchart">
            <div className="gs-quickchart__main">
              {!selected ? (
                <Card><Empty description="选择左侧文件开始" /></Card>
              ) : (
                <Card
                  title={<Space><span className="gs-mono" style={{ fontSize: 14, fontWeight: 600 }}>{selected.name}</span><span className="gs-chip gs-chip--muted">{selected.module_label}</span>{info?.is_overlay && <span className="gs-chip gs-chip--warn">已修改</span>}</Space>}
                  extra={
                    <Space>
                      <Button icon={<EditOutlined />} onClick={() => { setBulkCol(info?.columns[0] || ''); setBulkOpen(true) }} disabled={!ready || writing || selected.file_type === 'xlsx'}>批量修改</Button>
                      <Button icon={<UndoOutlined />} onClick={revert} disabled={!ready || writing || !info?.is_overlay}>恢复基线</Button>
                      <Dropdown
                        menu={{
                          items: [
                            {
                              key: 'diff',
                              icon: <DiffOutlined />,
                              label: '查看与基线差异',
                              disabled: !ready || writing || !info?.diff_count,
                              onClick: openDiff,
                            },
                            {
                              key: 'reload',
                              icon: <ReloadOutlined />,
                              label: '刷新当前页',
                              disabled: writing || loading,
                              onClick: () => loadPage(page, pageSize),
                            },
                            {
                              key: 'export',
                              icon: <DownloadOutlined />,
                              label: (
                                <a href={`/api/files/export?profile_id=${activeId}&kind=data&path=${encodeURIComponent(selected.path)}`}>
                                  下载当前 CSV
                                </a>
                              ),
                            },
                          ],
                        }}
                      >
                        <Button>
                          更多操作 <DownOutlined />
                        </Button>
                      </Dropdown>
                    </Space>
                  }
                >
                  {activeId && (!ready || loading) && <Alert type={loadError ? 'error' : 'info'} showIcon message={loadError || '正在读取所选数据，请等待加载完成'} />}
                  {ready && info && (
                    <>
                      <Descriptions size="small" column={4} className="gs-data__meta" style={{ marginBottom: 12 }}>
                        <Descriptions.Item label="标题" span={2}>{info.title || '-'}</Descriptions.Item>
                        <Descriptions.Item label="单位">{info.units || '-'}</Descriptions.Item>
                        <Descriptions.Item label="行数">{info.rows.toLocaleString()}</Descriptions.Item>
                        <Descriptions.Item label="列数">{info.columns.length}</Descriptions.Item>
                        <Descriptions.Item label="格式">{info.long_format ? '长表（year 列）' : '宽表（年份列）'}</Descriptions.Item>
                        <Descriptions.Item label="改动">{info.diff_count ? <a onClick={openDiff}>{info.diff_count} 处</a> : '无'}</Descriptions.Item>
                      </Descriptions>
                      <div className="gs-data__path">路径：<span className="gs-mono">{selected.path}</span></div>
                      {info.description && <p className="gs-help" style={{ margin: '0 0 12px' }}>{info.description}</p>}
                      {selected.file_type === 'xlsx' ? (
                        <Alert type="warning" showIcon message="Excel 文件暂以原文件方式管理：可下载、替换，不支持表格内编辑。" />
                      ) : (
                        <>
                          <Space wrap style={{ marginBottom: 8 }}>
                            <Input.Search
                              aria-label="筛选数据行"
                              placeholder="搜地区、部门等行内容"
                              style={{ width: 230 }}
                              allowClear
                              disabled={writing}
                              value={searchDraft}
                              onChange={e => setSearchDraft(e.target.value)}
                              onSearch={value => { setPickedRow(null); setPage(1); setRowSearch(value.trim()) }}
                            />
                            {!!info.year_columns.length && (
                              <Select
                                aria-label="显示年份"
                                style={{ width: 150 }}
                                allowClear
                                showSearch
                                placeholder="显示全部年份"
                                value={yearColumn}
                                onChange={setYearColumn}
                                options={info.year_columns.map(value => ({ value, label: value }))}
                              />
                            )}
                            <Text type="secondary">双击单元格编辑</Text>
                            {dirty > 0 && <span className="gs-chip gs-chip--ok">本次会话已保存 {dirty} 次</span>}
                          </Space>
                          <Table
                            className="gs-data__tbl gs-param-tbl"
                            size="small"
                            key={contextKey}
                            loading={loading || writing}
                            dataSource={dataSource}
                            columns={columns as any}
                            scroll={{ x: 'max-content', y: 'calc(100vh - 470px)' }}
                            rowClassName={(_, index) =>
                              index === pickedRow ? 'gs-quickchart__row gs-quickchart__row--picked' : 'gs-quickchart__row'
                            }
                            onRow={(_, index) => ({
                              onClick: () => {
                                if (!writingRef.current) setPickedRow(index)
                              },
                            })}
                            pagination={{
                              current: page,
                              pageSize,
                              total,
                              showSizeChanger: true,
                              pageSizeOptions: [40, 80, 200, 500],
                              showTotal: (t) => `共 ${t.toLocaleString()} 行`,
                              onChange: (p, ps) => { if (!writingRef.current) loadPage(p, ps) },
                            }}
                          />
                          <p className="gs-quickchart__hint">点击任一行在右侧查看随年份的变化</p>
                        </>
                      )}
                    </>
                  )}
                </Card>
              )}
            </div>
            <aside className="gs-quickchart__aside" aria-label="所选行的年份变化">
              <SeriesChartPanel
                sticky
                title={chart?.title || undefined}
                subtitle={chart?.subtitle || undefined}
                series={chart?.series || []}
                emptyHint={chartHint}
              />
            </aside>
          </div>
        </div>
      </div>

      <Drawer title="与基线差异" open={diffOpen} onClose={() => setDiffOpen(false)} width={720}>
        <Table
          className="gs-param-tbl"
          size="small"
          rowKey={(_, i) => String(i)}
          dataSource={diff}
          columns={[
            { title: '行', dataIndex: 'row', width: 60, align: 'right', className: 'gs-num' },
            { title: '键', dataIndex: 'key', render: (v) => <span className="muted gs-mono">{JSON.stringify(v)}</span> },
            { title: '列', dataIndex: 'column', width: 160 },
            { title: '原值', dataIndex: 'old', width: 140 },
            { title: '新值', dataIndex: 'new', width: 140 },
          ]}
        />
      </Drawer>

      <Modal title="批量修改整列" open={bulkOpen} confirmLoading={writing} okButtonProps={{ disabled: !ready || writing }} onOk={runBulk} onCancel={() => setBulkOpen(false)} okText="执行">
        <Space direction="vertical" style={{ width: '100%' }}>
          <Select
            style={{ width: '100%' }}
            value={bulkCol || undefined}
            onChange={setBulkCol}
            placeholder="选择列"
            options={(info?.columns || []).map((c) => ({ value: c, label: c }))}
          />
          <Radio.Group value={bulkOp} onChange={(e) => setBulkOp(e.target.value)}>
            <Radio.Button value="scale">按比例缩放</Radio.Button>
            <Radio.Button value="set">设为固定值</Radio.Button>
          </Radio.Group>
          <InputNumber style={{ width: '100%' }} value={bulkValue} onChange={(v) => setBulkValue(Number(v))} />
          <span className="muted">缩放示例：填 1.1 表示 +10%；0.9 表示 -10%。只对数值单元格生效。</span>
        </Space>
      </Modal>
    </div>
  )
}
