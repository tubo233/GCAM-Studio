import React, { useEffect, useMemo, useState } from 'react'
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
import { apiGet } from '../api'
import { ATLAS_MODULES, type AtlasModule } from '../catalog/modelAtlas'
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

/** `/api/model/overview` 的返回结构（只取导航舱用到的部分）。 */
type ModelOverview = {
  source_data?: {
    files?: number
    rows?: number
    by_module?: { module: string; label?: string; files?: number; rows?: number }[]
  }
  modules?: { id: string; files?: number; rows?: number; components?: number; xml?: number }[]
}

export default function Nav() {
  const nav = useNavigate()
  const { profiles, active } = useProfiles()
  const status = useWorkflowStatus()
  const { canUseAgent } = useCapabilities()
  const localConsole = isLocalConsole()

  const { refresh, runs, results, health } = status

  // 模型规模概览（与 2.2 模型全景同一个接口）：源数据目录分类 + 12 个模块的规模
  const [overview, setOverview] = useState<ModelOverview | null>(null)

  // 与总览页一样，进页面刷一次；其余数据由 WorkflowStatusContext 统一维护
  useEffect(() => {
    refresh()
  }, [refresh])

  useEffect(() => {
    let alive = true
    apiGet<ModelOverview>('/api/model/overview', { profile_id: active?.id || undefined })
      .then((data) => {
        if (alive) setOverview(data && typeof data === 'object' ? data : null)
      })
      .catch(() => {
        // 接口不可用时用静态兜底清单，不影响导航舱其余内容
      })
    return () => {
      alive = false
    }
  }, [active?.id])

  const steps = useMemo(() => describeWorkflowSteps(status), status ? [status] : [status])
  const doneCount = steps.filter((s) => s.done).length
  const progress = Math.round((doneCount / Math.max(1, steps.length)) * 100)

  /* ===================== 左列：情景库 / 数据导入种类 / 功能模块 ===================== */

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

  // 数据导入的种类：与 2.2「模型全景」的源数据覆盖同口径（gcamdata 数据目录）。
  // 优先用后端 `/api/model/overview` 的 source_data.by_module，取不到时退回静态目录清单。
  const usageSplit = useMemo(() => {
    const byModule = overview?.source_data?.by_module || []
    if (byModule.length) {
      const rows = byModule
        .map((item) => ({
          id: item.module,
          name: item.label || item.module,
          value: Number(item.files || 0),
          rows: Number(item.rows || 0),
        }))
        .filter((item) => item.value > 0)
        .sort((a, b) => b.value - a.value)
      return { rows, total: rows.reduce((s, d) => s + d.value, 0) }
    }
    // 兜底：静态目录清单（与 2.2 的 CATALOG_DIRECTORIES 同样的 7 类）
    const fallback = [
      { id: 'gcam-china', name: '中国省级', files: 157, rows: 1_522_618 },
      { id: 'energy', name: '能源供应与转换', files: 435, rows: 863_368 },
      { id: 'aglu', name: '农业与土地利用', files: 98, rows: 16_558_820 },
      { id: 'water', name: '水资源', files: 67, rows: 44_435 },
      { id: 'emissions', name: '排放', files: 128, rows: 1_614_369 },
      { id: 'socioeconomics', name: '社会经济', files: 32, rows: 596_742 },
      { id: 'common', name: '通用映射', files: 3, rows: 480 },
    ]
    return {
      rows: fallback.map((f) => ({ id: f.id, name: f.name, value: f.files, rows: f.rows })),
      total: fallback.reduce((s, d) => s + d.files, 0),
    }
  }, [overview])

  // 用横向条形图而不是环形图：7 个分类名较长，横向排列比图例更好读
  const usageDonut = useMemo(() => {
    const colors = [C.cyan, C.ok, C.warn, '#C284E0', '#F472B6', '#5EEAD4', '#FDBA74']
    // 从大到小排，横轴自下而上
    const rows = [...usageSplit.rows].reverse()
    return {
      grid: { left: 86, right: 42, top: 10, bottom: 18 },
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'shadow' },
        formatter: (ps: any) => {
          const hit = rows[ps[0]?.dataIndex ?? 0]
          if (!hit) return ''
          return `${hit.name}<br/>${hit.value} 张源数据表<br/>${(hit.rows / 10000).toFixed(1)} 万行`
        },
      },
      xAxis: {
        type: 'value',
        name: '张',
        nameTextStyle: { color: C.faint, fontSize: 9.5 },
        axisLabel: { color: C.dim, fontSize: 9.5 },
        splitLine: { lineStyle: { color: C.grid } },
      },
      yAxis: {
        type: 'category',
        data: rows.map((d) => d.name),
        axisLabel: { color: C.dim, fontSize: 10, width: 80, overflow: 'truncate' },
        axisTick: { show: false },
        axisLine: { lineStyle: { color: C.grid } },
      },
      series: [
        {
          type: 'bar',
          barWidth: '52%',
          itemStyle: { borderRadius: [0, 3, 3, 0] },
          label: {
            show: true,
            position: 'right',
            color: C.text,
            fontSize: 10,
            formatter: (p: any) => `${p.value}`,
          },
          data: rows.map((d, i) => ({ value: d.value, itemStyle: { color: colors[i % colors.length] } })),
        },
      ],
    }
  }, [usageSplit])

  /* ===================== 12 个功能模块快捷链接（对应 2.2 模型全景） ===================== */

  /** 2.2 里每个功能模块的规模数字；接口没给就留空，链接照样能用。 */
  const moduleScale = useMemo(() => {
    const map = new Map<string, { files: number; rows: number }>()
    for (const m of overview?.modules || []) {
      map.set(m.id, { files: Number(m.files || 0), rows: Number(m.rows || 0) })
    }
    return map
  }, [overview])

  /** 12 个功能模块：点击直接进 2.2「模型全景」里该模块的详情面板。 */
  const moduleLinks = useMemo(
    () =>
      ATLAS_MODULES.map((mod: AtlasModule, index: number) => {
        const scale = moduleScale.get(mod.id)
        // 气候、政策与市场不来自 gcamdata 源数据表，这时给分辨率而不是 0
        // 行数不足 1 万时写「<1 万行」，不要四舍五入成 0
        const rowsText =
          scale && scale.rows > 0
            ? scale.rows < 10000
              ? '<1 万行'
              : `${Math.round(scale.rows / 10000)} 万行`
            : ''
        const hint =
          scale && scale.files > 0 ? `${scale.files} 表 · ${rowsText}` : mod.resolution
        return {
          id: mod.id,
          name: mod.name,
          resolution: mod.resolution,
          desc: mod.desc,
          index: index + 1,
          hint,
          to: `/parameters?view=atlas&module=${mod.id}`,
        }
      }),
    [moduleScale],
  )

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
          <span className="gs-nav__brand-title">非线性社会经济政策减污降碳智能平台导航舱</span>
          <span className="gs-nav__brand-sub">GCAM-CHINA-SCROR</span>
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
            <h2 className="gs-nav__panel-title">
              数据导入的种类
              <span className="gs-nav__panel-side">{usageSplit.total} 张源数据表</span>
            </h2>
            <div className="gs-nav__chart">
              {usageSplit.total > 0 ? (
                <ReactECharts option={usageDonut} notMerge opts={{ renderer: 'canvas' }} style={{ height: '100%', width: '100%' }} />
              ) : (
                <div className="gs-nav__empty">还没有读到源数据目录（检查模型数据目录是否就绪）</div>
              )}
            </div>
            {/* canvas 里的文字读不出来，这里补一份给读屏软件与检索用的纯文本摘要 */}
            <p className="gs-nav__sr-only">
              数据导入的种类共 {usageSplit.total} 张源数据表：
              {usageSplit.rows.map((d) => `${d.name} ${d.value} 张`).join('；')}
            </p>
          </section>

          {/* ---------- 12 个功能模块快捷链接（跳到 2.2 模型全景的对应模块） ---------- */}
          <section className="gs-nav__panel gs-nav__panel--modules">
            <h2 className="gs-nav__panel-title">
              12 个功能模块
              <span className="gs-nav__panel-side">点击进入 2.2 模型全景</span>
            </h2>
            <ul className="gs-nav__modules">
              {moduleLinks.map((m) => (
                <li key={m.id}>
                  <button
                    type="button"
                    className="gs-nav__module"
                    onClick={() => nav(m.to)}
                    title={`${m.desc}｜${m.hint}`}
                  >
                    <span className="gs-nav__module-num gs-num" aria-hidden="true">
                      {m.index}
                    </span>
                    <span className="gs-nav__module-body">
                      <span className="gs-nav__module-name">{m.name}</span>
                      <span className="gs-nav__module-hint">{m.hint}</span>
                    </span>
                    <span className="gs-nav__module-arrow" aria-hidden="true">
                      →
                    </span>
                  </button>
                </li>
              ))}
            </ul>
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
