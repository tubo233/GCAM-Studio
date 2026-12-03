import React, { useMemo } from 'react'
import ReactECharts from 'echarts-for-react'
import type { PolicySeriesMarket } from './types'

/** 从 :root 读 --gs-* 变量：颜色一律走变量，不写死色值（设计说明 §10.1）。 */
function cssVar(name: string): string {
  if (typeof window === 'undefined') return ''
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim()
}

/** 多序列图表的固定分类色（§10.1），在 Policy.css 里以变量形式定义 */
const SERIES_VARS = ['--gs-policy-c1', '--gs-policy-c2', '--gs-policy-c3', '--gs-policy-c4',
  '--gs-policy-c5', '--gs-policy-c6', '--gs-policy-c7', '--gs-policy-c8']

function formatValue(value: unknown): string {
  const num = Number(value)
  if (!Number.isFinite(num)) return '—'
  const abs = Math.abs(num)
  if (abs >= 1000) return num.toLocaleString('en-US', { maximumFractionDigits: 0 })
  if (abs >= 1) return num.toLocaleString('en-US', { maximumFractionDigits: 2 })
  return num.toLocaleString('en-US', { maximumFractionDigits: 4 })
}

/** 政策文件的年度路径（设计说明 §5.2 第 2 项，高 240，§0 图表样式） */
export default function PolicyPathChart({ markets }: { markets: PolicySeriesMarket[] }) {
  const option = useMemo(() => {
    const years = Array.from(
      new Set(markets.flatMap((market) => (market.points || []).map((point) => Number(point.year)))),
    )
      .filter((year) => Number.isFinite(year))
      .sort((a, b) => a - b)

    const accent = cssVar('--gs-accent')
    const palette = SERIES_VARS.map((name) => cssVar(name)).filter(Boolean)
    const seriesColor = (index: number) =>
      markets.length <= 1 ? accent : palette[index % (palette.length || 1)] || accent
    const textColor = cssVar('--gs-text-3')
    const splitColor = cssVar('--gs-divider')
    const axisColor = cssVar('--gs-input-border')
    const fontFamily = cssVar('--gs-font')

    return {
      animation: false,
      textStyle: { fontFamily, color: textColor },
      grid: { left: 8, right: 14, top: markets.length > 1 ? 34 : 12, bottom: 4, containLabel: true },
      legend:
        markets.length > 1
          ? {
              top: 0,
              right: 0,
              itemWidth: 14,
              itemHeight: 8,
              itemGap: 14,
              textStyle: { color: textColor, fontSize: 11, fontFamily },
            }
          : undefined,
      tooltip: {
        trigger: 'axis',
        textStyle: { fontFamily, fontSize: 12 },
        axisPointer: { type: 'line', lineStyle: { color: axisColor } },
        valueFormatter: (value: unknown) => formatValue(value),
      },
      xAxis: {
        type: 'category',
        boundaryGap: false,
        data: years.map((year) => String(year)),
        axisLine: { lineStyle: { color: axisColor } },
        axisTick: { show: false },
        axisLabel: { color: textColor, fontFamily, fontSize: 11, hideOverlap: true },
      },
      yAxis: {
        type: 'value',
        scale: true,
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: { color: textColor, fontFamily, fontSize: 11 },
        splitLine: { lineStyle: { color: splitColor } },
      },
      series: markets.map((market, index) => {
        const color = seriesColor(index)
        return {
          name: market.name,
          type: 'line' as const,
          smooth: false,
          showSymbol: false,
          connectNulls: false,
          lineStyle: { width: 2, color },
          itemStyle: { color },
          emphasis: { focus: 'series' as const },
          data: years.map((year) => {
            const point = (market.points || []).find((item) => Number(item.year) === year)
            const value = point?.value
            return value != null && Number.isFinite(Number(value)) ? Number(value) : null
          }),
        }
      }),
    }
  }, [markets])

  return <ReactECharts option={option} notMerge style={{ height: 240 }} opts={{ renderer: 'canvas' }} />
}
