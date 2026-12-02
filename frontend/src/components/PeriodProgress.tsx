import React from 'react'
import type { RunInfo } from '../types'

export interface PeriodProgressProps {
  /** 已完成的期数 */
  completed?: number
  /** 总期数；给不出来时隐去分母 */
  total?: number
  /** 正在求解的公历年 */
  currentYear?: number
  /** 没有分期数据时退化成普通进度条；可能是 0–1 也可能是 0–100 */
  progress?: number
  startYear?: number
  endYear?: number
}

export interface PeriodInfo {
  completed?: number
  total?: number
  currentYear?: number
  years?: number[]
}

function finiteNumber(value: unknown): number | undefined {
  if (value == null || value === '') return undefined
  const n = Number(value)
  return Number.isFinite(n) ? n : undefined
}

/**
 * 从一条运行记录里读出分期进度。
 *
 * 字段约定（后端 0.2，已冻结）：
 *  - `period_years[period]` 是该期的公历年
 *  - `completed_periods` 是数组（本轮已求解的 period 编号），兼容旧的数字形式
 *  - `current_year` 仅在 running + solve 阶段有效
 *
 * `period_years` 为空时 `total` 为 undefined（UI 隐去分母）；完全没有分期信息时
 * 四个字段都返回 undefined，组件退化成普通进度条。
 */
export function periodInfo(run?: RunInfo | null): PeriodInfo {
  const years = Array.isArray(run?.period_years)
    ? (run!.period_years as unknown[])
        .map((y) => finiteNumber(y))
        .filter((y): y is number => y != null)
    : []

  const rawCompleted = run?.completed_periods
  let completed: number | undefined
  if (Array.isArray(rawCompleted)) {
    completed = rawCompleted.length
  } else {
    completed = finiteNumber(rawCompleted)
  }

  const currentYear = finiteNumber(run?.current_year)
  const total = years.length ? years.length : undefined

  if (total === undefined && completed === undefined) {
    return { completed: undefined, total: undefined, currentYear: undefined, years: undefined }
  }

  return {
    completed: completed ?? 0,
    total,
    currentYear,
    years: total === undefined ? undefined : years,
  }
}

/** `progress` 归一化成 0–100（0–1 视为比例）。 */
function toPercent(progress?: number): number {
  const n = finiteNumber(progress)
  if (n == null || n <= 0) return 0
  const pct = n <= 1 ? n * 100 : n
  return Math.max(0, Math.min(100, pct))
}

export default function PeriodProgress({
  completed,
  total,
  currentYear,
  progress,
  startYear,
  endYear,
}: PeriodProgressProps) {
  const cells = total != null && total > 0 ? Math.round(total) : 0

  if (cells > 0) {
    const done = Math.max(0, Math.min(cells, Math.round(finiteNumber(completed) ?? 0)))
    return (
      <div className="gs-periods">
        <div
          className="gs-periods__cells"
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={cells}
          aria-valuenow={done}
          aria-label={`已完成 ${done} / ${cells} 期`}
        >
          {Array.from({ length: cells }, (_, i) => (
            <span
              key={i}
              className={
                i < done
                  ? 'gs-periods__cell gs-periods__cell--done'
                  : i === done
                    ? 'gs-periods__cell gs-periods__cell--run'
                    : 'gs-periods__cell'
              }
            />
          ))}
        </div>
        {(startYear != null || currentYear != null || endYear != null) && (
          <div className="gs-periods__scale gs-num">
            <span>{startYear ?? ''}</span>
            {currentYear != null && <span>{currentYear}</span>}
            <span>{endYear ?? ''}</span>
          </div>
        )}
      </div>
    )
  }

  const pct = toPercent(progress)
  return (
    <div className="gs-periods">
      <div
        className="gs-periods__bar"
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(pct)}
      >
        <span className="gs-periods__bar-fill" style={{ width: `${pct}%` }} />
      </div>
    </div>
  )
}
