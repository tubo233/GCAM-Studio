import React from 'react'
import { Space } from 'antd'
import { useProfiles } from '../context/ProfileContext'

export interface WorkflowStepMeta {
  step: number
  key: string
  short: string
  title: string
  desc: string
  optional?: boolean
}

/** 新流程只有 4 步：选择情景已移到侧栏情景卡片与「情景库」页（工具，不编号）。 */
export const WORKFLOW_STEPS: WorkflowStepMeta[] = [
  {
    step: 1,
    key: '/scenario',
    short: '情景设定',
    title: '情景设定',
    desc: '选择社会经济路线，启用政策与约束，决定是否搜索全球气候目标。',
  },
  {
    step: 2,
    key: '/parameters',
    short: '参数与数据',
    title: '参数与数据',
    desc: '按需调整人口、GDP、技术成本与效率或底层 CSV；不需要可以直接跳过。',
    optional: true,
  },
  {
    step: 3,
    key: '/runs',
    short: '检查与运行',
    title: '检查与运行',
    desc: '核对相比上次运行的改动，选择运行方式并跟踪求解进度。',
  },
  {
    step: 4,
    key: '/results',
    short: '结果与对比',
    title: '结果与对比',
    desc: '从完成的运行中查询指标、画图，并在多个运行之间对比。',
  },
]

export const WORKFLOW_STEP_COUNT = WORKFLOW_STEPS.length

export function stepForPath(pathname: string): number | null {
  if (pathname.startsWith('/scenario') || pathname.startsWith('/model-config') || pathname.startsWith('/policy')) return 1
  if (
    pathname.startsWith('/parameters') ||
    pathname.startsWith('/parameter-table') ||
    pathname.startsWith('/data') ||
    pathname.startsWith('/xml')
  ) {
    return 2
  }
  if (pathname.startsWith('/runs')) return 3
  if (pathname.startsWith('/results') || pathname.startsWith('/compare')) return 4
  return null
}

export function StepHeader({
  step,
  eyebrow,
  title,
  description,
  tags,
  extra,
}: {
  step?: number
  eyebrow?: React.ReactNode
  title: string
  description?: string
  tags?: React.ReactNode
  extra?: React.ReactNode
}) {
  const { active } = useProfiles()
  const eyebrowText =
    step !== undefined
      ? `第 ${step} 步 / 共 ${WORKFLOW_STEP_COUNT} 步${active?.name ? ` · ${active.name}` : ''}`
      : eyebrow

  return (
    <div className="step-header">
      <div className="step-header-main">
        {eyebrowText && <span className="step-header-eyebrow">{eyebrowText}</span>}
        <div className="step-header-title-row">
          <h1 className="step-header-title">{title}</h1>
          {tags}
        </div>
        {description && <p className="step-header-desc">{description}</p>}
      </div>
      {extra && <Space wrap>{extra}</Space>}
    </div>
  )
}
