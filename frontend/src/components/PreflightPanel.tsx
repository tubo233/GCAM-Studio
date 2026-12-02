import React from 'react'
import { Alert, Space, Typography } from 'antd'
import type { PreflightIssue, PreflightReport } from '../types'

const { Text } = Typography

function IssueList({ issues }: { issues: PreflightIssue[] }) {
  return (
    <ul style={{ margin: 0, paddingInlineStart: 18 }}>
      {issues.map((issue, index) => (
        <li key={`${issue.code}-${index}`}>
          <Text>{issue.message}</Text>
        </li>
      ))}
    </ul>
  )
}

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
          {errorList.map((issue, index) => (
            <div key={`${issue.code}-${index}`}>
              <p className="gs-pf__err-text">{issue.message}</p>
              {issueHint(issue) && <p className="gs-pf__err-hint">{issueHint(issue)}</p>}
            </div>
          ))}
        </div>
      )}

      {reminderList.length > 0 && (
        <ul className="gs-pf__list">
          {reminderList.map((issue, index) => (
            <li className="gs-pf__item" key={`${issue.code}-${index}`}>
              <span className="gs-pf__dot" />
              <span>{issue.message}</span>
            </li>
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
          description={<IssueList issues={errors} />}
        />
      )}
      {warnings.length > 0 && (
        <Alert
          type="warning"
          showIcon
          message={`输入提示（${warnings.length}）`}
          description={<IssueList issues={warnings} />}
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
