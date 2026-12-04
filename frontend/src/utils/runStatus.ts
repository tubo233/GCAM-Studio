/**
 * 运行状态的三层描述：运行层（run）/ 目标层（target）/ 用途层（use）。
 *
 * 语义完全照抄现有页面，避免各处口径漂移：
 *  - 目标层 <-> `pages/Runs.tsx` 的 describeTargetStatus()
 *  - diagnostic（仅供诊断）<-> `pages/Results.tsx` 的 describeRun()
 */

import type { SolverAlert } from '../types'

export type Tone = 'ok' | 'run' | 'warn' | 'err' | 'muted'

/** `RunInfo`（types.ts）与 Results 页的 ResultRun 都能直接传进来的宽松类型。 */
export interface RunLike {
  status?: string
  results_available?: boolean
  result_status?: string
  result_scope?: string
  validation_only?: boolean
  target_status?: string
  target_outcome?: string
  target_error?: string
  find_path?: boolean | null
  inputs?: { find_path?: boolean; [key: string]: any } | null
}

export interface RunStatusView {
  /** 运行层 */
  run: { label: string; tone: Tone | 'plain' }
  /** 目标层；运行中/排队/已取消/已中断/仅检查 时为 null */
  target: { label: string; tone: Tone } | null
  /** 用途层 */
  use: { label: string; tone: 'ok' | 'warn' | 'muted'; key: 'conclusive' | 'diagnostic' | 'unconfirmed' } | null
  /** 是否“仅供诊断” */
  diagnostic: boolean
}

const CONFIRMED = ['1', 'confirmed', 'achieved', 'target_met', 'target_achieved']
/** 目标层在这些运行状态下没有意义（还在跑 / 没跑 / 只检查了） */
const NO_TARGET_STATUS = ['running', 'queued', 'dry-run', 'cancelled', 'interrupted']
const UNMET = ['0', 'unmet', 'not_achieved']
const NO_TARGET_VALUES = ['no_target', 'not_required', 'not_requested', 'not_applicable']

type TargetKind =
  | 'quick-check'
  | 'unmet'
  | 'search-failed'
  | 'none'
  | 'confirmed-ok'
  | 'unknown'
  | 'unconfirmed'

function describeRunLayer(rawStatus: string, status: string, resultsAvailable: boolean): { label: string; tone: Tone | 'plain' } {
  if (status === 'success') return { label: '完成', tone: 'plain' }
  if (status !== 'success' && resultsAvailable) return { label: '模型已算完', tone: 'plain' }
  if (status === 'failed' || status === 'error') return { label: '失败', tone: 'err' }
  if (status === 'running') return { label: '运行中', tone: 'run' }
  if (status === 'queued') return { label: '排队中', tone: 'run' }
  if (status === 'cancelled') return { label: '已取消', tone: 'muted' }
  if (status === 'interrupted') return { label: '已中断', tone: 'muted' }
  if (status === 'dry-run') return { label: '检查通过', tone: 'plain' }
  return { label: rawStatus || '未知', tone: 'plain' }
}

function describeTargetLayer(
  status: string,
  target: string,
  outcome: string,
  findPath: boolean | null | undefined,
  targetError: boolean,
  validationOnly: boolean,
): { kind: TargetKind; label: string; tone: Tone } | null {
  if (NO_TARGET_STATUS.includes(status)) return null
  if (validationOnly) return { kind: 'quick-check', label: '快速验证 · 未确认', tone: 'muted' }
  if (UNMET.includes(target) || outcome === 'not_achieved') {
    return { kind: 'unmet', label: '未达标试算', tone: 'warn' }
  }
  if (target === 'failed' || (targetError && !CONFIRMED.includes(target))) {
    return { kind: 'search-failed', label: '目标搜索失败', tone: 'err' }
  }
  if (findPath === false || NO_TARGET_VALUES.includes(target) || outcome === 'not_applicable') {
    return { kind: 'none', label: '无目标', tone: 'muted' }
  }
  if ((CONFIRMED.includes(target) || outcome === 'achieved') && !targetError && status === 'success') {
    return { kind: 'confirmed-ok', label: '确认达标', tone: 'ok' }
  }
  if (target === 'unknown' || outcome === 'unknown' || (findPath == null && !target)) {
    return { kind: 'unknown', label: '状态未确认', tone: 'muted' }
  }
  return { kind: 'unconfirmed', label: '状态未确认', tone: 'muted' }
}

export function describeRunStatus(run: RunLike): RunStatusView {
  const rawStatus = String(run?.status ?? '')
  const status = rawStatus.toLowerCase()
  const target = String(run?.target_status ?? '').toLowerCase()
  const outcome = String(run?.target_outcome ?? '').toLowerCase()
  const resultStatus = String(run?.result_status ?? '').toLowerCase()
  const resultScope = String(run?.result_scope ?? '').toLowerCase()
  const findPath = run?.find_path ?? run?.inputs?.find_path
  const targetError = Boolean(run?.target_error)
  const resultsAvailable = run?.results_available === true

  const runLayer = describeRunLayer(rawStatus, status, resultsAvailable)

  // 与 pages/Results.tsx 的 describeRun 一致：这些情况都只能“仅供诊断”。
  // 只对有模型结果的运行成立；仅检查、排队、运行中、失败且无结果的运行没有可用结果，不标“仅供诊断”。
  const hasModelResults = status === 'success' || resultsAvailable
  const diagnostic =
    hasModelResults &&
    (resultScope === 'diagnostic' ||
    resultStatus === 'diagnostic' ||
    status !== 'success' ||
    ['0', 'failed', 'unmet', 'not_achieved'].includes(target) ||
    outcome === 'not_achieved' ||
    targetError)

  const targetInfo = describeTargetLayer(
    status,
    target,
    outcome,
    findPath,
    targetError,
    Boolean(run?.validation_only),
  )

  let use: RunStatusView['use'] = null
  if (targetInfo && hasModelResults) {
    if (diagnostic) {
      use = { label: '仅供诊断', tone: 'warn', key: 'diagnostic' }
    } else if ((targetInfo.kind === 'confirmed-ok' || targetInfo.kind === 'none') && status === 'success') {
      use = { label: '可用于结论', tone: 'ok', key: 'conclusive' }
    } else {
      use = { label: '可查询 · 未确认', tone: 'muted', key: 'unconfirmed' }
    }
  }

  return {
    run: runLayer,
    target: targetInfo ? { label: targetInfo.label, tone: targetInfo.tone } : null,
    use,
    diagnostic,
  }
}

/** `'ok'` -> `'gs-status--ok'`；`'plain'` / 空值 -> `''` */
export function toneClass(tone: string): string {
  return tone && tone !== 'plain' ? `gs-status--${tone}` : ''
}

/** 退出原因（后端 B10）-> 中文；未知或空值返回空串。 */
export function exitReasonLabel(reason?: string | null): string {
  switch (reason) {
    case 'completed':
      return '正常完成'
    case 'user_cancelled':
      return '已由用户取消'
    case 'nonconvergence_stop':
      return '连续两期不收敛，已自动停止'
    case 'process_exit':
      return '模型进程异常退出'
    case 'run_error':
      return '运行出错'
    default:
      return ''
  }
}

/**
 * GCAM 只在正常收尾时写结果库：中途停掉的运行一份结果都没有，已算完的年份也查不到。
 * 勾选项旁的提示与约定文档 B10 一节逐字一致。
 */
export const EARLY_STOP_NO_DB_NOTE = '提前停止的运行不会生成结果库。'
export const EARLY_END_NO_DB_TITLE = '该运行提前结束，没有结果库'
export const EARLY_END_NO_DB_DETAIL =
  'GCAM 只在正常算完时写入结果，已算完的年份也查不到。需要截至某一年的结果，可以用同样的设置把停止年改成那一年重新运行。'

/**
 * 运行是否「提前结束、没有结果库」：自动停止、用户取消、进程异常退出（B10），
 * 以及 B10 之前没有退出原因的已取消记录。已经能查结果的运行一律不算。
 */
export function endedEarlyWithoutResults(
  run?: (RunLike & { exit_reason?: string | null }) | null,
): boolean {
  if (!run || run.results_available === true) return false
  const reason = run.exit_reason
  if (reason === 'nonconvergence_stop' || reason === 'user_cancelled' || reason === 'process_exit') return true
  return !reason && run.status === 'cancelled'
}

/** 分期不收敛告警（后端 B9）的主文案：优先用后端 message，否则按期号拼。 */
export function solverAlertText(alert?: SolverAlert | null): string {
  if (!alert) return ''
  const message = typeof alert.message === 'string' ? alert.message : ''
  if (message.trim()) return message
  const period = alert.period
  const year = alert.year
  let text: string
  if (period == null) text = '有计算期未收敛'
  else if (year == null) text = `第 ${period} 期未收敛`
  else text = `第 ${period} 期（${year} 年）未收敛`
  const streak = alert.consecutive_failed_periods
  if (streak != null && Number(streak) >= 2) text += `，已连续 ${streak} 期`
  return text
}

/** 告警下方的灰色细节行：只拼有值的字段。 */
export function solverAlertDetail(alert?: SolverAlert | null): string {
  if (!alert) return ''
  const parts: string[] = []
  if (alert.dispatch != null) parts.push(`第 ${alert.dispatch} 次试算`)
  const iterations = Number(alert.iterations)
  if (alert.iterations != null && Number.isFinite(iterations)) {
    parts.push(`迭代 ${iterations.toLocaleString('en-US')} 次`)
  }
  return parts.join(' · ')
}
