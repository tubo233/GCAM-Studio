import React, { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { apiGet } from '../../../api'
import SeriesChartPanel, { type Series } from '../../../components/SeriesChartPanel'
import { fieldLabel } from './categories'
import { filename } from '../../../components/InputChanges'
import {
  numOrNull,
  rowSubtitle,
  rowTitle,
  seriesFromLoadedRows,
  type ParamRow,
  type ParamSeries,
} from './types'

type ChartState = { series: Series[]; note?: string; loading: boolean }

/** 右栏：选中行的年份曲线（§2.1.1 同一个画图组件，宽 340） */
export default function RowChart({
  pid,
  source,
  row,
  rows,
}: {
  pid: string
  source: string
  row: ParamRow | null
  rows: ParamRow[]
}) {
  const nav = useNavigate()
  const [state, setState] = useState<ChartState>({ series: [], loading: false })
  const rowId = row?.id || ''

  useEffect(() => {
    if (!pid || !rowId || !source) {
      setState({ series: [], loading: false })
      return
    }
    let live = true
    setState({ series: [], loading: true })
    apiGet<ParamSeries>(`/api/profiles/${pid}/parameter-series`, { source, row_id: rowId })
      .then((res) => {
        if (!live) return
        const points = Array.isArray(res?.points) ? res.points : []
        const current: Series['points'] = []
        const original: Series['points'] = []
        let changed = false
        points.forEach((point) => {
          const year = Number(point?.year)
          if (!Number.isFinite(year)) return
          const value = numOrNull(point?.value)
          const before = numOrNull(point?.original)
          current.push({ year, value })
          original.push({ year, value: before })
          if (value !== before) changed = true
        })
        const series: Series[] = [{ name: '当前值', points: current }]
        if (changed) series.unshift({ name: '原值', points: original, dashed: true })
        setState({ series, loading: false })
      })
      .catch(() => {
        // 后端还没有 parameter-series（404 / 405）：用已加载的行自己画
        if (!live) return
        setState({ series: seriesFromLoadedRows(rows, row), note: '仅显示已加载的年份', loading: false })
      })
    return () => {
      live = false
    }
  }, [pid, source, rowId, row, rows])

  const title = row ? rowTitle(row) || fieldLabel(row.field, row.label) : '未选择数据行'
  const subtitle = row ? rowSubtitle(row) : undefined

  return (
    <SeriesChartPanel
      width={340}
      sticky
      title={title}
      subtitle={subtitle}
      series={state.series}
      loading={state.loading}
      note={state.note}
      emptyHint={row ? '这一行在当前文件里没有可画的年份数据' : undefined}
      footer={
        row && source ? (
          <>
            <span className="gs-sct__src">
              来源：
              <span className="gs-mono" title={source}>
                {filename(source)}
              </span>
            </span>
            <button
              type="button"
              className="gs-linkbtn gs-sct__srclink"
              onClick={() => nav(`/parameters?view=config&file=${encodeURIComponent(source)}`)}
            >
              在 2.5 中查看所属组件 →
            </button>
          </>
        ) : undefined
      }
    />
  )
}
