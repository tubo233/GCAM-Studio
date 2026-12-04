import React from 'react'
import './SubNav.css'

/** 第 2 步的五个子页（§1.1） */
export type ParamView = 'quick' | 'atlas' | 'sectors' | 'policy' | 'config'

/** 子导航每一项：编号 + 名称 + 一行说明（ParamHead.dc.html，F13 让 2.1–2.5 的分工显式化） */
export type ParamViewMeta = { key: ParamView; num: string; label: string; desc: string }

export const PARAM_VIEWS: ParamViewMeta[] = [
  { key: 'quick', num: '2.1', label: '快速调整', desc: '按文件改常用参数' },
  { key: 'atlas', num: '2.2', label: '模型全景', desc: '看模型规模与模块' },
  { key: 'sectors', num: '2.3', label: '部门与技术', desc: '按部门技术改全部参数' },
  { key: 'policy', num: '2.4', label: '政策与碳市场', desc: '政策开关与市场连接' },
  { key: 'config', num: '2.5', label: '配置文件与关联', desc: '加载顺序与运行设置' },
]

/** `?view=` 解析：未知值回落到 2.1；旧链接 `?tab=` 由 2.1 内部页签处理。 */
export function parseParamView(raw: string | null | undefined): ParamView {
  const hit = PARAM_VIEWS.find((v) => v.key === raw)
  return hit ? hit.key : 'quick'
}

export function paramViewLabel(view: ParamView): string {
  return PARAM_VIEWS.find((v) => v.key === view)?.label || ''
}

/** 子导航到「参数与数据」某一子页的地址 */
export function paramViewPath(view: ParamView): string {
  return view === 'quick' ? '/parameters' : `/parameters?view=${view}`
}

export default function SubNav({
  view,
  onChange,
  onNext,
}: {
  view: ParamView
  onChange: (next: ParamView) => void
  /** 右侧次要按钮：下一步：检查与运行 */
  onNext: () => void
}) {
  return (
    <div className="gs-param__subnav">
      <div className="gs-param__subnav-track" role="tablist" aria-label="参数与数据子页">
        {PARAM_VIEWS.map((entry) => (
          <button
            key={entry.key}
            type="button"
            role="tab"
            aria-selected={view === entry.key}
            aria-pressed={view === entry.key}
            className="gs-param__subnav-btn"
            onClick={() => onChange(entry.key)}
          >
            <span className="gs-param__subnav-name">
              <span className="gs-param__subnav-num gs-mono" aria-hidden="true">
                {entry.num}
              </span>
              {entry.label}
            </span>
            <span className="gs-param__subnav-desc">{entry.desc}</span>
          </button>
        ))}
      </div>
      <button type="button" className="gs-param__subnav-next" onClick={onNext}>
        下一步：检查与运行 →
      </button>
    </div>
  )
}
