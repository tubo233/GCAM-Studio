import React, { useEffect, useMemo } from 'react'
import { useNavigate } from 'react-router-dom'
import ReactECharts from 'echarts-for-react'
import * as echarts from 'echarts'
import {
  CheckOutlined,
  DatabaseOutlined,
  FolderOpenOutlined,
  GlobalOutlined,
  HomeOutlined,
  RobotOutlined,
  SettingOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons'
import { useProfiles } from '../context/ProfileContext'
import { describeWorkflowSteps, useWorkflowStatus } from '../context/WorkflowStatusContext'
import { useCapabilities } from '../context/CapabilitiesContext'
import { isLocalConsole } from '../localAccess'
import { describeRunStatus } from '../utils/runStatus'
import './Nav.css'

/* ============================================================================
 * 导航大厅
 *
 * 独立的一屏「驾驶舱」：不套 AppLayout，用深色科技风把四步工作流和工具
 * 全部摊在一张图上，点任意节点直接进入对应页面。
 *
 * 全部数据都取自现成的上下文（WorkflowStatusContext / ProfileContext /
 * CapabilitiesContext），不新增任何后端接口，也不改动既有页面的逻辑。
 * ========================================================================== */

/** 顶栏 / 底栏用的中性色与状态色（与全局 --gs-* 令牌同名语义但值偏暗底）。 */
const C = {
  text: '#E4F2FF',
  dim: '#8CB4D4',
  faint: '#5D89AD',
  cyan: '#38BDF8',
  cyanSoft: '#7DD3FC',
  ok: '#34D399',
  warn: '#FBBF24',
  err: '#F87171',
  grid: 'rgba(56,189,248,0.12)',
}

/** 步骤 / 运行的状态色调 -> 暗底上的可读色。 */
function toneColor(tone: string): string {
  switch (tone) {
    case 'ok':
      return C.ok
    case 'run':
      return C.cyan
    case 'warn':
      return C.warn
    case 'err':
      return C.err
    default:
      return C.dim
  }
}

/** 正六边形顶点（尖角朝左右），返回可直接喂给 <polygon> 的点串。 */
function hexPoints(cx: number, cy: number, r: number): string {
  return Array.from({ length: 6 }, (_, i) => {
    const ang = (Math.PI / 3) * i
    return `${(cx + r * Math.cos(ang)).toFixed(1)},${(cy + r * Math.sin(ang)).toFixed(1)}`
  }).join(' ')
}

/** 星图中四个步骤节点的位置（viewBox 1000 x 560 的四角）。 */
const NODE_POS = [
  { x: 168, y: 132 },
  { x: 832, y: 132 },
  { x: 832, y: 428 },
  { x: 168, y: 428 },
]

/** 运行状态归类：用于右侧堆叠面积图。 */
function runCategory(run: any): string {
  const status = String(run?.status ?? '').toLowerCase()
  if (status === 'running' || status === 'queued') return '进行中'
  if (status === 'failed' || status === 'error') return '失败'
  const view = describeRunStatus(run)
  if (status === 'success' && !view.diagnostic) return '完成'
  if (view.diagnostic) return '仅供诊断'
  return '其他'
}

/** `2026-12-03T09:08:35+00:00` -> `12-03 09:08`；取不到就退回短横线。 */
function shortStamp(value?: string | null): string {
  const s = String(value || '')
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(s)
  return m ? `${m[2]}-${m[3]} ${m[4]}:${m[5]}` : s.slice(0, 5) || '—'
}

export default function Nav() {
  const nav = useNavigate()
  const { profiles, active } = useProfiles()
  const status = useWorkflowStatus()
  const { canUseAgent } = useCapabilities()
  const localConsole = isLocalConsole()

  const { refresh, runs, results, health } = status

  // 与总览页一样，进页面刷一次；其余数据由 WorkflowStatusContext 统一维护
  useEffect(() => {
    refresh()
  }, [refresh])

  const steps = useMemo(() => describeWorkflowSteps(status), [status])
  const doneCount = steps.filter((s) => s.done).length
  const progress = Math.round((doneCount / Math.max(1, steps.length)) * 100)

  /* ===================== 左列：情景库 / 结果用途 / 运行耗时 ===================== */

  const libraryDonut = useMemo(() => {
    const data = [
      { name: '情景', value: profiles.length },
      { name: '运行记录', value: runs.length },
      { name: '结果', value: results.length },
    ].filter((d) => d.value > 0)
    const total = data.reduce((s, d) => s + d.value, 0)
    return {
      tooltip: { trigger: 'item' },
      legend: {
        bottom: 0,
        itemWidth: 9,
        itemHeight: 9,
        itemGap: 12,
        textStyle: { color: C.dim, fontSize: 11 },
      },
      series: [
        {
          type: 'pie',
          radius: ['52%', '76%'],
          center: ['50%', '42%'],
          avoidLabelOverlap: true,
          label: {
            show: true,
            position: 'center',
            formatter: `{a|${total}}\n{b|项}`,
            rich: {
              a: { color: C.text, fontSize: 21, fontWeight: 700, lineHeight: 27 },
              b: { color: C.faint, fontSize: 10.5 },
            },
          },
          emphasis: { label: { show: true } },
          data: data.map((d, i) => ({
            ...d,
            itemStyle: { color: [C.cyan, C.ok, C.warn][i % 3] },
          })),
        },
      ],
    }
  }, [profiles.length, runs.length, results.length])

  // 结果用途分布：按全局结果列表统计（与右侧「结果数据规模」同口径）。
  // `status.resultCounts` 只统计当前情景，这里要展示全量，所以自己算一遍。
  const usageSplit = useMemo(() => {
    const runById = new Map(runs.map((r) => [r.run_id, r]))
    let conclusive = 0
    let diagnostic = 0
    for (const item of results) {
      const run = runById.get(String(item?.run_id || ''))
      if (!run) {
        // 找不到对应运行记录时按「可用于结论」计，避免全部落进诊断
        conclusive += 1
        continue
      }
      const view = describeRunStatus(run)
      if (view.diagnostic) diagnostic += 1
      else conclusive += 1
    }
    return { conclusive, diagnostic, total: conclusive + diagnostic }
  }, [runs, results])

  const usageDonut = useMemo(() => {
    const data = [
      { name: '可用于结论', value: usageSplit.conclusive },
      { name: '仅供诊断', value: usageSplit.diagnostic },
    ].filter((d) => d.value > 0)
    const total = usageSplit.total
    return {
      tooltip: { trigger: 'item' },
      legend: {
        bottom: 0,
        itemWidth: 9,
        itemHeight: 9,
        itemGap: 12,
        textStyle: { color: C.dim, fontSize: 11 },
      },
      series: [
        {
          type: 'pie',
          radius: ['52%', '76%'],
          center: ['50%', '42%'],
          label: {
            show: true,
            position: 'center',
            formatter: `{a|${total}}\n{b|份结果}`,
            rich: {
              a: { color: C.text, fontSize: 21, fontWeight: 700, lineHeight: 27 },
              b: { color: C.faint, fontSize: 10.5 },
            },
          },
          emphasis: { label: { show: true } },
          data: data.map((d, i) => ({
            ...d,
            itemStyle: { color: [C.ok, C.warn][i % 2] },
          })),
        },
      ],
    }
  }, [usageSplit.conclusive, usageSplit.diagnostic, usageSplit.total])

  const runCostBar = useMemo(() => {
    const recent = [...runs]
      .sort((a, b) => String(a.created_at || '').localeCompare(String(b.created_at || '')))
      .slice(-5)
    // 标签用「日期 + 情景名首词」；太长时截断，避免旋转后溢出面板
    const labels = recent.map((r) => {
      const day = shortStamp(r.created_at).split(' ')[0]
      const scene = r.scenario_name || String(r.run_id).slice(-6)
      return `${day} ${scene}`.length > 13 ? `${day} ${scene.slice(0, 8)}…` : `${day} ${scene}`
    })
    const values = recent.map((r) => Number(r.elapsed_sec || 0) / 60)
    const colors = recent.map((r) => {
      const view = describeRunStatus(r)
      return toneColor(view.run.tone === 'plain' ? (r.status === 'success' ? 'ok' : 'muted') : view.run.tone)
    })
    return {
      grid: { left: 34, right: 10, top: 16, bottom: 46 },
      tooltip: {
        trigger: 'axis',
        valueFormatter: (v: number) => `${Number(v).toFixed(1)} 分钟`,
      },
      xAxis: {
        type: 'category',
        data: labels,
        axisLabel: {
          color: C.dim,
          fontSize: 9.5,
          interval: 0,
          rotate: 34,
          hideOverlap: true,
          formatter: (v: string) => (v.length > 12 ? `${v.slice(0, 12)}…` : v),
        },
        axisTick: { show: false },
        axisLine: { lineStyle: { color: C.grid } },
      },
      yAxis: {
        type: 'value',
        name: '分钟',
        nameTextStyle: { color: C.faint, fontSize: 10, padding: [0, 0, 0, -10] },
        axisLabel: { color: C.dim, fontSize: 10 },
        splitLine: { lineStyle: { color: C.grid } },
      },
      series: [
        {
          type: 'bar',
          barWidth: '46%',
          data: values.map((v, i) => ({ value: v, itemStyle: { color: colors[i], borderRadius: [3, 3, 0, 0] } })),
        },
      ],
    }
  }, [runs])

  /* ===================== 右列：结果规模 / 运行状态演化 ===================== */

  const resultTrend = useMemo(() => {
    const list = [...results]
      .sort((a, b) => String(a.created_at || '').localeCompare(String(b.created_at || '')))
      .slice(-8)
    return {
      grid: { left: 44, right: 14, top: 20, bottom: 28 },
      tooltip: { trigger: 'axis' },
      xAxis: {
        type: 'category',
        boundaryGap: false,
        data: list.map((r) => shortStamp(r.created_at)),
        axisLabel: { color: C.dim, fontSize: 10, hideOverlap: true },
        axisTick: { show: false },
        axisLine: { lineStyle: { color: C.grid } },
      },
      yAxis: {
        type: 'value',
        name: '行',
        nameTextStyle: { color: C.faint, fontSize: 10, padding: [0, 0, 0, -6] },
        axisLabel: { color: C.dim, fontSize: 10 },
        splitLine: { lineStyle: { color: C.grid } },
      },
      series: [
        {
          type: 'line',
          smooth: true,
          symbolSize: 5,
          data: list.map((r) => Number(r.rows || 0)),
          lineStyle: { color: C.cyan, width: 2 },
          itemStyle: { color: C.cyanSoft },
          areaStyle: {
            color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
              { offset: 0, color: 'rgba(56,189,248,0.34)' },
              { offset: 1, color: 'rgba(56,189,248,0.02)' },
            ]),
          },
        },
      ],
    }
  }, [results])

  const statusArea = useMemo(() => {
    const list = [...runs]
      .sort((a, b) => String(a.created_at || '').localeCompare(String(b.created_at || '')))
      .slice(-10)
    const cats = ['完成', '仅供诊断', '失败', '进行中']
    const colors: Record<string, string> = {
      完成: C.ok,
      仅供诊断: C.warn,
      // 失败用暗红而不是亮红：面积图整块铺色时亮红过于刺眼
      失败: '#C2544D',
      进行中: C.cyan,
    }
    const acc: Record<string, number> = { 完成: 0, 仅供诊断: 0, 失败: 0, 进行中: 0 }
    const series = cats.map((cat) => {
      const data = list.map((r) => {
        if (runCategory(r) === cat) acc[cat] += 1
        return acc[cat]
      })
      return {
        name: cat,
        type: 'line' as const,
        stack: 'runs',
        smooth: true,
        symbol: 'none',
        lineStyle: { color: colors[cat], width: 1.6 },
        itemStyle: { color: colors[cat] },
        areaStyle: { opacity: 0.22 },
        data,
      }
    })
    return {
      grid: { left: 34, right: 14, top: 20, bottom: 40 },
      tooltip: { trigger: 'axis' },
      legend: {
        bottom: 0,
        itemWidth: 8,
        itemHeight: 8,
        itemGap: 8,
        textStyle: { color: C.dim, fontSize: 10 },
      },
      xAxis: {
        type: 'category',
        boundaryGap: false,
        data: list.map((r) => shortStamp(r.created_at)),
        axisLabel: { color: C.dim, fontSize: 10, hideOverlap: true },
        axisTick: { show: false },
        axisLine: { lineStyle: { color: C.grid } },
      },
      yAxis: {
        type: 'value',
        name: '累计',
        nameTextStyle: { color: C.faint, fontSize: 10, padding: [0, 0, 0, -6] },
        axisLabel: { color: C.dim, fontSize: 10 },
        splitLine: { lineStyle: { color: C.grid } },
      },
      series,
    }
  }, [runs])

  /* ===================== 工具入口 ===================== */

  const tools = useMemo(() => {
    const list: { key: string; label: string; icon: React.ReactNode; to: string; hint: string }[] = [
      {
        key: 'library',
        label: '情景库',
        icon: <FolderOpenOutlined />,
        to: '/profiles',
        hint: `${profiles.length} 个情景`,
      },
    ]
    if (canUseAgent) {
      list.push({
        key: 'agent',
        label: 'AI 智能体',
        icon: <RobotOutlined />,
        to: '/agent',
        hint: '自然语言查数与报告',
      })
    }
    if (localConsole) {
      list.push({
        key: 'settings',
        label: '环境设置',
        icon: <SettingOutlined />,
        to: '/settings',
        hint: status.envReady ? '运行环境就绪' : '运行环境待检查',
      })
    }
    return list
  }, [profiles.length, canUseAgent, localConsole, status.envReady])

  const activeJob = status.activeJob

  return (
    <div className="gs-nav">
      {/* ===================== 顶栏 ===================== */}
      <header className="gs-nav__top">
        <div className="gs-nav__top-left">
          <span className="gs-nav__tab is-active">{active?.name || '尚未选择情景'}</span>
          {status.sspLabel && <span className="gs-nav__tab">{status.sspLabel}</span>}
          <span className="gs-nav__tab">{status.enabledPolicies} 项政策</span>
          <span className="gs-nav__tab">{status.overlayChanges} 项覆盖</span>
        </div>

        <div className="gs-nav__brand">
          <span className="gs-nav__brand-title">情景与数据工作台</span>
          <span className="gs-nav__brand-sub">SCENARIO &amp; DATA WORKBENCH</span>
        </div>

        <div className="gs-nav__top-right">
          {activeJob && (
            <button
              type="button"
              className="gs-nav__live"
              onClick={() => nav('/runs')}
              title="有任务正在运行，点击查看进度"
            >
              <span className="gs-nav__live-dot" aria-hidden="true" />
              {activeJob.status === 'queued' ? '排队中' : '运行中'}
            </button>
          )}
          <span className={`gs-nav__badge${status.envReady ? ' is-ok' : ''}`}>
            {status.envReady ? '环境就绪' : '环境待检查'}
          </span>
          <span className="gs-nav__badge">v{health?.version || '0.3.0'}</span>
          <button type="button" className="gs-nav__enter" onClick={() => nav('/overview')}>
            进入总览 <span aria-hidden="true">→</span>
          </button>
        </div>
      </header>

      {/* ===================== 主体三栏 ===================== */}
      <div className="gs-nav__body">
        {/* ---------- 左列 ---------- */}
        <div className="gs-nav__col">
          <section className="gs-nav__panel">
            <h2 className="gs-nav__panel-title">情景库概览</h2>
            <div className="gs-nav__chart">
              <ReactECharts option={libraryDonut} notMerge opts={{ renderer: 'canvas' }} style={{ height: '100%', width: '100%' }} />
            </div>
          </section>

          <section className="gs-nav__panel">
            <h2 className="gs-nav__panel-title">结果用途分布</h2>
            <div className="gs-nav__chart">
              {usageSplit.total > 0 ? (
                <ReactECharts option={usageDonut} notMerge opts={{ renderer: 'canvas' }} style={{ height: '100%', width: '100%' }} />
              ) : (
                <div className="gs-nav__empty">还没有可查询的结果，先完成一次运行</div>
              )}
            </div>
          </section>

          <section className="gs-nav__panel">
            <h2 className="gs-nav__panel-title">最近运行耗时</h2>
            <div className="gs-nav__chart">
              {runs.length > 0 ? (
                <ReactECharts option={runCostBar} notMerge opts={{ renderer: 'canvas' }} style={{ height: '100%', width: '100%' }} />
              ) : (
                <div className="gs-nav__empty">还没有运行记录</div>
              )}
            </div>
          </section>
        </div>

        {/* ---------- 中列：流程星图 ---------- */}
        <div className="gs-nav__col gs-nav__col--center">
          <section className="gs-nav__panel gs-nav__panel--center">
            <div className="gs-nav__center-head">
              <div className="gs-nav__progress">
                <span className="gs-nav__progress-label">当前情景完成度</span>
                <span className="gs-nav__progress-track">
                  <span className="gs-nav__progress-fill" style={{ width: `${progress}%` }} />
                </span>
                <span className="gs-nav__progress-value gs-num">{progress}%</span>
              </div>
              <span className="gs-nav__hint">点击节点进入对应流程</span>
            </div>

            <svg
              className="gs-nav__constellation"
              viewBox="60 40 880 480"
              preserveAspectRatio="xMidYMid meet"
              role="group"
              aria-label="工作流程导航图"
            >
              <defs>
                <radialGradient id="navGlow" cx="50%" cy="50%" r="50%">
                  <stop offset="0%" stopColor="rgba(56,189,248,0.30)" />
                  <stop offset="100%" stopColor="rgba(56,189,248,0)" />
                </radialGradient>
                <linearGradient id="navFlow" x1="0" y1="0" x2="1" y2="1">
                  <stop offset="0%" stopColor={C.cyan} stopOpacity="0.85" />
                  <stop offset="100%" stopColor={C.cyan} stopOpacity="0.15" />
                </linearGradient>
              </defs>

              <circle cx="500" cy="280" r="190" fill="url(#navGlow)" />

              {/* 顺序连线：①→②→③→④ */}
              {[0, 1, 2].map((i) => {
                const a = NODE_POS[i]
                const b = NODE_POS[i + 1]
                return (
                  <line
                    key={`flow-${i}`}
                    x1={a.x}
                    y1={a.y}
                    x2={b.x}
                    y2={b.y}
                    stroke="url(#navFlow)"
                    strokeWidth="1.6"
                    strokeDasharray="7 9"
                    className="gs-nav__dash"
                  />
                )
              })}

              {/* 辐射连线：中心 → 各步骤 */}
              {NODE_POS.map((p, i) => (
                <line
                  key={`radial-${i}`}
                  x1="500"
                  y1="280"
                  x2={p.x}
                  y2={p.y}
                  stroke="rgba(56,189,248,0.28)"
                  strokeWidth="1"
                />
              ))}

              {/* 中心：当前情景 */}
              <g>
                <polygon
                  points={hexPoints(500, 280, 92)}
                  fill="rgba(9,34,58,0.92)"
                  stroke={C.cyan}
                  strokeWidth="1.6"
                  strokeOpacity="0.85"
                />
                <text x="500" y="256" textAnchor="middle" className="gs-nav__node-kicker">
                  当前情景
                </text>
                <text x="500" y="286" textAnchor="middle" className="gs-nav__node-center">
                  {active?.name || '未选择'}
                </text>
                <text x="500" y="314" textAnchor="middle" className="gs-nav__node-sub">
                  {status.sspLabel ? `${status.sspLabel} · ` : ''}
                  {status.enabledPolicies} 项政策
                </text>
              </g>

              {/* 四个步骤节点 */}
              {steps.map((step, i) => {
                const p = NODE_POS[i]
                const color = step.done ? C.ok : step.num === 1 ? C.cyan : toneColor(step.subTone)
                const label =
                  typeof step.sub === 'string' ? step.sub : step.done ? '已完成' : '进行中'
                return (
                  <g
                    key={step.num}
                    role="button"
                    tabIndex={0}
                    aria-label={`第 ${step.num} 步 ${step.title}`}
                    className="gs-nav__node"
                    onClick={() => nav(step.to)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault()
                        nav(step.to)
                      }
                    }}
                  >
                    <polygon
                      points={hexPoints(p.x, p.y, 66)}
                      fill="rgba(8,30,52,0.92)"
                      stroke={color}
                      strokeWidth="1.5"
                      strokeOpacity="0.9"
                    />
                    <circle cx={p.x} cy={p.y - 34} r="11" fill="rgba(56,189,248,0.16)" stroke={color} strokeWidth="1" />
                    <text x={p.x} y={p.y - 30} textAnchor="middle" className="gs-nav__node-num" fill={color}>
                      {step.done ? '✓' : step.num}
                    </text>
                    <text x={p.x} y={p.y + 6} textAnchor="middle" className="gs-nav__node-title">
                      {step.title}
                    </text>
                    <text x={p.x} y={p.y + 28} textAnchor="middle" className="gs-nav__node-sub">
                      {label}
                    </text>
                  </g>
                )
              })}
            </svg>
          </section>

          {/* ---------- 底部工具六边形 ---------- */}
          <div className="gs-nav__hexrow">
            {tools.map((tool) => (
              <button
                key={tool.key}
                type="button"
                className="gs-nav__hex"
                onClick={() => nav(tool.to)}
                title={tool.hint}
              >
                <span className="gs-nav__hex-inner">
                  <span className="gs-nav__hex-icon" aria-hidden="true">
                    {tool.icon}
                  </span>
                  <span className="gs-nav__hex-label">{tool.label}</span>
                </span>
              </button>
            ))}
            <button
              type="button"
              className="gs-nav__hex gs-nav__hex--accent"
              onClick={() => nav('/overview')}
              title="回到工作台总览"
            >
              <span className="gs-nav__hex-inner">
                <span className="gs-nav__hex-icon" aria-hidden="true">
                  <HomeOutlined />
                </span>
                <span className="gs-nav__hex-label">工作台总览</span>
              </span>
            </button>
          </div>
        </div>

        {/* ---------- 右列 ---------- */}
        <div className="gs-nav__col">
          <section className="gs-nav__panel">
            <h2 className="gs-nav__panel-title">结果数据规模</h2>
            <div className="gs-nav__chart">
              {results.length > 0 ? (
                <ReactECharts option={resultTrend} notMerge opts={{ renderer: 'canvas' }} style={{ height: '100%', width: '100%' }} />
              ) : (
                <div className="gs-nav__empty">还没有导出结果</div>
              )}
            </div>
          </section>

          <section className="gs-nav__panel">
            <h2 className="gs-nav__panel-title">运行状态演化</h2>
            <div className="gs-nav__chart">
              {runs.length > 0 ? (
                <ReactECharts option={statusArea} notMerge opts={{ renderer: 'canvas' }} style={{ height: '100%', width: '100%' }} />
              ) : (
                <div className="gs-nav__empty">还没有运行记录</div>
              )}
            </div>
          </section>

          <section className="gs-nav__panel gs-nav__panel--plain">
            <h2 className="gs-nav__panel-title">模型与数据</h2>
            <ul className="gs-nav__facts">
              <li>
                <GlobalOutlined aria-hidden="true" />
                <span className="gs-nav__fact-name">GCAM 模型目录</span>
                <span className="gs-nav__fact-value gs-num">{health?.gcam_root_exists ? '就绪' : '缺失'}</span>
              </li>
              <li>
                <ThunderboltOutlined aria-hidden="true" />
                <span className="gs-nav__fact-name">Java / Rscript</span>
                <span className="gs-nav__fact-value gs-num">
                  {health?.java_ok || health?.java_exists ? 'J' : '—'} /{' '}
                  {health?.rscript_ok || health?.rscript_exists ? 'R' : '—'}
                </span>
              </li>
              <li>
                <DatabaseOutlined aria-hidden="true" />
                <span className="gs-nav__fact-name">结果 / 覆盖改动</span>
                <span className="gs-nav__fact-value gs-num">
                  {results.length} / {status.overlayChanges}
                </span>
              </li>
              <li>
                <CheckOutlined aria-hidden="true" />
                <span className="gs-nav__fact-name">待运行改动</span>
                <span className="gs-nav__fact-value gs-num">{status.pendingChanges}</span>
              </li>
            </ul>
          </section>
        </div>
      </div>
    </div>
  )
}
