import React, { useMemo } from 'react'
import ReactECharts from 'echarts-for-react'
import './SeriesChartPanel.css'

export type SeriesPoint = { year: number; value: number | null }
export type Series = { name: string; points: SeriesPoint[]; dashed?: boolean; color?: string }

export type SeriesChartPanelProps = {
  title?: React.ReactNode
  subtitle?: React.ReactNode
  series: Series[]
  loading?: boolean
  note?: React.ReactNode
  footer?: React.ReactNode
  emptyHint?: React.ReactNode
  width?: number
  sticky?: boolean
}

/** §10.1 图表配色：主色 + 对比色；「原值」固定是灰色虚线。色值统一从 CSS 变量读，不在这里写死。 */
const CHART_FONT = '"Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei", sans-serif'
/** 多序列图表的固定顺序分类色，变量定义在 SeriesChartPanel.css */
const PALETTE_VARS = [
  '--gs-chart-c1',
  '--gs-chart-c2',
  '--gs-chart-c3',
  '--gs-chart-c4',
  '--gs-chart-c5',
  '--gs-chart-c6',
  '--gs-chart-c7',
  '--gs-chart-c8',
]
const DEFAULT_EMPTY = '点表格中的任一行，这里会画出它随年份的变化'

function cssVar(name: string): string {
  if (typeof document === 'undefined') return ''
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim()
}

function paletteColors(): string[] {
  return PALETTE_VARS.map((name) => cssVar(name)).filter(Boolean)
}

export function formatSeriesValue(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—'
  const abs = Math.abs(value)
  if (abs >= 1000) return value.toLocaleString('en-US', { maximumFractionDigits: 0 })
  if (abs >= 1) return value.toLocaleString('en-US', { maximumFractionDigits: 2 })
  return value.toLocaleString('en-US', { maximumFractionDigits: 4 })
}

function LineIcon() {
  return (
    <svg
      width="34"
      height="34"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M3 3v18h18" />
      <path d="m6 15 4-5 3 3 5-7" />
    </svg>
  )
}

export default function SeriesChartPanel({
  title,
  subtitle,
  series,
  loading,
  note,
  footer,
  emptyHint,
  width,
  sticky,
}: SeriesChartPanelProps) {
  /** 年份轴取所有序列年份的并集 */
  const years = useMemo(() => {
    const set = new Set<number>()
    series.forEach((s) => s.points.forEach((p) => set.add(p.year)))
    return Array.from(set).sort((a, b) => a - b)
  }, [series])

  const empty = useMemo(() => {
    const hasSeries = series.some((s) => s.points.some((p) => p.value != null && Number.isFinite(p.value)))
    return !hasSeries || years.length === 0
  }, [series, years])

  const option = useMemo(() => {
    if (empty) return null
    const accent = cssVar('--gs-accent')
    const original = cssVar('--gs-muted')
    const mutedInk = cssVar('--gs-muted-ink')
    const divider = cssVar('--gs-divider')
    const axis = cssVar('--gs-input-border')
    const text2 = cssVar('--gs-text-2')
    const font = cssVar('--gs-font') || CHART_FONT
    const palette = paletteColors()
    let solid = 0
    const chartSeries = series.map((s) => {
      const color = s.color || (s.dashed ? original : palette[solid++ % palette.length] || accent)
      return {
        name: s.name,
        type: 'line' as const,
        smooth: false,
        // 只有一两个年份时线画不出来，这时显示点
        showSymbol: years.length <= 2,
        connectNulls: false,
        lineStyle: { width: 2, color, type: s.dashed ? 'dashed' : 'solid' },
        itemStyle: { color },
        emphasis: { focus: 'series' as const },
        data: years.map((year) => {
          const point = s.points.find((p) => p.year === year)
          return point && point.value != null && Number.isFinite(point.value) ? point.value : null
        }),
      }
    })
    return {
      color: palette.length ? palette : [accent],
      textStyle: { fontFamily: font, color: text2 },
      animation: false,
      grid: { left: 8, right: 12, top: 10, bottom: 4, containLabel: true },
      tooltip: {
        trigger: 'axis',
        textStyle: { fontFamily: font, fontSize: 12 },
        axisPointer: { type: 'line', lineStyle: { color: axis } },
        valueFormatter: (value: any) => formatSeriesValue(value),
      },
      xAxis: {
        type: 'category',
        boundaryGap: false,
        data: years.map((y) => String(y)),
        axisLine: { lineStyle: { color: axis } },
        axisTick: { show: false },
        axisLabel: { color: mutedInk, fontFamily: font, fontSize: 11, hideOverlap: true },
      },
      yAxis: {
        type: 'value',
        scale: true,
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: { color: mutedInk, fontFamily: font, fontSize: 11 },
        splitLine: { lineStyle: { color: divider } },
      },
      series: chartSeries,
    }
  }, [empty, series, years])

  /** 三个数：最后一条序列的起始年 / 2050 / 2100，没有的年份不显示 */
  const stats = useMemo(() => {
    const last = series[series.length - 1]
    if (!last) return []
    const valid = last.points.filter((p) => p.value != null && Number.isFinite(p.value)).sort((a, b) => a.year - b.year)
    if (!valid.length) return []
    const cells: { label: string; value: number }[] = [{ label: String(valid[0].year), value: valid[0].value as number }]
    ;[2050, 2100].forEach((year) => {
      const hit = valid.find((p) => p.year === year)
      if (hit) cells.push({ label: String(year), value: hit.value as number })
    })
    return cells
  }, [series])

  return (
    <section
      className={`gs-card gs-seriespanel${sticky ? ' gs-seriespanel--sticky' : ''}`}
      style={width ? { width, flex: `0 0 ${width}px` } : undefined}
      aria-label={typeof title === 'string' && title ? title : '数据图表'}
    >
      <div className="gs-seriespanel__head">
        <h3 className="gs-seriespanel__title">{title}</h3>
        {subtitle ? <p className="gs-seriespanel__subtitle">{subtitle}</p> : null}
      </div>

      {loading ? (
        <div className="gs-seriespanel__empty">
          <span className="gs-seriespanel__hint">正在读取数据…</span>
        </div>
      ) : empty || !option ? (
        <div className="gs-seriespanel__empty">
          <span className="gs-seriespanel__icon" aria-hidden="true">
            <LineIcon />
          </span>
          <span className="gs-seriespanel__hint">{emptyHint || DEFAULT_EMPTY}</span>
        </div>
      ) : (
        <ReactECharts option={option} notMerge style={{ height: 220 }} opts={{ renderer: 'canvas' }} />
      )}

      {note ? <p className="gs-seriespanel__note">{note}</p> : null}

      {!empty && !loading && stats.length > 0 && (
        <div className="gs-seriespanel__stats">
          {stats.map((cell) => (
            <div className="gs-seriespanel__stat" key={cell.label}>
              <span className="gs-seriespanel__stat-value gs-num">{formatSeriesValue(cell.value)}</span>
              <span className="gs-seriespanel__stat-label">{cell.label}</span>
            </div>
          ))}
        </div>
      )}

      {footer ? <div className="gs-seriespanel__footer">{footer}</div> : null}
    </section>
  )
}
