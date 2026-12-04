import React, { useEffect, useRef, useState } from 'react'
import { Alert, Space, Typography } from 'antd'
import { useNavigate } from 'react-router-dom'
import type { PreflightFix, PreflightIssue, PreflightReport } from '../types'
import { fixToPath, issueFixes, splitIssueMessage } from '../utils/fixTargets'
import { ccsReminderText } from './CcsStorageDetail'
import './PreflightPanel.css'

const { Text } = Typography

function issueHint(issue: PreflightIssue) {
  const raw = issue as PreflightIssue & { hint?: string }
  return raw.hint || issue.detail || ''
}

function sourceText(report: PreflightReport) {
  const kind =
    report.source?.kind === 'build' || report.source?.kind === 'stale-build'
      ? `XML 构建${report.source.build_id ? ` ${report.source.build_id}` : ''}${report.source.stale ? '（已过期）' : ''}`
      : report.source?.kind === 'baseline'
        ? '基线 XML'
        : report.source?.kind === 'draft'
          ? '编辑预览'
          : report.source?.kind === 'rebuild-preview'
            ? '强制重建预览'
            : '本次运行配置'
  return `${kind} · ${report.source?.message}`
}

/** 处理建议：默认只露出两行，超长时给「展开 / 收起」。 */
function HintText({ text }: { text: string }) {
  const [open, setOpen] = useState(false)
  const [overflow, setOverflow] = useState(false)
  const ref = useRef<HTMLParagraphElement | null>(null)

  useEffect(() => {
    if (open) return
    const el = ref.current
    if (!el) return
    const measure = () => {
      if (el.scrollHeight - el.clientHeight > 1) setOverflow(true)
    }
    measure()
    window.addEventListener('resize', measure)
    return () => window.removeEventListener('resize', measure)
  }, [open, text])

  if (!text) return null
  return (
    <>
      <p ref={ref} className={`pfx-hint${open ? '' : ' pfx-hint--clamp'}`}>
        {text}
      </p>
      {(overflow || open) && (
        <button
          type="button"
          className="pfx-hint__toggle"
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
        >
          {open ? '收起' : '展开'}
        </button>
      )}
    </>
  )
}

/** 一条问题底部的按钮行：主按钮「去修改」，其余用次要文字按钮。 */
function FixButtons({ issue }: { issue: PreflightIssue }) {
  const navigate = useNavigate()
  const fixes = issueFixes(issue)
  if (!fixes.length) return null
  const go = (fix: PreflightFix) => {
    const path = fixToPath(fix)
    if (path) navigate(path)
  }
  const [primary, ...others] = fixes
  return (
    <div className="pfx-actions">
      <button type="button" className="pfx-primary" onClick={() => go(primary)}>
        去修改：{primary.label} →
      </button>
      {others.map((fix, index) => (
        <button
          type="button"
          key={`${fix.view}-${index}`}
          className="pfx-link"
          onClick={() => go(fix)}
        >
          {fix.label}
        </button>
      ))}
    </div>
  )
}

/** 必须处理的问题：正文 + 处理建议 + 去修改按钮。 */
function ErrorIssue({ issue }: { issue: PreflightIssue }) {
  const { title, detail } = splitIssueMessage(issue.message, issueHint(issue))
  return (
    <div>
      <p className="pfx-issue__text pfx-issue__text--title">{title}</p>
      <HintText text={detail} />
      <FixButtons issue={issue} />
    </div>
  )
}

/** 提醒项：正文 + 右侧「去看看」。 */
function WarningIssue({ issue, report }: { issue: PreflightIssue; report?: PreflightReport | null }) {
  const navigate = useNavigate()
  const fix = issueFixes(issue)[0]
  const path = fix ? fixToPath(fix) : ''
  return (
    <li className="pfx-warn">
      <span className="gs-pf__dot" />
      <span className="pfx-warn__text">{ccsReminderText(issue, report?.ccs_storage)}</span>
      {path && (
        <button type="button" className="pfx-look" onClick={() => navigate(path)}>
          去看看
        </button>
      )}
    </li>
  )
}

function AsidePanel({ report, titleId }: { report?: PreflightReport | null; titleId: string }) {
  const errors = report?.errors || []
  const warnings = report?.warnings || []
  const blocking = !!report?.blocking
  const errorList = blocking ? errors : []
  const reminderList = [...(blocking ? [] : errors), ...warnings]

  const chip = !report
    ? { tone: 'muted', text: '检查中…' }
    : blocking
      ? { tone: 'err', text: '必须处理' }
      : reminderList.length
        ? { tone: 'warn', text: `${reminderList.length} 条提醒` }
        : { tone: 'ok', text: '通过' }

  return (
    <section
      className="gs-card gs-side-card"
      aria-labelledby={titleId}
      style={blocking ? { borderColor: 'var(--gs-err-border)' } : undefined}
    >
      <div className="gs-side-head">
        <h2 id={titleId} className="gs-side-title">
          运行前检查
        </h2>
        <span className={`gs-chip gs-chip--${chip.tone} gs-pf__chip`}>
          <span className="gs-pf__chip-dot" />
          {chip.text}
        </span>
      </div>

      {errorList.length > 0 && (
        <div className="gs-pf__err" role="alert">
          <span className="gs-pf__err-title">必须处理</span>
          <div className="pfx-issues">
            {errorList.map((issue, index) => (
              <ErrorIssue key={`${issue.code}-${index}`} issue={issue} />
            ))}
          </div>
        </div>
      )}

      {reminderList.length > 0 && (
        <ul className="pfx-list">
          {reminderList.map((issue, index) => (
            <WarningIssue key={`${issue.code}-${index}`} issue={issue} report={report} />
          ))}
        </ul>
      )}

      {report?.source?.message && <span className="gs-pf__foot">检查依据：{sourceText(report)}</span>}
    </section>
  )
}

export default function PreflightPanel({
  report,
  showOk = false,
  variant = 'default',
  titleId = 'gs-preflight-title',
}: {
  report?: PreflightReport | null
  showOk?: boolean
  variant?: 'default' | 'aside'
  titleId?: string
}) {
  if (variant === 'aside') return <AsidePanel report={report} titleId={titleId} />
  if (!report) return null
  const errors = report.errors || []
  const warnings = report.warnings || []
  if (!errors.length && !warnings.length) {
    return showOk ? <Alert type="success" showIcon message="输入预检通过。" /> : null
  }
  return (
    <Space direction="vertical" size={8} style={{ width: '100%' }}>
      {errors.length > 0 && (
        <Alert
          type={report.blocking ? 'error' : 'warning'}
          showIcon
          message={
            report.blocking
              ? `运行前检查发现 ${errors.length} 个必须处理的问题`
              : `输入预检发现 ${errors.length} 个问题（当前来源不是最终运行输入，暂不阻止）`
          }
          description={
            <div className="pfx-issues">
              {errors.map((issue, index) => (
                <ErrorIssue key={`${issue.code}-${index}`} issue={issue} />
              ))}
            </div>
          }
        />
      )}
      {warnings.length > 0 && (
        <Alert
          type="warning"
          showIcon
          message={`输入提示（${warnings.length}）`}
          description={
            <ul className="pfx-list">
              {warnings.map((issue, index) => (
                <WarningIssue key={`${issue.code}-${index}`} issue={issue} report={report} />
              ))}
            </ul>
          }
        />
      )}
      {report.source?.message && (
        <Text type="secondary" style={{ fontSize: 12 }}>
          预检来源：{sourceText(report)}
        </Text>
      )}
    </Space>
  )
}
