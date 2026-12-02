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

export default function PreflightPanel({
  report,
  showOk = false,
}: {
  report?: PreflightReport | null
  showOk?: boolean
}) {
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
          预检来源：{report.source.kind === 'build' || report.source.kind === 'stale-build'
            ? `XML 构建${report.source.build_id ? ` ${report.source.build_id}` : ''}${report.source.stale ? '（已过期）' : ''}`
            : report.source.kind === 'baseline'
              ? '基线 XML'
              : report.source.kind === 'draft'
                ? '编辑预览'
                : report.source.kind === 'rebuild-preview'
                  ? '强制重建预览'
                  : '本次运行配置'}
          {' · '}
          {report.source.message}
        </Text>
      )}
    </Space>
  )
}
