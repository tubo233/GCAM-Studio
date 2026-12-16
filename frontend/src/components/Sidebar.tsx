import React, { useMemo, useState } from 'react'
import { Button, Input, Popover } from 'antd'
import {
  AppstoreOutlined,
  CheckOutlined,
  DashboardOutlined,
  FolderOpenOutlined,
  GlobalOutlined,
  RobotOutlined,
  SearchOutlined,
  SettingOutlined,
  SwapOutlined,
} from '@ant-design/icons'
import { useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import { useProfiles } from '../context/ProfileContext'
import { describeWorkflowSteps, useWorkflowStatus } from '../context/WorkflowStatusContext'
import { useCapabilities } from '../context/CapabilitiesContext'
import { isLocalConsole } from '../localAccess'
import PeriodProgress, { periodInfo } from './PeriodProgress'
import { PARAM_VIEWS, paramViewPath, parseParamView } from '../pages/params/SubNav'

/** 步骤状态小字的色调 -> 样式修饰名 */
function subMod(tone: string): string {
  return tone && tone !== 'plain' ? `gs-side__step-sub--${tone}` : ''
}

export default function Sidebar() {
  const nav = useNavigate()
  const { pathname } = useLocation()
  const [searchParams] = useSearchParams()
  const { profiles, active, activeId, setActiveId, reload } = useProfiles()
  const status = useWorkflowStatus()
  const { canUseAgent } = useCapabilities()
  const localConsole = isLocalConsole()

  // 第 2 步的 5 个子页（与页头子导航同一份口径）
  const paramView = parseParamView(searchParams.get('view'))

  const [pickerOpen, setPickerOpen] = useState(false)
  const [query, setQuery] = useState('')

  const hasProfile = !!activeId

  /** 精确匹配路径或其子路径 */
  const onPath = (prefixes: string[]) =>
    prefixes.some((p) => pathname === p || pathname.startsWith(`${p}/`))

  const overviewActive = onPath(['/overview'])
  const libraryActive = onPath(['/profiles'])
  const agentActive = onPath(['/agent'])
  const settingsActive = onPath(['/settings'])
  const navActive = onPath(['/nav'])

  const filteredProfiles = useMemo(() => {
    const q = query.trim().toLowerCase()
    if (!q) return profiles
    return profiles.filter((p) => String(p.name || '').toLowerCase().includes(q))
  }, [profiles, query])

  // 四步状态行：与总览页共用同一份口径
  const steps = useMemo(() => describeWorkflowSteps(status), [status])

  // 底部运行中卡片
  const activeJobRun = useMemo(() => {
    if (!status.activeJob) return undefined
    const pid = (status.activeJob as any).profile_id || activeId
    return status.runs.find((r) => r.status === 'running' && (!pid || r.profile_id === pid))
  }, [status.activeJob, status.runs, activeId])

  const jobPercent = useMemo(() => {
    const raw = Number(status.activeJob?.progress ?? 0)
    if (!Number.isFinite(raw) || raw <= 0) return 0
    const pct = raw <= 1 ? raw * 100 : raw
    return Math.max(0, Math.min(100, Math.round(pct)))
  }, [status.activeJob])

  const progress = useMemo(() => periodInfo(activeJobRun), [activeJobRun])
  const completedPeriods = progress.completed ?? 0
  const currentYear = progress.currentYear

  const runSubline =
    currentYear != null
      ? `求解 ${currentYear} 年 · 已完成 ${completedPeriods} 期`
      : progress.total != null
        ? `已完成 ${completedPeriods} / ${progress.total} 期`
        : `进度 ${jobPercent}%`

  const profileName = active?.name || activeId
  const profileHint: { text: string; tone: string } = (() => {
    if (status.pendingChanges > 0) return { text: `${status.pendingChanges} 项改动尚未运行`, tone: 'warn' }
    if (status.neverRun) return { text: '尚未运行', tone: 'muted' }
    if (status.inputChanges?.recorded) return { text: '与上次运行一致', tone: 'ok' }
    return { text: hasProfile ? '尚未运行' : '尚未选择情景', tone: 'muted' }
  })()

  const pickerContent = (
    <div className="gs-side__picker">
      <Input
        prefix={<SearchOutlined style={{ color: 'var(--gs-text-3)' }} />}
        placeholder="搜索情景"
        value={query}
        allowClear
        onChange={(e) => setQuery(e.target.value)}
        aria-label="搜索情景"
      />
      <div className="gs-side__picker-list">
        {filteredProfiles.length === 0 && (
          <div className="gs-help" style={{ padding: '6px 10px' }}>
            {profiles.length ? '没有匹配的情景' : '还没有情景，先去创建一个'}
          </div>
        )}
        {filteredProfiles.map((p) => (
          <button
            key={p.id}
            type="button"
            className={`gs-side__picker-item${p.id === activeId ? ' is-active' : ''}`}
            onClick={() => {
              setActiveId(p.id)
              setPickerOpen(false)
            }}
            aria-current={p.id === activeId ? 'true' : undefined}
          >
            <span className="gs-side__picker-name">{p.name}</span>
            {p.overlay_files ? (
              <span className="gs-side__picker-meta">{p.overlay_files} 改动</span>
            ) : null}
            {p.id === activeId && <CheckOutlined style={{ fontSize: 13, flex: 'none' }} />}
          </button>
        ))}
      </div>
      <div className="gs-side__picker-footer">
        <Button
          type="link"
          size="small"
          style={{ padding: 0 }}
          onClick={() => {
            setPickerOpen(false)
            nav('/profiles')
          }}
        >
          管理情景库
        </Button>
      </div>
    </div>
  )

  return (
    <nav className="gs-side" aria-label="主导航">
      <div className="gs-side__brand">
        <span className="gs-side__logo" aria-hidden="true">
          <GlobalOutlined style={{ fontSize: 18 }} />
        </span>
        <span className="gs-side__brand-text">
          <span className="gs-side__brand-name">GCAM-China Studio</span>
          <span className="gs-side__brand-sub">
            情景与数据工作台 · v{status.health?.version || '0.3.0'}
          </span>
        </span>
      </div>

      <Popover
        open={pickerOpen}
        onOpenChange={(open) => {
          setPickerOpen(open)
          if (open) reload().catch(() => {})
        }}
        trigger="click"
        placement="bottomLeft"
        content={pickerContent}
      >
        <button
          type="button"
          className="gs-side__profile"
          aria-haspopup="dialog"
          aria-expanded={pickerOpen}
          aria-label={`切换当前情景，当前为 ${profileName || '尚未选择情景'}`}
        >
          <span className="gs-side__profile-top">
            <span className="gs-side__label">当前情景</span>
            <SwapOutlined style={{ fontSize: 16, color: 'var(--gs-text-3)' }} />
          </span>
          <span className="gs-side__profile-name">{profileName || '尚未选择情景'}</span>
          <span className={`gs-side__hint gs-side__hint--${profileHint.tone}`}>
            <span className={`gs-side__dot gs-side__dot--${profileHint.tone}`} aria-hidden="true" />
            {profileHint.text}
          </span>
        </button>
      </Popover>

      <div className="gs-side__group">
        <button
          type="button"
          className={`gs-side__item${navActive ? ' gs-side__item--active' : ''}`}
          aria-current={navActive ? 'page' : undefined}
          onClick={() => nav('/nav')}
        >
          <span className="gs-side__item-icon" aria-hidden="true">
            <AppstoreOutlined />
          </span>
          <span>导航大厅</span>
        </button>
        <button
          type="button"
          className={`gs-side__item${overviewActive ? ' gs-side__item--active' : ''}`}
          aria-current={overviewActive ? 'page' : undefined}
          onClick={() => nav('/overview')}
        >
          <span className="gs-side__item-icon" aria-hidden="true">
            <DashboardOutlined />
          </span>
          <span>工作台总览</span>
        </button>
      </div>

      <div className="gs-side__group">
        <span className="gs-side__heading">工作流程</span>
        {steps.map((step) => {
          const isActive = onPath(step.match)
          const isDone = !isActive && step.done
          return (
            <React.Fragment key={step.num}>
              <button
                type="button"
                className={`gs-side__step${isActive ? ' gs-side__step--active' : ''}`}
                aria-current={isActive ? 'page' : undefined}
                onClick={() => nav(step.to)}
              >
                <span
                  className={`gs-side__step-num${isActive ? ' gs-side__step-num--active' : isDone ? ' gs-side__step-num--done' : ''}`}
                  aria-hidden="true"
                >
                  {isDone ? <CheckOutlined style={{ fontSize: 12 }} /> : step.num}
                </span>
                <span className="gs-side__step-body">
                  <span className="gs-side__step-title">{step.title}</span>
                  <span className={`gs-side__step-sub${subMod(step.subTone) ? ` ${subMod(step.subTone)}` : ''}`}>
                    {step.sub}
                  </span>
                </span>
              </button>
              {step.num === 2 && isActive && (
                <div className="gs-side__sub" aria-label="参数与数据子页">
                  {PARAM_VIEWS.map((entry) => (
                    <button
                      key={entry.key}
                      type="button"
                      className={`gs-side__subitem${paramView === entry.key ? ' is-active' : ''}`}
                      aria-current={paramView === entry.key ? 'page' : undefined}
                      onClick={() => nav(paramViewPath(entry.key))}
                    >
                      <span className="gs-side__subnum" aria-hidden="true">
                        {entry.num}
                      </span>
                      {entry.label}
                    </button>
                  ))}
                </div>
              )}
            </React.Fragment>
          )
        })}
      </div>

      <div className="gs-side__group">
        <span className="gs-side__heading">工具</span>
        <button
          type="button"
          className={`gs-side__item${libraryActive ? ' gs-side__item--active' : ''}`}
          aria-current={libraryActive ? 'page' : undefined}
          onClick={() => nav('/profiles')}
        >
          <span className="gs-side__item-icon" aria-hidden="true">
            <FolderOpenOutlined />
          </span>
          <span>情景库</span>
          <span className="gs-side__item-meta">{profiles.length}</span>
        </button>
        {canUseAgent && (
          <button
            type="button"
            className={`gs-side__item${agentActive ? ' gs-side__item--active' : ''}`}
            aria-current={agentActive ? 'page' : undefined}
            onClick={() => nav('/agent')}
          >
            <span className="gs-side__item-icon" aria-hidden="true">
              <RobotOutlined />
            </span>
            <span>AI 智能体</span>
          </button>
        )}
        {localConsole && (
          <button
            type="button"
            className={`gs-side__item${settingsActive ? ' gs-side__item--active' : ''}`}
            aria-current={settingsActive ? 'page' : undefined}
            onClick={() => nav('/settings')}
          >
            <span className="gs-side__item-icon" aria-hidden="true">
              <SettingOutlined />
            </span>
            <span>环境设置</span>
            {status.health && (
              <span
                className={`gs-side__item-meta ${status.envReady ? 'gs-side__item-meta--ok' : 'gs-side__item-meta--err'}`}
              >
                <span
                  className={`gs-side__dot ${status.envReady ? 'gs-side__dot--ok' : 'gs-side__dot--err'}`}
                  aria-hidden="true"
                />
                {status.envReady ? '就绪' : '待检查'}
              </span>
            )}
          </button>
        )}
      </div>

      {status.activeJob && (
        <button
          type="button"
          className="gs-side__run"
          onClick={() => nav('/runs')}
          aria-label={`${status.activeJob.status === 'queued' ? '排队中' : '正在运行'}：${status.activeJob.title || status.activeJob.kind}，前往检查与运行`}
        >
          <span className="gs-side__run-state">
            <span className="gs-side__run-dot" aria-hidden="true" />
            {status.activeJob.status === 'queued' ? '排队中' : '正在运行'}
          </span>
          <span className="gs-side__run-title">{status.activeJob.title || status.activeJob.kind}</span>
          <PeriodProgress
            completed={progress.completed}
            total={progress.total}
            currentYear={progress.currentYear}
            progress={jobPercent}
            startYear={progress.years?.[0]}
            endYear={progress.years && progress.years.length ? progress.years[progress.years.length - 1] : undefined}
          />
          <span className="gs-side__run-sub">{runSubline}</span>
        </button>
      )}
    </nav>
  )
}
