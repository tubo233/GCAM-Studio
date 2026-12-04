import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Button } from 'antd'
import { configLabel } from '../../../catalog/configLabels'
import type { ConfigData, ConfigSetting, SettingsPatch } from './types'
import './settings.css'

type Draft = SettingsPatch

/** 五组设置按画板的固定顺序排：开关、整数、文件、文本、小数（§6.3） */
const GROUPS: { key: keyof Draft; title: string; unit: string }[] = [
  { key: 'bools', title: '开关（Bools）', unit: '开关' },
  { key: 'ints', title: '整数（Ints）', unit: '整数' },
  { key: 'files', title: '文件（Files）', unit: '文件' },
  { key: 'strings', title: '文本（Strings）', unit: '文本' },
  { key: 'doubles', title: '小数（Doubles）', unit: '小数' },
]

/** 默认展开、也没有折叠入口的两组（画板上只有组名，没有箭头） */
const ALWAYS_OPEN: (keyof Draft)[] = ['bools', 'ints']

/** 文件组折叠时也显示的关键文件（画板 Params25 的「文件（Files）」两行） */
const KEY_FILES = new Set(['policy-target-file', 'xmldb-location'])

/** 底部那一行折叠链接，顺序固定：文件、文本、小数 */
const FOLD_LINKS: { key: 'files' | 'strings' | 'doubles'; name: string; expand: (count: number) => string }[] = [
  { key: 'files', name: '文件', expand: (count) => `展开全部文件（${count}）▾` },
  { key: 'strings', name: '文本', expand: (count) => `文本（${count}）▾` },
  { key: 'doubles', name: '小数', expand: (count) => `小数（${count}）▾` },
]


const SUMMARY_ORDER: { key: keyof Draft; unit: string }[] = [
  { key: 'files', unit: '文件' },
  { key: 'strings', unit: '文本' },
  { key: 'bools', unit: '开关' },
  { key: 'ints', unit: '整数' },
  { key: 'doubles', unit: '小数' },
]

const ON_VALUES = new Set(['1', 'true', 'yes', 'on'])

function boolIsOn(value: string): boolean {
  return ON_VALUES.has(String(value ?? '').trim().toLowerCase())
}

/** 保留原来的写法：原来是 true/false 就写 true/false，否则写 1/0 */
function boolValue(previous: string, on: boolean): string {
  const text = String(previous ?? '').trim().toLowerCase()
  if (text === 'true' || text === 'false') return on ? 'true' : 'false'
  return on ? '1' : '0'
}

function cloneSettings(config: ConfigData): Draft {
  const copy = (list?: ConfigSetting[]) => (Array.isArray(list) ? list.map((item) => ({ ...item })) : [])
  return {
    files: Array.isArray(config?.files) ? config.files.map((item) => ({ ...item })) : [],
    strings: copy(config?.strings),
    bools: copy(config?.bools),
    ints: copy(config?.ints),
    doubles: copy(config?.doubles),
  }
}

function signature(draft: Draft): string {
  return JSON.stringify([draft.files, draft.strings, draft.bools, draft.ints, draft.doubles])
}

function changedCount(draft: Draft, base: Draft): number {
  let count = 0
  GROUPS.forEach(({ key }) => {
    const before = new Map<string, string>()
    ;(base[key] as { name: string; value: string }[]).forEach((item) => {
      before.set(item.name, item.value)
    })
    const seen = new Set<string>()
    ;(draft[key] as { name: string; value: string }[]).forEach((item) => {
      seen.add(item.name)
      if (before.get(item.name) !== item.value) count += 1
    })
    before.forEach((_, name) => {
      if (!seen.has(name)) count += 1
    })
  })
  return count
}

export default function SettingsEditor({
  config,
  saving,
  onSave,
}: {
  config: ConfigData
  saving: boolean
  onSave: (patch: Draft) => Promise<boolean>
}) {
  const base = useMemo(() => cloneSettings(config), [config])
  const [draft, setDraft] = useState<Draft>(base)
  // 画板默认只展开开关和整数两组；文件 / 文本 / 小数由底部的链接展开
  const [openKeys, setOpenKeys] = useState<string[]>([])

  // 只有配置里的设置真的变了（保存成功 / 换情景）才覆盖草稿；
  // 只改组件引起的重新加载不应该丢掉还没保存的设置改动。
  const baseSignature = signature(base)
  const lastBase = useRef(baseSignature)
  useEffect(() => {
    if (lastBase.current === baseSignature) return
    lastBase.current = baseSignature
    setDraft(base)
  }, [baseSignature, base])

  const dirty = signature(draft) !== signature(base)
  const diff = dirty ? changedCount(draft, base) : 0

  const setValue = (group: keyof Draft, name: string, value: string) => {
    setDraft((current) => ({
      ...current,
      [group]: current[group].map((item) => (item.name === name ? { ...item, value } : item)),
    }))
  }

  const toggleGroup = (key: string) => {
    setOpenKeys((current) =>
      current.includes(key) ? current.filter((item) => item !== key) : [...current, key],
    )
  }

  const summary = SUMMARY_ORDER.filter((entry) => draft[entry.key].length > 0)
    .map((entry) => `${entry.unit} ${draft[entry.key].length}`)
    .join(' · ')

  // 有内容、且当前处于展开状态的组，按固定顺序插入底部链接行上方
  const groups = GROUPS.filter(({ key }) => draft[key].length > 0)
  // 文件组折叠时仍按画板显示两个关键文件（政策目标文件、结果数据库位置），「展开全部文件」再列出其余
  const keyFiles = draft.files.filter((item) => KEY_FILES.has(item.name))
  const shown = groups.filter(
    ({ key }) =>
      ALWAYS_OPEN.includes(key) || openKeys.includes(key) || (key === 'files' && keyFiles.length > 0),
  )
  const itemsOf = (key: keyof Draft) => (key === 'files' && !openKeys.includes('files') ? keyFiles : draft[key])
  const links = FOLD_LINKS.filter(({ key }) => draft[key].length > 0)

  return (
    <section className="gs-card gs-cfg__settings" aria-labelledby="cfg-settings-title">
      <div className="gs-cfg__settings-head">
        <h2 id="cfg-settings-title" className="gs-cfg__comps-title">
          全部运行设置
        </h2>
        <span className="gs-cfg__settings-summary gs-num">{summary}</span>
      </div>

      {shown.map(({ key, title }) => (
        <div className="gs-cfg__setgroup" key={key}>
          <strong className="gs-cfg__setgroup-name">{title}</strong>
          {itemsOf(key).map((item, index) => {
            const label = configLabel(item.name)
            return (
              <div className="gs-cfg__set" key={`${key}-${item.name}-${index}`}>
                <span className="gs-cfg__set-label">
                  {label ? (
                    <>
                      <span className="gs-cfg__set-name">{label}</span>
                      <span className="gs-cfg__set-key gs-mono">{item.name}</span>
                    </>
                  ) : (
                    <span className="gs-cfg__set-key gs-mono gs-cfg__set-key--solo">{item.name}</span>
                  )}
                </span>
                <span className="gs-cfg__set-control">
                  {key === 'bools' ? (
                    <button
                      type="button"
                      role="switch"
                      aria-checked={boolIsOn(item.value)}
                      aria-label={label || item.name}
                      className={`gs-cfg__switch${boolIsOn(item.value) ? ' is-on' : ''}`}
                      onClick={() => setValue('bools', item.name, boolValue(item.value, !boolIsOn(item.value)))}
                    >
                      <span className="gs-cfg__knob" />
                    </button>
                  ) : (
                    <input
                      className={`gs-cfg__inp${
                        key === 'ints' || key === 'doubles' ? ' gs-cfg__inp--num gs-num' : ''
                      }${key === 'files' ? ' gs-cfg__inp--mono gs-mono' : ''}`}
                      aria-label={label || item.name}
                      inputMode={key === 'ints' || key === 'doubles' ? 'decimal' : undefined}
                      value={item.value}
                      onChange={(event) => setValue(key, item.name, event.target.value)}
                    />
                  )}
                </span>
              </div>
            )
          })}
        </div>
      ))}

      {!groups.length && <p className="gs-cfg__empty">配置里没有可编辑的运行设置。</p>}

      {links.length > 0 && (
        <div className="gs-cfg__setlinks">
          {links.map(({ key, name, expand }) => {
            const open = openKeys.includes(key)
            return (
              <button
                key={key}
                type="button"
                className="gs-cfg__setlink"
                aria-expanded={open}
                onClick={() => toggleGroup(key)}
              >
                {open ? `收起${name} ▴` : expand(draft[key].length)}
              </button>
            )
          })}
        </div>
      )}

      {dirty && (
        <div className="gs-cfg__savebar">
          <span className="gs-cfg__savebar-text">已改动 {diff} 项设置，尚未保存</span>
          <Button type="primary" size="small" loading={saving} onClick={() => onSave(draft)}>
            保存设置
          </Button>
        </div>
      )}
    </section>
  )
}
